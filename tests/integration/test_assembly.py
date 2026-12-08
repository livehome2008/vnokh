"""装配层测试 —— 验证 ``config/*.yaml`` 真正驱动运行时（NFR-8 双态架构）。

M0 遗留项 D 的回归防线：配置文件不得形同虚设。
"""

from __future__ import annotations

import pytest

from vnokh.api.app import _default_state, build_app, register_routes
from vnokh.config import load_profile_from_env
from vnokh.services.limits import LimitsConfig

pytestmark = pytest.mark.integration


@pytest.fixture
def state():
    return _default_state()


# ---------- 配置 → 运行时 ----------
def test_limits_come_from_config(state) -> None:
    """限流配置来自 config/local.yaml，而非硬编码。"""
    assert state.limits is not None
    assert state.limits.ip_rpm == 100
    assert state.limits.user_qpm == 20
    assert state.limits.user_qpd == 200
    assert state.limits.daily_budget_cny == 500.0


def test_recall_config_comes_from_config(state) -> None:
    assert state.orchestrator._retriever.config.top_k == 20
    assert state.orchestrator._retriever.config.per_source_k == 50


def test_reasoning_config_comes_from_config(state) -> None:
    cfg = state.orchestrator._reasoner.config
    assert cfg.max_hops == 3
    assert cfg.decay == 0.75
    assert cfg.min_confidence == 0.35


def test_embedder_dim_comes_from_config(state) -> None:
    assert state.vector_store is not None
    assert state.vector_store._dim == 1024


def test_observability_is_wired(state) -> None:
    assert state.observability is not None
    assert "vnokh_query_total" in state.observability.metrics.render()


def test_rate_limiter_and_budget_are_wired(state) -> None:
    """限流器与成本围栏已注入编排器（不是 None 占位）。"""
    assert state.orchestrator._limiter is not None
    assert state.orchestrator._budget is not None
    assert state.orchestrator._budget.budget == 500.0


def test_entity_linker_is_wired(state) -> None:
    assert state.orchestrator._linker is not None


# ---------- 四路召回不再有空实现 ----------
def test_all_four_recall_paths_are_implemented(state) -> None:
    """向量/BM25/SQL 三路不得再是 `lambda q: []` 空壳。"""
    retriever = state.orchestrator._retriever
    assert retriever._vector is not None
    assert retriever._bm25 is not None
    assert retriever._sql is not None
    assert retriever._graph is not None


def test_vector_and_bm25_recall_work_with_seeded_chunks(state) -> None:
    """向量化 + 分词入库后，向量路与 BM25 路都能召回。"""
    from vnokh.adapters.memory_stores import tokenize
    from vnokh.domain.models import Chunk

    chunk = Chunk(
        chunk_uid="chunk-x",
        doc_id="doc-x",
        version=1,
        strategy="s1",
        text="高压配电盒紧固扭矩为 25 N·m。",
    )
    state.vector_store.upsert(chunk, state.embedder.embed([chunk.text])[0])
    state.keyword_store.upsert(chunk, tokenize(chunk.text))

    vector_hits = state.orchestrator._retriever._vector("高压配电盒扭矩")
    bm25_hits = state.orchestrator._retriever._bm25("高压配电盒扭矩")
    assert vector_hits
    assert bm25_hits


def test_meta_store_roundtrip(state) -> None:
    from vnokh.domain.enums import AuthorityRank, DocType
    from vnokh.domain.models import Document

    doc = Document(
        doc_id="d-1",
        version=1,
        title="手册",
        doc_type=DocType.MANUAL,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
    )
    state.meta_store.put_document(doc)
    assert state.meta_store.get_document("d-1").title == "手册"


# ---------- profile 切换 ----------
def test_profile_from_env_switches_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    cfg = load_profile_from_env()
    assert cfg.profile == "local"
    assert LimitsConfig.from_config(cfg.get("limits", {})).ip_rpm == 100


# ---------- prod provider 分发（已知缺口，回归防线） ----------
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


def test_provider_config_keys_are_dispatched() -> None:
    """provider 分发必须读取 ``*.provider`` 配置键（NFR-8 双态架构）。

    M0 遗留缺口已修复：此前装配层从不读这些键，导致 prod profile 静默以
    memory+fake 启动。本测试是回归防线。
    """
    from vnokh.config import load_config
    from vnokh.services.assembly import ProviderDispatcher

    dispatcher = ProviderDispatcher(load_config("local"))
    for component in ("graph", "vector", "keyword", "meta", "llm", "embedder", "reranker"):
        resolution = dispatcher.resolve(component)
        assert resolution.requested == resolution.resolved
        assert not resolution.degraded


