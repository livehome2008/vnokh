"""SEC-5 限流 / NFR-7 成本围栏单元测试。

**铁律部分**（两个 profile 必须一致）与**运营参数部分**（允许 local/prod 不同）
在测试里显式区分。
"""

from __future__ import annotations

import pytest

from vnokh.config import load_config
from vnokh.services.limits import (
    BUDGET_ALERT_RATIO,
    BUDGET_DEGRADE_RATIO,
    CostFence,
    LimitsConfig,
    RateLimiter,
)

# ============================ 铁律：限流阈值 ============================
IRON_RULE_LIMIT_KEYS = ("ip_rpm", "user_qpm", "user_qpd", "doc_download_per_hour")

#: prod.yaml 的必填环境变量（与 test_config.py 一致）
_PROD_REQUIRED_VARS = {
    "NEO4J_URI": "bolt://neo4j:7687",
    "NEO4J_USER": "neo4j",
    "NEO4J_PASSWORD": "secret",
    "POSTGRES_DSN": "postgresql+psycopg://u:p@h:5432/d",
    "MILVUS_URI": "http://milvus:19530",
    "VLLM_BASE_URL": "http://vllm:8000",
    "LANGFUSE_BASE_URL": "http://langfuse:3000",
    "VNOKH_AUDIT_DSN": "postgresql+psycopg://u:p@h:5432/d",
    "TEI_BASE_URL": "http://tei:8080",
    "TEI_RERANKER_BASE_URL": "http://tei:8080",
    "REDIS_URL": "redis://redis:6379/0",
    "VNOKH_FTS_PATH": "./data/test-fts.db",
}


@pytest.fixture(autouse=True)
def _prod_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)


@pytest.mark.parametrize("key", IRON_RULE_LIMIT_KEYS)
def test_iron_rule_limits_are_identical_across_profiles(key: str) -> None:
    """铁律：限流阈值 local/prod 必须一致。"""
    local = load_config("local")
    prod = load_config("prod")
    assert local.get("limits")[key] == prod.get("limits")[key]


def test_daily_budget_is_operational_parameter() -> None:
    """运营参数：日预算额度允许 local/prod 不同。"""
    local = load_config("local")
    prod = load_config("prod")
    assert local.get("limits")["daily_budget_cny"] != prod.get("limits")["daily_budget_cny"]


def test_budget_thresholds_are_iron_rules() -> None:
    """铁律：80% 告警 / 100% 降级的**行为**不随额度缩放而改变。"""
    assert BUDGET_ALERT_RATIO == 0.8
    assert BUDGET_DEGRADE_RATIO == 1.0


# ============================ 限流 ============================
def test_first_request_is_allowed() -> None:
    limiter = RateLimiter(LimitsConfig(ip_rpm=2, user_qpm=10, user_qpd=100))
    assert limiter.check(ip="1.1.1.1", user_id="u1").allowed


def test_ip_rate_limit_is_enforced() -> None:
    limiter = RateLimiter(LimitsConfig(ip_rpm=2, user_qpm=10, user_qpd=100))
    assert limiter.check(ip="1.1.1.1", user_id="u1").allowed
    assert limiter.check(ip="1.1.1.1", user_id="u1").allowed
    decision = limiter.check(ip="1.1.1.1", user_id="u1")
    assert decision.rejected
    assert decision.dimension == "ip"


def test_user_qpm_is_enforced() -> None:
    limiter = RateLimiter(LimitsConfig(ip_rpm=100, user_qpm=2, user_qpd=100))
    limiter.check(ip="1.1.1.1", user_id="u1")
    limiter.check(ip="2.2.2.2", user_id="u1")
    decision = limiter.check(ip="3.3.3.3", user_id="u1")
    assert decision.rejected
    assert decision.dimension == "user_qpm"


def test_user_qpd_is_enforced() -> None:
    limiter = RateLimiter(LimitsConfig(ip_rpm=100, user_qpm=100, user_qpd=2))
    limiter.check(ip="1.1.1.1", user_id="u1")
    limiter.check(ip="1.1.1.1", user_id="u1")
    decision = limiter.check(ip="1.1.1.1", user_id="u1")
    assert decision.rejected
    assert decision.dimension == "user_qpd"


def test_different_users_have_independent_quotas() -> None:
    limiter = RateLimiter(LimitsConfig(ip_rpm=100, user_qpm=1, user_qpd=100))
    assert limiter.check(ip="1.1.1.1", user_id="u1").allowed
    assert limiter.check(ip="2.2.2.2", user_id="u2").allowed


def test_window_slides_over_time() -> None:
    """滑动窗口：超过时间窗后配额恢复。"""
    limiter = RateLimiter(LimitsConfig(ip_rpm=1, user_qpm=100, user_qpd=100))
    assert limiter.check(ip="1.1.1.1", user_id="u1", now=0.0).allowed
    assert limiter.check(ip="1.1.1.1", user_id="u1", now=1.0).rejected
    # 61 秒后，分钟窗口已滑过
    assert limiter.check(ip="1.1.1.1", user_id="u1", now=61.0).allowed


def test_reset_clears_state() -> None:
    limiter = RateLimiter(LimitsConfig(ip_rpm=1, user_qpm=100, user_qpd=100))
    limiter.check(ip="1.1.1.1", user_id="u1")
    limiter.reset()
    assert limiter.check(ip="1.1.1.1", user_id="u1").allowed


# ============================ 成本围栏 ============================
def test_budget_under_80_percent_is_normal() -> None:
    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(50.0)
    decision = fence.check()
    assert decision.allowed
    assert not decision.alert
    assert not decision.degrade


def test_budget_at_80_percent_triggers_alert() -> None:
    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(80.0)
    decision = fence.check()
    assert decision.allowed
    assert decision.alert
    assert not decision.degrade


def test_budget_at_100_percent_triggers_degrade() -> None:
    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(100.0)
    decision = fence.check()
    assert not decision.allowed
    assert decision.degrade
    assert decision.alert


def test_budget_over_100_percent_still_degrades() -> None:
    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(150.0)
    assert fence.check().degrade


def test_zero_budget_is_fail_closed() -> None:
    """额度非正 → fail-closed（视为已超支）。"""
    fence = CostFence(LimitsConfig(daily_budget_cny=0.0))
    decision = fence.check()
    assert not decision.allowed
    assert decision.degrade


def test_usage_ratio_is_reported() -> None:
    fence = CostFence(LimitsConfig(daily_budget_cny=200.0))
    fence.add(50.0)
    assert fence.usage_ratio() == pytest.approx(0.25)


def test_negative_cost_is_ignored() -> None:
    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(-10.0)
    assert fence.spent == 0.0


# ============================ 配置装配 ============================
def test_limits_config_from_raw() -> None:
    cfg = LimitsConfig.from_config({"ip_rpm": 5, "daily_budget_cny": 12.5})
    assert cfg.ip_rpm == 5
    assert cfg.daily_budget_cny == 12.5
    # 缺项回落默认值
    assert cfg.user_qpm == 20


def test_limits_config_defaults_when_empty() -> None:
    cfg = LimitsConfig.from_config({})
    assert cfg.ip_rpm == 100
    assert cfg.user_qpm == 20
    assert cfg.user_qpd == 200


def test_limits_config_reads_real_profiles() -> None:
    for profile in ("local", "prod"):
        cfg = LimitsConfig.from_config(load_config(profile).get("limits", {}) or {})
        assert cfg.ip_rpm > 0
        assert cfg.user_qpm > 0
        assert cfg.user_qpd > 0
        assert cfg.daily_budget_cny > 0
