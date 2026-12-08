"""SEC-5 滥用与成本防线 + NFR-7 成本围栏。

**铁律部分**（两个 profile 必须一致，见 ``tests/unit/test_config.py``）：

- IP 限流：``limits.ip_rpm``（默认 100 req/min）
- 用户限流：``limits.user_qpm``（默认 20 QPM）、``limits.user_qpd``（默认 200 QPD）
- 围栏**行为**：日预算 80% 告警 / 100% 降级（fail-closed，不可因配置缩放而改变）

**运营参数部分**（允许 local/prod 不同）：

- ``limits.daily_budget_cny``：日预算额度（本地 500 / 生产 5000），
  随部署规模缩放属正常。

两条设计原则：

1. **默认拒绝**：限流/围栏判定异常 → fail-closed（拒绝），不放行。
2. **后端可插拔**：滑动窗口默认用进程内时间戳队列（够单机形态）；
   多副本部署换成 Redis 共享后端（``adapters/redis_rate_limit.py``）——
   否则配额按副本数线性放大，滥用防线形同虚设。
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections import deque
from dataclasses import dataclass

from vnokh.ports.protocols import RateLimitBackend

#: 预算告警阈值（铁律：80%）
BUDGET_ALERT_RATIO = 0.8
#: 预算降级阈值（铁律：100%）
BUDGET_DEGRADE_RATIO = 1.0


@dataclass(frozen=True, slots=True)
class LimitDecision:
    """限流判定结果。"""

    allowed: bool
    #: 触发的维度：``ip`` / ``user_qpm`` / ``user_qpd``
    dimension: str | None = None
    detail: str = ""

    @property
    def rejected(self) -> bool:
        return not self.allowed


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    """成本围栏判定结果。"""

    #: 是否允许继续生成
    allowed: bool
    #: 是否需要降级（达到 100%）
    degrade: bool = False
    #: 是否需要告警（达到 80%）
    alert: bool = False
    #: 当前使用率（0..N）
    usage_ratio: float = 0.0
    detail: str = ""


@dataclass
class LimitsConfig:
    """限流与预算配置（由 ``config/*.yaml`` 的 ``limits`` 段注入）。"""

    ip_rpm: int = 100
    user_qpm: int = 20
    user_qpd: int = 200
    doc_download_per_hour: int = 20
    #: 单用户每日 token 上限（0 = 不限）—— SEC-5
    user_daily_token_limit: int = 0
    #: 运营参数：日预算额度（CNY）
    daily_budget_cny: float = 500.0

    @classmethod
    def from_config(cls, raw: dict) -> LimitsConfig:
        """从配置字典构造（缺项用默认值，fail-closed 依赖默认值而非缺项）。"""
        return cls(
            ip_rpm=int(raw.get("ip_rpm", 100)),
            user_qpm=int(raw.get("user_qpm", 20)),
            user_qpd=int(raw.get("user_qpd", 200)),
            doc_download_per_hour=int(raw.get("doc_download_per_hour", 20)),
            user_daily_token_limit=int(raw.get("user_daily_token_limit", 0)),
            daily_budget_cny=float(raw.get("daily_budget_cny", 500.0)),
        )


class InMemoryRateLimitBackend:
    """进程内计数后端（local 形态）。

    **不适用于多副本** —— 每个副本各数各的，配额按副本数放大。
    多副本部署必须换成 Redis 等共享后端（见 ``adapters/redis_rate_limit.py``）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, deque[float]] = {}

    def acquire(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float,
        now: float | None = None,
    ) -> bool:
        """滑动窗口取配额：窗口内计数未达上限才放行并 +1。

        语义与 :class:`vnokh.ports.protocols.RateLimitBackend` 一致 ——
        **超限不消耗配额**（拒绝的请求不增加计数）。
        """
        with self._lock:
            window = self._counters.setdefault(key, deque())
            now = time.monotonic() if now is None else now
            cutoff = now - window_seconds
            while window and window[0] < cutoff:
                window.popleft()
            if len(window) >= limit:
                return False
            window.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()


class RateLimiter:
    """滑动窗口限流器（SEC-5）。

    维度：

    - ``ip`` —— 每分钟请求数
    - ``user_qpm`` —— 每用户每分钟请求数
    - ``user_qpd`` —— 每用户每日请求数

    **计数后端可插拔**（``backend``）—— 默认进程内（单副本够用），
    多副本部署时换成 Redis 共享后端，否则配额按副本数放大
    （这是滥用防线的失效，不是性能问题）。

    **fail-closed**：后端异常时**拒绝**而不是放行。
    限流后端挂掉时放行 = 防线消失，这比误拒更危险。
    """

    def __init__(
        self,
        config: LimitsConfig | None = None,
        *,
        backend: RateLimitBackend | None = None,
    ) -> None:
        self._config = config or LimitsConfig()
        self._backend = backend or InMemoryRateLimitBackend()

    @property
    def config(self) -> LimitsConfig:
        return self._config

    @property
    def backend(self) -> RateLimitBackend:
        return self._backend

    def check(
        self,
        *,
        ip: str | None,
        user_id: str | None,
        now: float | None = None,
    ) -> LimitDecision:
        """检查一次请求是否超限。任一维度超限 → 拒绝（默认拒绝）。

        **计数语义**：只有通过前序维度的请求才会继续消耗后续维度的配额。
        IP 已超限时直接返回，不再吃掉该用户的分钟/日配额 ——
        否则一次 IP 超限的刷量会把所有正常用户的配额也拖下水。
        """
        try:
            if ip:
                if not self._backend.acquire(
                    f"ip:{ip}", limit=self._config.ip_rpm, window_seconds=60.0, now=now
                ):
                    return LimitDecision(
                        False, "ip", f"IP {ip} 每分钟请求数已达上限 {self._config.ip_rpm}"
                    )

            if user_id:
                if not self._backend.acquire(
                    f"user_qpm:{user_id}",
                    limit=self._config.user_qpm,
                    window_seconds=60.0,
                    now=now,
                ):
                    return LimitDecision(
                        False, "user_qpm", f"用户每分钟请求数已达上限 {self._config.user_qpm}"
                    )
                if not self._backend.acquire(
                    f"user_qpd:{user_id}",
                    limit=self._config.user_qpd,
                    window_seconds=86400.0,
                    now=now,
                ):
                    return LimitDecision(
                        False, "user_qpd", f"用户每日请求数已达上限 {self._config.user_qpd}"
                    )
        except Exception as exc:  # noqa: BLE001 —— fail-closed 是刻意行为
            return LimitDecision(
                False,
                "backend_error",
                f"限流后端不可用（{type(exc).__name__}），按 fail-closed 拒绝请求。",
            )

        return LimitDecision(True)

    def reset(self) -> None:
        self._backend.reset()


class CostFence:
    """日预算围栏（NFR-7）。

    行为（铁律，不随额度缩放而改变）：

    - 使用率 ≥ 80% → **告警**
    - 使用率 ≥ 100% → **降级**（关闭步骤类/关联类生成，仅保留 L0 咨询类）

    额度本身是运营参数（``daily_budget_cny``），local/prod 可不同。
    """

    def __init__(self, config: LimitsConfig | None = None, *, day: dt.date | None = None) -> None:
        self._config = config or LimitsConfig()
        self._lock = threading.Lock()
        self._day = day or dt.date.today()
        self._spent = 0.0

    @property
    def config(self) -> LimitsConfig:
        return self._config

    @property
    def spent(self) -> float:
        with self._lock:
            return self._spent

    @property
    def budget(self) -> float:
        return self._config.daily_budget_cny

    def usage_ratio(self) -> float:
        budget = self.budget
        if budget <= 0:
            # 额度非正 → fail-closed：视为已超支
            return 1.0
        return self.spent / budget

    def add(self, cost_cny: float) -> None:
        """累计成本。跨日自动重置。"""
        today = dt.date.today()
        with self._lock:
            if today != self._day:
                self._day = today
                self._spent = 0.0
            self._spent += max(0.0, cost_cny)

    def check(self) -> BudgetDecision:
        """判定当前是否允许继续生成。"""
        ratio = self.usage_ratio()
        if ratio >= BUDGET_DEGRADE_RATIO:
            return BudgetDecision(
                allowed=False,
                degrade=True,
                alert=True,
                usage_ratio=ratio,
                detail=(
                    f"日预算已用尽（{ratio:.0%} ≥ 100%），已按成本围栏降级："
                    "关闭步骤类/关联类生成，仅保留 L0 咨询类。"
                ),
            )
        if ratio >= BUDGET_ALERT_RATIO:
            return BudgetDecision(
                allowed=True,
                degrade=False,
                alert=True,
                usage_ratio=ratio,
                detail=f"日预算使用率 {ratio:.0%}，已达 80% 告警线。",
            )
        return BudgetDecision(allowed=True, usage_ratio=ratio)


__all__ = [
    "BUDGET_ALERT_RATIO",
    "BUDGET_DEGRADE_RATIO",
    "BudgetDecision",
    "CostFence",
    "InMemoryRateLimitBackend",
    "LimitDecision",
    "LimitsConfig",
    "RateLimiter",
]