def test_dispatcher_reads_provider_from_config() -> None:
    """分发器确实按配置键取值，而不是硬编码。"""
    from vnokh.config import load_config
    from vnokh.services.assembly import ProviderDispatcher

    local = ProviderDispatcher(load_config("local"))
    assert local.resolve("graph").requested == "memory"
    assert local.resolve("llm").requested == "fake"


def test_healthz_reports_actual_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """healthz 报告**实际 provider**，不只是 profile 名。

    避免"配置写 prod、实际跑 fake"被健康检查掩盖。
    """
    from fastapi.testclient import TestClient

    from vnokh.api.app import build_app, register_routes

    monkeypatch.setenv("VNOKH_PROFILE", "local")
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        body = c.get("/healthz").json()
    assert body["profile"] == "local"
    assert body["providers"]["graph"] == "memory"
    assert body["providers"]["llm"] == "fake"
    assert body["degraded_components"] == []


def test_prod_profile_fails_fast_when_provider_not_implemented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``VNOKH_PROFILE=prod`` 必须**启动即失败**，而不是静默降级。

    prod.yaml 声明的 provider 适配器已于 2026-12-07 全部实现
    （Milvus / FTS5 / PostgreSQL / vLLM / TEI / Redis）。
    但 fail-fast 的**语义没变**：只要配置里出现**未实现**的 provider，
    就必须启动即失败 —— 否则生产部署会静默降级，
    以 fake 模型 + 内存图库照常 ``status: ok`` 起来，没有任何报错信号。
    """
    from vnokh.config import ConfigError

    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setenv("VNOKH_PROFILE", "prod")
    # 注入一个未实现的 provider（绕过 prod.yaml 的合法值）
    monkeypatch.setenv("VNOKH_VECTOR_PROVIDER", "milvus_lite")

    with pytest.raises(ConfigError):
        _default_state()


def test_prod_profile_rejects_memory_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prod 形态禁止内存态组件（fail-closed）。

    内存态的元数据库 / 限流后端 / 审计存储在生产里等于**没有**：
    进程重启即丢（文档版本真相源消失），配额按副本数放大（滥用防线失效），
    审计不落独立存储（不满足 SEC-8）。正确行为是启动即失败。
    """
    from vnokh.config import ConfigError

    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setenv("VNOKH_PROFILE", "prod")
    monkeypatch.setenv("VNOKH_META_PROVIDER", "memory")

    with pytest.raises(ConfigError):
        _default_state()


    from fastapi.testclient import TestClient

    monkeypatch.setenv("VNOKH_PROFILE", "local")
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        body = c.get("/healthz").json()
    assert body["profile"] == "local"
    assert body["providers"]["graph"] == "memory"
    assert body["providers"]["llm"] == "fake"
    assert body["degraded_components"] == []


def test_local_profile_uses_memory_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """local profile 正常装配（memory + fake）。"""
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    state = _default_state()
    assert state.graph.__class__.__name__ == "InMemoryGraphStore"
    assert state.vector_store.__class__.__name__ == "InMemoryVectorStore"
    assert state.keyword_store.__class__.__name__ == "InMemoryKeywordStore"
    assert state.meta_store.__class__.__name__ == "InMemoryMetaStore"
    assert state.orchestrator._llm.__class__.__name__ == "FakeLLM"


def test_graph_cache_provider_is_dispatched(monkeypatch: pytest.MonkeyPatch) -> None:
    """图缓存 provider 走装配层分发（M3 / PRD 风险 6）。"""
    from vnokh.config import load_config
    from vnokh.services.assembly import ProviderDispatcher

    dispatcher = ProviderDispatcher(load_config("local"))
    resolution = dispatcher.resolve("graph_cache")
    assert resolution.requested == resolution.resolved
    assert not resolution.degraded


def test_prod_profile_uses_redis_graph_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """prod 形态的图缓存默认 redis（多副本共享热点子图）。

    与限流同一个坑：进程内缓存在多副本下各自为政，
    命中率低且图库负载按副本数放大。
    """
    from vnokh.config import load_config
    from vnokh.services.assembly import ProviderDispatcher

    for var, value in _PROD_REQUIRED_VARS.items():
        monkeypatch.setenv(var, value)
    dispatcher = ProviderDispatcher(load_config("prod"))
    assert dispatcher.resolve("graph_cache").resolved == "redis"
