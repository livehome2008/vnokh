"""成本计量单元测试（NFR-7 / SEC-5 单用户日 token 上限）。"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.services.costing import (
    CostEstimator,
    ModelPricing,
    TokenUsage,
    UsageLedger,
)


# ============================ TokenUsage ============================
def test_usage_total() -> None:
    u = TokenUsage(prompt_tokens=100, completion_tokens=50)
    assert u.total_tokens == 150


def test_empty_usage() -> None:
    assert TokenUsage().is_empty
    assert TokenUsage().total_tokens == 0


# ============================ ModelPricing ============================
def test_pricing_from_config() -> None:
    p = ModelPricing.from_config("m", {"input_cny_per_mtok": 1.5, "output_cny_per_mtok": 3.0})
    assert p.model == "m"
    assert p.input_cny_per_mtok == 1.5
    assert p.output_cny_per_mtok == 3.0


def test_pricing_defaults_to_zero() -> None:
    p = ModelPricing.from_config("m", None)
    assert p.input_cny_per_mtok == 0.0
    assert p.output_cny_per_mtok == 0.0


# ============================ CostEstimator ============================
def test_estimate_converts_tokens_to_cny() -> None:
    """单价单位是元/百万 token。"""
    est = CostEstimator(ModelPricing(model="m", input_cny_per_mtok=1.0, output_cny_per_mtok=2.0))
    result = est.estimate(TokenUsage(prompt_tokens=1_000_000, completion_tokens=1_000_000))
    assert result.cost_cny == pytest.approx(3.0)


def test_estimate_input_only() -> None:
    est = CostEstimator(ModelPricing(model="m", input_cny_per_mtok=0.8))
    result = est.estimate(TokenUsage(prompt_tokens=500_000))
    assert result.cost_cny == pytest.approx(0.4)


def test_estimate_output_is_expensive() -> None:
    est = CostEstimator(ModelPricing(model="m", input_cny_per_mtok=1.0, output_cny_per_mtok=4.0))
    result = est.estimate(TokenUsage(prompt_tokens=1000, completion_tokens=1000))
    # 输出贵 4 倍
    assert result.cost_cny == pytest.approx(0.005)


def test_estimate_zero_usage_is_free() -> None:
    est = CostEstimator(ModelPricing(model="m", input_cny_per_mtok=1.0))
    result = est.estimate(TokenUsage())
    assert result.cost_cny == 0.0
    assert result.is_free


def test_estimate_unknown_model_is_free() -> None:
    """模型不匹配 → 不计价（但调用方可见 is_free）。"""
    est = CostEstimator(ModelPricing(model="m", input_cny_per_mtok=1.0))
    result = est.estimate(TokenUsage(prompt_tokens=1_000_000), model="other")
    assert result.cost_cny == 0.0
    assert result.is_free
    assert result.model == "other"


def test_estimate_carries_usage() -> None:
    est = CostEstimator()
    usage = TokenUsage(prompt_tokens=7, completion_tokens=3)
    assert est.estimate(usage).usage == usage


# ============================ UsageLedger ============================
def test_ledger_records_tokens() -> None:
    ledger = UsageLedger()
    ledger.record("u1", TokenUsage(prompt_tokens=100, completion_tokens=50))
    assert ledger.tokens_used("u1") == 150


def test_ledger_is_per_user() -> None:
    ledger = UsageLedger()
    ledger.record("u1", TokenUsage(prompt_tokens=100))
    ledger.record("u2", TokenUsage(prompt_tokens=200))
    assert ledger.tokens_used("u1") == 100
    assert ledger.tokens_used("u2") == 200


def test_ledger_accumulates() -> None:
    ledger = UsageLedger()
    ledger.record("u1", TokenUsage(prompt_tokens=100))
    total = ledger.record("u1", TokenUsage(prompt_tokens=50))
    assert total == 150


def test_ledger_no_limit_never_over() -> None:
    ledger = UsageLedger(user_daily_token_limit=0)
    ledger.record("u1", TokenUsage(prompt_tokens=10_000_000))
    assert not ledger.is_over_limit("u1")


def test_ledger_over_limit() -> None:
    ledger = UsageLedger(user_daily_token_limit=100)
    ledger.record("u1", TokenUsage(prompt_tokens=101))
    assert ledger.is_over_limit("u1")


def test_ledger_at_limit_is_not_over() -> None:
    """恰好等于上限不算超（严格大于才超）。"""
    ledger = UsageLedger(user_daily_token_limit=100)
    ledger.record("u1", TokenUsage(prompt_tokens=100))
    assert not ledger.is_over_limit("u1")


def test_ledger_projection_counts_toward_limit() -> None:
    ledger = UsageLedger(user_daily_token_limit=100)
    ledger.record("u1", TokenUsage(prompt_tokens=90))
    assert not ledger.is_over_limit("u1")
    assert ledger.is_over_limit("u1", projected=20)


def test_ledger_remaining() -> None:
    ledger = UsageLedger(user_daily_token_limit=100)
    ledger.record("u1", TokenUsage(prompt_tokens=30))
    assert ledger.remaining("u1") == 70


def test_ledger_remaining_is_none_when_unlimited() -> None:
    assert UsageLedger(user_daily_token_limit=0).remaining("u1") is None


def test_ledger_resets_on_new_day() -> None:
    """跨日自动重置。"""
    ledger = UsageLedger(user_daily_token_limit=100)
    ledger.record("u1", TokenUsage(prompt_tokens=101))
    assert ledger.is_over_limit("u1")
    # 模拟跨日
    ledger._day = dt.date.today() - dt.timedelta(days=1)
    assert ledger.tokens_used("u1") == 0
    assert not ledger.is_over_limit("u1")


def test_ledger_reset() -> None:
    ledger = UsageLedger()
    ledger.record("u1", TokenUsage(prompt_tokens=100))
    ledger.reset()
    assert ledger.tokens_used("u1") == 0
