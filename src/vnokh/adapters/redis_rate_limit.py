"""限流后端适配器 —— Redis（prod 多副本形态，SEC-5）。

**要解决的问题**：进程内滑动窗口在多副本部署时，每个副本各数各的 ——
2 副本 + ``user_qpm=2`` 时实际放行 4 次，配额按副本数线性放大。
滥用防线的失效，不是性能问题。

**为什么用 Lua 脚本**：
"读当前计数 → 比对上限 → 写回"这三步如果不是原子的，
并发下会超发配额 —— N 个并发请求同时读到计数为 0，全部放行。
Redis 的 ``EVAL`` 保证脚本内多步操作的原子性，所以这一步没有中间态。

**为什么用固定窗口 + TTL 而不是精确滑动窗口**：
精确滑动窗口（ZSET 时间戳）每次要 ``ZREMRANGEBYSCORE`` + ``ZCARD``，
两个 O(log N) 操作；而固定窗口一次 ``INCR`` + 一次 ``EXPIRE``。
固定窗口的代价是**边界效应**（窗口切换瞬间最多可放行 2 倍配额），
这个代价被明确接受：SEC-5 的阈值是安全上限的近似，
窗口边界多放的那点量远小于"多副本各数各的"那种线性放大。

**key 命名空间**：所有 key 带 ``vnokh:rl:`` 前缀，
便于与其他业务共用 Redis 实例时做隔离与清理。
"""

from __future__ import annotations

#: key 前缀（与其他业务共用 Redis 时做隔离）
KEY_PREFIX = "vnokh:rl:"

#: 原子"取配额"Lua 脚本。
#:
#: KEYS[1] = 计数 key
#: ARGV[1] = 上限
#: ARGV[2] = TTL 秒数
#:
#: 返回 1 = 放行（计数已 +1），0 = 超限（计数不变）。
#:
#: 关键点：
#: - ``INCR`` 先做，若此时恰好等于上限 → 已超限，**回滚**（``DECR``）并返回 0。
#:   拒绝不消耗配额 —— 否则一次刷量会把计数推得更高，正常恢复也要等更久。
#: - TTL 只在**首次创建**时设置（``EXPIRE`` 的 ``NX`` 语义通过
#:   "计数为 1" 判断），避免每次请求都续期导致窗口永不结束。
_ACQUIRE_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[2])
end
if current > tonumber(ARGV[1]) then
  redis.call('DECR', KEYS[1])
  return 0
end
return 1
"""


class RedisRateLimitBackend:
    """Redis 计数后端（多副本共享配额）。

    **延迟导入 redis**：本地形态无该依赖时不应因 import 失败。
    """

    def __init__(
        self,
        url: str,
        *,
        prefix: str = KEY_PREFIX,
        client: object | None = None,
        script: str = _ACQUIRE_LUA,
    ) -> None:
        self._url = url
        self._prefix = prefix
        self._client = client
        self._script_source = script

    # ---------- 客户端 ----------
    def _get_client(self):
        if self._client is None:
            import redis

            self._client = redis.Redis.from_url(self._url, decode_responses=True)
        return self._client

    def _key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    # ---------- 端口实现 ----------
    def acquire(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float,
        now: float | None = None,
    ) -> bool:
        """原子取配额。Redis 不可用时**抛异常**（上层 fail-closed 拒绝）。

        这里不吞异常是有意的：限流后端挂掉时若悄悄放行，
        滥用防线就消失了 —— 上层 :class:`RateLimiter` 会把它转成拒绝。
        """
        del now  # Redis 用自己的 TTL 推进窗口，无需注入时钟
        client = self._get_client()
        ttl = max(1, int(round(window_seconds)))
        result = client.eval(self._script_source, 1, self._key(key), limit, ttl)
        return int(result) == 1

    def reset(self) -> None:
        """清空本命名空间下的所有计数 key。"""
        client = self._get_client()
        keys = list(client.scan_iter(match=f"{self._prefix}*"))
        if keys:
            client.delete(*keys)

    def health(self) -> bool:
        """连通性探测；异常吞掉返回 False。"""
        try:
            self._get_client().ping()
            return True
        except Exception:
            return False


__all__ = ["KEY_PREFIX", "RedisRateLimitBackend"]
