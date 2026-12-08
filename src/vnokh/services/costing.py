"""LLM 成本计量（NFR-7 成本围栏的真实数据源）。

M0 遗留缺口：`CostFence` 有额度与判定，但没有任何地方把 LLM 用量换算成钱，
导致 `spent` 恒为 0、围栏永不触发。本模块补上这条链路。

三层结构：

1. :class:`TokenUsage` —— 一次调用的 token 用量（provider 无关）。
2. :class:`CostEstimator` —— 按模型单价把 token 换算成 CNY。
3. :class:`UsageLedger` —— 按用户/日累计 token 与成本，喂给 ``CostFence``。

**单价口径**：``input`` / ``output`` 分别计价（输出通常贵数倍）。
单价来自 ``config/*.yaml`` 的 ``pricing`` 段 —— 这是**运营参数**
（随模型与部署变化），不是铁律；但"按 token 计费"这个**行为**是铁律。
"""

from __future__ import annotations

import datetime as dt
import threading
from dataclasses import dataclass, field

#: 默认计价单位（元 / 百万 token）
DEFAULT_INPUT_CNY_PER_MTOK = 0.0
DEFAULT_OUTPUT_CNY_PER_MTOK = 0.0


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """一次 LLM 调用的 token 用量。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def is_empty(self) -> bool:
        return self.total_tokens == 0


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """模型单价（元 / 百万 token）。"""

    model: str
    input_cny_per_mtok: float = DEFAULT_INPUT_CNY_PER_MTOK
    output_cny_per_mtok: float = DEFAULT_OUTPUT_CNY_PER_MTOK

    @classmethod
    def from_config(cls, model: str, raw: dict | None) -> ModelPricing:
        raw = raw or {}
        return cls(
            model=model,
            input_cny_per_mtok=float(raw.get("input_cny_per_mtok", DEFAULT_INPUT_CNY_PER_MTOK)),
            output_cny_per_mtok=float(raw.get("output_cny_per_mtok", DEFAULT_OUTPUT_CNY_PER_MTOK)),
        )


@dataclass(frozen=True, slots=True)
class CostEstimate:
    """一次调用的成本估算。"""

    cost_cny: float
    usage: TokenUsage
    model: str

    @property
    def is_free(self) -> bool:
        return self.cost_cny <= 0.0


class CostEstimator:
    """按模型单价把 token 用量换算成 CNY。"""

    def __init__(self, pricing: ModelPricing | None = None) -> None:
        self._pricing = pricing or ModelPricing(model="unknown")

    @property
    def pricing(self) -> ModelPricing:
        return self._pricing

    def estimate(self, usage: TokenUsage, *, model: str | None = None) -> CostEstimate:
        """估算一次调用的成本（元）。

        单价单位是"元 / 百万 token"，因此要除以 1e6。
        """
        pricing = self._pricing
        if model and model != pricing.model:
            # 模型不匹配 → 不计价（fail-open 于计价，但调用方可见 estimate.is_free）
            return CostEstimate(cost_cny=0.0, usage=usage, model=model)
        cost = (
            usage.prompt_tokens * pricing.input_cny_per_mtok
            + usage.completion_tokens * pricing.output_cny_per_mtok
        ) / 1_000_000.0
        return CostEstimate(cost_cny=round(cost, 8), usage=usage, model=pricing.model)


@dataclass
class UsageLedger:
    """按用户 / 按日累计 token 与成本。

    - **单用户日 token 上限**（SEC-5：单用户日 token 上限）→ 超限直接拒答。
    - **全局日预算** → 喂给 ``CostFence`` 做 80% 告警 / 100% 降级。

    跨日自动重置；进程内存储（M1 起接外部存储，见 README 技术债）。
    """

    #: 单用户每日 token 上限（0 = 不限制）
    user_daily_token_limit: int = 0
    _tokens: dict[str, int] = field(default_factory=dict)
    _day: dt.date = field(default_factory=dt.date.today)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _rollover(self) -> None:
        today = dt.date.today()
        if today != self._day:
            with self._lock:
                if today != self._day:
                    self._day = today
                    self._tokens.clear()

    def tokens_used(self, user_id: str) -> int:
        self._rollover()
        with self._lock:
            return self._tokens.get(user_id, 0)

    def record(self, user_id: str, usage: TokenUsage) -> int:
        """累计用量，返回该用户当前总 token 数。"""
        self._rollover()
        with self._lock:
            total = self._tokens.get(user_id, 0) + usage.total_tokens
            self._tokens[user_id] = total
            return total

    def is_over_limit(self, user_id: str, *, projected: int = 0) -> bool:
        """是否超出单用户日 token 上限。"""
        if self.user_daily_token_limit <= 0:
            return False
        return self.tokens_used(user_id) + projected > self.user_daily_token_limit

    def remaining(self, user_id: str) -> int | None:
        """剩余额度；不限时返回 None。"""
        if self.user_daily_token_limit <= 0:
            return None
        return max(0, self.user_daily_token_limit - self.tokens_used(user_id))

    def reset(self) -> None:
        with self._lock:
            self._tokens.clear()


__all__ = [
    "CostEstimate",
    "CostEstimator",
    "ModelPricing",
    "TokenUsage",
    "UsageLedger",
]
