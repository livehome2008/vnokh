"""配置加载单元测试（NFR-8 双态架构）。"""

from __future__ import annotations

import pytest

from vnokh.config import ConfigError, load_config, load_profile_from_env

#: prod.yaml 中标记为必填的环境变量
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


def test_local_config_loads() -> None:
    cfg = load_config("local")
    assert cfg.profile == "local"
    assert cfg.get("graph.provider") == "memory"
    assert cfg.get("llm.provider") == "fake"
    assert cfg.get("reasoning.max_hops") == 3
    assert cfg.get("safety.output_gateway.fail_closed") is True


def test_local_config_has_no_vehicle_control_endpoint() -> None:
    """SEC-9：图库与车控网零连接 —— 配置里不得出现车控/远程控制端点。"""
    cfg = load_config("local")
    raw = str(cfg.raw).lower()
    for forbidden in ("tbox_control", "remote_unlock", "cmd_", "vehicle_control", "can_bus"):
        assert forbidden not in raw


def test_missing_config_file_raises(tmp_path) -> None:
    with pytest.raises(ConfigError, match="配置文件不存在"):
        load_config("nonexistent", config_dir=tmp_path)


def test_get_returns_default_for_missing_key() -> None:
    cfg = load_config("local")
    assert cfg.get("does.not.exist") is None
    assert cfg.get("does.not.exist", "fallback") == "fallback"


def test_require_raises_for_missing_key() -> None:
    cfg = load_config("local")
    with pytest.raises(ConfigError, match="缺少必需项"):
        cfg.require("does.not.exist")


def test_prod_config_requires_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产配置缺少必填变量 → 启动即失败（fail-fast）。"""
    for var in _PROD_REQUIRED_VARS:
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ConfigError):
        load_config("prod")


def test_prod_config_loads_with_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    cfg = load_config("prod")
    assert cfg.get("graph.provider") == "neo4j"
    assert cfg.get("llm.provider") == "vllm"
    assert cfg.get("graph.neo4j.uri") == "bolt://neo4j:7687"


#: 铁律阈值类配置 —— 两个 profile 必须**完全一致**（NFR-8 双态架构）。
#: 这些值决定业务行为（跳数上限、置信阈值、熔断时限、fail-closed 开关），
#: 不随部署规模缩放；不一致即视为铁律被绕过。
IRON_RULE_PATHS: tuple[str, ...] = (
    "reasoning.max_hops",
    "reasoning.decay",
    "reasoning.min_confidence",
    "reasoning.min_edge_confidence",
    "recall.graph_timeout_ms",
    "recall.top_k",
    "recall.per_source_k",
    "recall.min_score",
    "safety.output_gateway.fail_closed",
    "safety.danger_trie.fail_closed",
    "safety.confirmation_cards.enabled",
    "safety.confirmation_cards.categories",
    "limits.ip_rpm",
    "limits.user_qpm",
    "limits.user_qpd",
    "limits.doc_download_per_hour",
)

#: 运营参数类配置 —— 允许随部署规模缩放（**不是**铁律）。
#: 典型：成本围栏（daily_budget_cny），随流量/模型部署规模放大。
OPERATIONAL_PATHS: tuple[str, ...] = (
    "limits.daily_budget_cny",
)


def test_local_and_prod_have_same_business_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """双态架构：铁律阈值在两个 profile 下必须一致。"""
    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    local = load_config("local")
    prod = load_config("prod")
    for path in IRON_RULE_PATHS:
        assert local.get(path) == prod.get(path), f"{path} 属铁律阈值，local/prod 下必须一致"


def test_operational_params_may_differ_between_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """运营参数允许 local/prod 取不同值（成本围栏随部署规模缩放）。"""
    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    local = load_config("local")
    prod = load_config("prod")
    for path in OPERATIONAL_PATHS:
        assert local.get(path) is not None, f"{path} 缺失"
        assert prod.get(path) is not None, f"{path} 缺失"


def test_cost_budget_scales_between_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """成本围栏是运营参数，允许随部署规模放大（不是铁律）。"""
    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    local = load_config("local")
    prod = load_config("prod")
    assert prod.get("limits.daily_budget_cny") > local.get("limits.daily_budget_cny")


def test_profile_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    assert load_profile_from_env().profile == "local"
