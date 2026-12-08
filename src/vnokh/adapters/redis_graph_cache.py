"""图缓存后端适配器 —— Redis（M3 多副本形态）。

**为什么需要分布式缓存**：M3 规模化是 K8s 多副本部署。
子图缓存在进程内只能省下**本副本**的重复查询；
跨副本的同一热点节点仍然各算一次 —— 加副本并没有提升缓存命中率，
反而把图库的负载**按副本数放大**（与 SEC-5 限流同一个坑）。

**为什么用 JSON 序列化**：GraphEdge / GraphPath 已经是 pydantic 模型，
``model_dump(mode="json")`` 直接给可 JSON 化的结构，
反序列化用 ``model_validate`` —— 零新增依赖，不引入 pickle
（pickle 反序列化是**远程代码执行**面，不该出现在缓存里）。

**失效广播**：``delete_prefix`` 用 ``SCAN`` + ``DEL``，
不能用 ``KEYS``（阻塞整个 Redis 实例）或 ``DEL`` 单键
（子图键的摘要后缀不可枚举）。

**key 命名空间**：所有 key 带 ``vnokh:cache:`` 前缀，
便于与其他业务共用 Redis 实例时做隔离与清理。
"""

from __future__ import annotations

import json
from typing import Any

#: key 前缀（与其他业务共用 Redis 时做隔离）
KEY_PREFIX = "vnokh:cache:"


class RedisGraphCache:
    """Redis 图缓存后端。

    **懒连接**：``redis`` 包在首次使用时才 import 并连接 ——
    本地形态（memory 后端）不装 ``redis`` 也不该因为 import 失败。
    """

    def __init__(self, url: str, *, client=None, namespace: str = KEY_PREFIX) -> None:
        # namespace 是**后端自己的**命名空间 —— GraphCache 生成的键是
        # ``neighbors:<digest>``，这里加前缀成 ``vnokh:cache:neighbors:<digest>``。
        # 协议层不泄漏前缀，失效广播的 ``delete_prefix("neighbors:")``
        # 在两种后端上语义一致。
        self._url = url
        self._client = client
        self._namespace = namespace

    def _get_client(self):
        if self._client is None:
            import redis

            self._client = redis.Redis.from_url(self._url, decode_responses=True)
        return self._client

    def _key(self, key: str) -> str:
        return f"{self._namespace}{key}"

    # ---------- 协议实现 ----------
    def get(self, key: str) -> Any | None:
        raw = self._get_client().get(self._key(key))
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            # 缓存内容损坏（版本不兼容 / 手工写入脏数据）——
            # 当作 miss，绝不让脏数据进业务路径。
            return None

    def set(self, key: str, value: Any, *, ttl_seconds: float) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        client = self._get_client()
        client.set(self._key(key), payload, ex=max(1, int(ttl_seconds)))

    def delete_prefix(self, prefix: str) -> int:
        client = self._get_client()
        pattern = f"{self._namespace}{prefix}*"
        deleted = 0
        # SCAN 而非 KEYS —— KEYS 会阻塞 Redis 主线程。
        for batch in client.scan_iter(match=pattern, count=500):
            if batch:
                deleted += client.delete(batch)
        return deleted

    def health(self) -> bool:
        try:
            self._get_client().ping()
            return True
        except Exception:  # noqa: BLE001 —— 健康检查不抛异常
            return False


__all__ = ["KEY_PREFIX", "RedisGraphCache"]
