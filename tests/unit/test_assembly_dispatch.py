"""provider 分发 + fail-fast 单元测试（NFR-8 双态架构）。"""

from __future__ import annotations

import pytest

from vnokh.config import AppConfig, ConfigError
from vnokh.services.assembly import (
    ALLOW_DEGRADE,
    DEFAULT_PROVIDER,
    IMPLEMENTED_PROVIDERS,
    ProviderDispatcher,
)


def _config(profile: str = "local", **providers: str) -> AppConfig:
    raw: dict = {}
    for component, provider in providers.items():
        raw[component] = {"provider": provider}
    return AppConfig(profile=profile, raw=raw)


# ============================ 已实现的 provider ============================
def test_memory_providers_resolve() -> None:
    d = ProviderDispatcher(_config(graph="memory", llm="fake"))
    assert d.resolve("graph").resolved == "memory"
    assert d.resolve("llm").resolved == "fake"
    assert not d.resolve("graph").degraded


def test_neo4j_is_implemented() -> None:
    """Neo4j 适配器已存在 → prod 的 graph provider 可解析。"""
    d = ProviderDispatcher(_config(graph="neo4j"))
    assert d.resolve("graph").resolved == "neo4j"


def test_missing_provider_key_falls_back_to_default() -> None:
    d = ProviderDispatcher(_config())
    assert d.resolve("graph").resolved == DEFAULT_PROVIDER["graph"]
    assert d.resolve("llm").resolved == DEFAULT_PROVIDER["llm"]


# ============================ fail-fast ============================
def test_unimplemented_provider_fails_fast() -> None:
    """未实现的 provider → 抛错，**不**静默回退。"""
    d = ProviderDispatcher(_config(vector="milvus_lite"))
    with pytest.raises(ConfigError, match="provider 不可用"):
        d.resolve("vector")


def test_fail_fast_message_mentions_component_and_provider() -> None:
    d = ProviderDispatcher(_config(profile="prod", keyword="tantivy"))
    with pytest.raises(ConfigError) as exc:
        d.resolve("keyword")
    msg = str(exc.value)
    assert "keyword" in msg
    assert "tantivy" in msg
    assert "prod" in msg


def test_fail_fast_lists_implemented_providers() -> None:
    d = ProviderDispatcher(_config(vector="milvus_lite"))
    with pytest.raises(ConfigError) as exc:
        d.resolve("vector")
    assert "memory" in str(exc.value)


def test_resolve_all_fails_on_first_unimplemented() -> None:
    d = ProviderDispatcher(_config(vector="milvus_lite", llm="fake"))
    with pytest.raises(ConfigError):
        d.resolve_all(("graph", "vector", "llm"))


# ============================ 显式降级 ============================
def test_degrade_requires_explicit_whitelist() -> None:
    """降级必须是显式决定 —— 默认白名单为空。"""
    assert ALLOW_DEGRADE == frozenset()
    d = ProviderDispatcher(_config(vector="milvus_lite"))
    with pytest.raises(ConfigError):
        d.resolve("vector")


def test_whitelisted_component_degrades_with_trace() -> None:
    d = ProviderDispatcher(_config(vector="milvus_lite"), allow_degrade=frozenset({"vector"}))
    resolution = d.resolve("vector")
    assert resolution.degraded
    assert resolution.resolved == "memory"
    assert resolution.requested == "milvus_lite"
    assert "降级" in resolution.reason


def test_degradation_is_reported_in_result() -> None:
    d = ProviderDispatcher(_config(vector="milvus_lite"), allow_degrade=frozenset({"vector"}))
    result = d.resolve_all(("graph", "vector"))
    assert result.has_degradation
    assert [r.component for r in result.degraded] == ["vector"]
    assert result.by_component("graph") is not None
    assert result.by_component("nonexistent") is None


# ============================ 实现清单 ============================
def test_implemented_providers_cover_defaults() -> None:
    """默认 provider 必须都在已实现清单里（否则 local 都起不来）。"""
    for component, default in DEFAULT_PROVIDER.items():
        assert default in IMPLEMENTED_PROVIDERS[component]


def test_prod_providers_are_implemented() -> None:
    """prod.yaml 声明的 provider **必须已实现** —— 否则 prod 形态起不来。

    这是 2026-12-07 补齐 prod 适配器（Milvus / FTS5 / PostgreSQL / vLLM / TEI /
    Redis）后的回归防线：prod.yaml 与 ``IMPLEMENTED_PROVIDERS`` 一旦漂移，
    本测试立刻失败，而不是等到部署时才暴露"配置写了但起不来"。
    """
    for component, provider in (
        ("vector", "milvus"),
        ("keyword", "fts5"),
        ("meta", "postgres"),
        ("llm", "vllm"),
        ("embedder", "tei"),
        ("reranker", "tei"),
        ("audit", "postgres"),
        ("rate_limit", "redis"),
    ):
        assert provider in IMPLEMENTED_PROVIDERS[component], (
            f"{component}.provider={provider} 未实现 —— "
            f"请实现该适配器或从 config/prod.yaml 中移除"
        )


def test_prod_config_providers_are_all_implemented(monkeypatch: pytest.MonkeyPatch) -> None:
    """prod.yaml 里写的每个 ``*.provider`` 都必须已实现。"""
    from vnokh.config import load_config

    for var, value in (
        ("NEO4J_URI", "bolt://neo4j:7687"),
        ("NEO4J_USER", "neo4j"),
        ("NEO4J_PASSWORD", "secret"),
        ("POSTGRES_DSN", "postgresql+psycopg://u:p@h:5432/d"),
        ("MILVUS_URI", "http://milvus:19530"),
        ("VLLM_BASE_URL", "http://vllm:8000"),
        ("LANGFUSE_BASE_URL", "http://langfuse:3000"),
        ("VNOKH_AUDIT_DSN", "postgresql+psycopg://u:p@h:5432/d"),
        ("TEI_BASE_URL", "http://tei:8080"),
        ("TEI_RERANKER_BASE_URL", "http://tei:8080"),
        ("REDIS_URL", "redis://redis:6379/0"),
    ):
        monkeypatch.setenv(var, value)
    prod = load_config("prod")
    for component, implemented in IMPLEMENTED_PROVIDERS.items():
        configured = prod.get(f"{component}.provider")
        if not configured:
            continue
        assert configured in implemented, (
            f"prod.yaml 声明 {component}.provider={configured}，但该 provider 未实现"
        )
