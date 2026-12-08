"""prod 形态端到端装配测试 —— **不依赖外部服务**。

**要验证的核心命题**：``VNOKH_PROFILE=prod`` 现在**能真实装配**，
而不是"起不来"或"静默降级到 fake"。

prod 形态的组件（PostgreSQL / Milvus / vLLM / TEI / Redis）都是外部服务，
测试环境里没有。本测试断言的是**装配逻辑**（真正会出错的地方）：

1. 装配出的**组件类型**与 **provider 名**正确；
2. prod 形态下**内存态组件一律被拒**（fail-closed）。

外部服务的连通性由部署环境的冒烟测试负责，不在单测里假装。
"""

from __future__ import annotations

import pytest

from vnokh.config import ConfigError
from vnokh.services.assembly import (
    IMPLEMENTED_PROVIDERS,
    ProviderDispatcher,
    build_audit_store,
    build_embedder,
    build_keyword_store,
    build_llm,
    build_meta_store,
    build_rate_limit_backend,
    build_reranker,
    build_vector_store,
)

_PROD_ENV = {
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
    "VNOKH_FTS_PATH": "./data/test-prod-fts.db",
}


@pytest.fixture()
def prod_config(monkeypatch: pytest.MonkeyPatch):
    from vnokh.config import load_config

    for var, value in _PROD_ENV.items():
        monkeypatch.setenv(var, value)
    return load_config("prod")


# ============================ prod 装配 ============================
def test_prod_dispatcher_resolves_all_providers(prod_config) -> None:
    dispatcher = ProviderDispatcher(prod_config)
    for component in (
        "graph",
        "vector",
        "keyword",
        "meta",
        "llm",
        "embedder",
        "reranker",
        "audit",
        "rate_limit",
    ):
        resolution = dispatcher.resolve(component)
        assert not resolution.degraded, f"{component} 发生了降级"


def test_prod_builds_postgres_meta_store(prod_config) -> None:
    assert build_meta_store(prod_config, "postgres").__class__.__name__ == "PostgresMetaStore"


def test_prod_builds_fts5_keyword_store(prod_config) -> None:
    assert build_keyword_store(prod_config, "fts5").__class__.__name__ == "FTS5KeywordStore"


def test_prod_builds_milvus_vector_store(prod_config) -> None:
    assert build_vector_store(prod_config, "milvus").__class__.__name__ == "MilvusVectorStore"


def test_prod_builds_vllm_client(prod_config) -> None:
    """vLLM 客户端必须在构造时通过 SEC-4 内网校验。"""
    assert build_llm(prod_config, "vllm").__class__.__name__ == "VLLMClient"


def test_prod_builds_tei_embedder_and_reranker(prod_config) -> None:
    assert build_embedder(prod_config, "tei").__class__.__name__ == "TEIEmbedder"
    assert build_reranker(prod_config, "tei").__class__.__name__ == "TEIReranker"


def test_prod_builds_postgres_audit_store(prod_config) -> None:
    assert build_audit_store(prod_config, "postgres").__class__.__name__ == "PostgresAuditStore"


def test_prod_builds_redis_rate_limit_backend(prod_config) -> None:
    assert build_rate_limit_backend(prod_config, "redis").__class__.__name__ == "RedisRateLimitBackend"


# ============================ prod 禁止内存态 ============================
@pytest.mark.parametrize(
    ("builder", "component"),
    [
        (build_meta_store, "meta"),
        (build_audit_store, "audit"),
        (build_rate_limit_backend, "rate_limit"),
    ],
)
def test_prod_rejects_memory_providers(prod_config, builder, component: str) -> None:
    """prod 形态用内存态 → 启动即失败。

    - ``meta``：文档版本与分片的唯一真相源，进程重启即丢 = 知识库消失。
    - ``audit``：不满足 SEC-8『独立存储只读保留 180 天』。
    - ``rate_limit``：配额按副本数线性放大 = 滥用防线失效。
    """
    with pytest.raises(ConfigError):
        builder(prod_config, "memory")


# ============================ provider 清单一致性 ============================
def test_all_implemented_providers_have_a_builder(prod_config) -> None:
    """每个已实现 provider 都必须有对应的构造入口 —— 清单与实现不能漂移。"""
    from vnokh.config import load_config

    local = load_config("local")
    builders = {
        "meta": build_meta_store,
        "vector": build_vector_store,
        "keyword": build_keyword_store,
        "llm": build_llm,
        "embedder": build_embedder,
        "reranker": build_reranker,
        "audit": build_audit_store,
        "rate_limit": build_rate_limit_backend,
    }
    for component, builder in builders.items():
        for provider in IMPLEMENTED_PROVIDERS[component]:
            if provider == "memory" and component in {"meta", "audit", "rate_limit"}:
                # prod 禁止 memory，但 local 允许 —— 用 local profile 验证
                builder(local, provider)
                continue
            builder(prod_config, provider)


def test_unknown_provider_is_rejected(prod_config) -> None:
    with pytest.raises(ConfigError):
        build_llm(prod_config, "openai")
