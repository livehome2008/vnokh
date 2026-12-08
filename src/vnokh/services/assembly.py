"""装配层 —— 把 ``config/*.yaml`` 翻译成运行时的组件实例（NFR-8 双态架构）。

M0 遗留缺口：装配层此前**从不读取** ``*.provider`` 配置键，
因此 ``VNOKH_PROFILE=prod`` 会**静默**以 memory+fake 启动 ——
配置写得对，行为却不跟随，是比"适配器没写"更危险的失败模式
（生产部署时没有任何报错信号）。

本模块确立三条规则：

1. **provider 分发** —— ``graph.provider`` / ``vector.provider`` /
   ``keyword.provider`` / ``meta.provider`` / ``llm.provider`` 决定实际组件。
2. **fail-fast** —— 请求了**未实现**的 provider 时**启动即失败**，
   绝不静默回退到 local 形态。
3. **可降级项显式化** —— 只有明确标注为"可降级"的组件才允许回退，
   且回退时必须留痕（``AssemblyResult.degraded``）。


M1 追加：**审计存储**（SEC-8）也走 provider 分发 —— ``audit.provider``
决定审计落 SQLite 还是 PostgreSQL。生产默认必须持久化，内存态需显式声明。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from vnokh.config import AppConfig, ConfigError

#: 各组件的默认 provider（配置缺项时的兜底）
DEFAULT_PROVIDER: dict[str, str] = {
    "graph": "memory",
    "vector": "memory",
    "keyword": "memory",
    "meta": "memory",
    "llm": "fake",
    "embedder": "fake",
    "reranker": "fake",
    # 审计存储（SEC-8）—— 默认 sqlite（本地单文件持久化）
    "audit": "sqlite",
    # 链路追踪（FR-13 / PRD 11.4）—— 默认 memory（进程内环形缓冲）
    "tracing": "memory",
    # 限流计数后端（SEC-5）—— 默认 memory（进程内；多副本必须换 redis）
    "rate_limit": "memory",
    # 图缓存后端（M3 / PRD 风险 6）—— 默认 memory（进程内 LRU + TTL）
    "graph_cache": "memory",
}

#: 已实现的 provider（按组件）
IMPLEMENTED_PROVIDERS: dict[str, frozenset[str]] = {
    "graph": frozenset({"memory", "neo4j"}),
    "vector": frozenset({"memory", "milvus"}),
    "keyword": frozenset({"memory", "fts5"}),
    "meta": frozenset({"memory", "postgres"}),
    "llm": frozenset({"fake", "vllm"}),
    "embedder": frozenset({"fake", "tei"}),
    "reranker": frozenset({"fake", "tei"}),
    # 审计存储（SEC-8）
    "audit": frozenset({"memory", "sqlite", "postgres"}),
    # 链路追踪（FR-13）—— memory / otlp / langfuse
    "tracing": frozenset({"memory", "otlp", "langfuse"}),
    # 限流计数后端（SEC-5）
    "rate_limit": frozenset({"memory", "redis"}),
    # 图缓存后端（M3 / PRD 风险 6：缓存热点子图）
    "graph_cache": frozenset({"memory", "redis"}),
}

#: 允许在 provider 未实现时降级到 local 形态的组件。
#:
#: **默认为空** —— 降级必须是显式决定，不能默认发生。
#: 每个进入降级的组件都会在 ``AssemblyResult.degraded`` 中留痕。
ALLOW_DEGRADE: frozenset[str] = frozenset()


@dataclass
class ProviderResolution:
    """单个组件的 provider 解析结果。"""

    component: str
    requested: str
    resolved: str
    #: 是否发生了降级（requested != resolved）
    degraded: bool = False
    #: 降级原因
    reason: str = ""


@dataclass
class AssemblyResult:
    """provider 分发结果。"""

    resolutions: list[ProviderResolution] = field(default_factory=list)

    @property
    def degraded(self) -> list[ProviderResolution]:
        return [r for r in self.resolutions if r.degraded]

    @property
    def has_degradation(self) -> bool:
        return bool(self.degraded)

    def by_component(self, component: str) -> ProviderResolution | None:
        for r in self.resolutions:
            if r.component == component:
                return r
        return None


class ProviderDispatcher:
    """provider 分发 + fail-fast 校验。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        allow_degrade: frozenset[str] = ALLOW_DEGRADE,
    ) -> None:
        self._config = config
        self._allow_degrade = allow_degrade

    def resolve(self, component: str) -> ProviderResolution:
        """解析单个组件的 provider。

        - 请求的 provider **已实现** → 直接采用。
        - 请求的 provider **未实现**且该组件**不允许降级** → 抛
          :class:`ConfigError`（fail-fast，启动即失败）。
        - 请求的 provider **未实现**但允许降级 → 回退到默认 provider
          并留痕。
        """
        requested = str(self._config.get(f"{component}.provider", "") or "").strip()
        if not requested:
            requested = DEFAULT_PROVIDER.get(component, "memory")

        implemented = IMPLEMENTED_PROVIDERS.get(component, frozenset())
        if requested in implemented:
            return ProviderResolution(component=component, requested=requested, resolved=requested)

        fallback = DEFAULT_PROVIDER.get(component, "memory")
        if component in self._allow_degrade:
            return ProviderResolution(
                component=component,
                requested=requested,
                resolved=fallback,
                degraded=True,
                reason=(
                    f"provider '{requested}' 尚未实现，已降级为 '{fallback}'"
                    f"（{component} 在 ALLOW_DEGRADE 白名单内）"
                ),
            )

        raise ConfigError(
            f"provider 不可用：{component}.provider = '{requested}' 尚未实现。"
            f"当前已实现：{sorted(implemented) or '（无）'}。"
            f"请实现该适配器，或在 config/{self._config.profile}.yaml 中改用已实现的 provider。"
            f"（为避免生产环境静默降级，此处 fail-fast 而非回退。）"
        )

    def resolve_all(self, components: tuple[str, ...]) -> AssemblyResult:
        """批量解析；任一组件不可用即抛错。"""
        return AssemblyResult(resolutions=[self.resolve(c) for c in components])


def resolve_model_name(config: AppConfig, component: str, provider: str) -> str:
    """解析组件的模型名。

    查找顺序（先具体后笼统）：

    1. ``<component>.<provider>.model`` —— 具体的 provider 段（prod 的 ``llm.vllm.model``）
    2. ``<component>.model`` —— 通用模型名
    3. provider 名本身 —— 兜底（如 ``fake``）

    找不到时返回 ``"unknown"``（此时计价按 0 计，不阻断）。
    """
    candidates = (
        f"{component}.{provider}.model",
        f"{component}.model",
    )
    for path in candidates:
        value = config.get(path)
        if value:
            return str(value)
    return provider or "unknown"


def resolve_pricing_table(config: AppConfig) -> dict[str, dict]:
    """读取 ``pricing`` 段（模型名 → 单价）。"""
    raw = config.get("pricing", {}) or {}
    return {str(k): dict(v or {}) for k, v in raw.items()}


def build_audit_store(config: AppConfig, provider: str):
    """按 ``audit.provider`` 构造审计存储（SEC-8）。

    | provider | 实现 | 持久化 |
    |---|---|---|
    | ``memory`` | ``InMemoryAuditStore`` | 否（进程重启即丢） |
    | ``sqlite`` | ``SQLiteAuditStore`` | 是（本地单文件） |
    | ``postgres`` | ``PostgresAuditStore`` | 是（企业内网） |

    **prod 形态禁止 ``memory``** —— SEC-8 要求"独立存储只读保留 180 天"，
    内存态不满足。此处直接抛 :class:`ConfigError`（fail-fast），
    而不是静默降级。
    """
    if provider == "memory":
        if config.profile == "prod":
            raise ConfigError(
                "audit.provider = 'memory' 不满足 SEC-8『独立存储只读保留 180 天』。"
                "生产环境请使用 'postgres'（或显式用 'sqlite' 单机持久化）。"
            )
        from vnokh.adapters.audit_store import InMemoryAuditStore

        return InMemoryAuditStore()

    if provider == "sqlite":
        from vnokh.adapters.audit_store import SQLiteAuditStore

        path = config.get("audit.sqlite.path") or "./data/audit.db"
        return SQLiteAuditStore(path)

    if provider == "postgres":
        from vnokh.adapters.postgres_audit_store import PostgresAuditStore

        dsn = config.get("audit.postgres.dsn")
        if not dsn:
            raise ConfigError("audit.provider = 'postgres' 缺少 audit.postgres.dsn 配置。")
        return PostgresAuditStore(str(dsn))

    raise ConfigError(
        f"未知的 audit.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['audit'])}。"
    )


def build_meta_store(config: AppConfig, provider: str):
    """按 ``meta.provider`` 构造元数据库（TA-7）。

    | provider | 实现 |
    |---|---|
    | ``memory`` | ``InMemoryMetaStore`` |
    | ``postgres`` | ``PostgresMetaStore`` |

    **prod 形态禁止 ``memory``** —— 元数据是文档版本与分片的唯一真相源，
    进程重启即丢等于整个知识库消失。
    """
    if provider == "memory":
        if config.profile == "prod":
            raise ConfigError(
                "meta.provider = 'memory' 在生产形态不可用："
                "元数据是文档版本与分片的唯一真相源，进程重启即全部丢失。"
                "请配置 meta.provider = 'postgres'。"
            )
        from vnokh.adapters.memory_stores import InMemoryMetaStore

        return InMemoryMetaStore()

    if provider == "postgres":
        from vnokh.adapters.postgres_meta_store import PostgresMetaStore

        dsn = config.get("meta.postgres.dsn")
        if not dsn:
            raise ConfigError("meta.provider = 'postgres' 缺少 meta.postgres.dsn 配置。")
        return PostgresMetaStore(str(dsn))

    raise ConfigError(
        f"未知的 meta.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['meta'])}。"
    )


def build_vector_store(config: AppConfig, provider: str):
    """按 ``vector.provider`` 构造向量库（TA-5）。"""
    if provider == "memory":
        from vnokh.adapters.memory_stores import InMemoryVectorStore

        return InMemoryVectorStore(dim=int(config.get("embedder.dim", 1024)))

    if provider == "milvus":
        from vnokh.adapters.milvus_vector_store import MilvusVectorStore

        uri = config.get("vector.milvus.uri")
        if not uri:
            raise ConfigError("vector.provider = 'milvus' 缺少 vector.milvus.uri 配置。")
        return MilvusVectorStore(
            str(uri),
            collection=str(config.get("vector.milvus.collection") or "vnokh_chunks"),
            dim=int(config.get("vector.milvus.dim") or config.get("embedder.dim", 1024)),
            partition_by=str(config.get("vector.milvus.partition_by") or "variant_id"),
        )

    raise ConfigError(
        f"未知的 vector.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['vector'])}。"
    )


def build_keyword_store(config: AppConfig, provider: str):
    """按 ``keyword.provider`` 构造关键词库（TA-6）。"""
    if provider == "memory":
        from vnokh.adapters.memory_stores import InMemoryKeywordStore

        return InMemoryKeywordStore()

    if provider == "fts5":
        from vnokh.adapters.fts5_keyword_store import FTS5KeywordStore

        path = config.get("keyword.sqlite.path") or "./data/fts.db"
        return FTS5KeywordStore(str(path))

    raise ConfigError(
        f"未知的 keyword.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['keyword'])}。"
    )


def build_llm(config: AppConfig, provider: str):
    """按 ``llm.provider`` 构造生成模型（TA-9）。"""
    if provider == "fake":
        from vnokh.adapters.fake_models import FakeLLM

        return FakeLLM()

    if provider == "vllm":
        from vnokh.adapters.vllm_client import VLLMClient

        base_url = config.get("llm.vllm.base_url")
        if not base_url:
            raise ConfigError("llm.provider = 'vllm' 缺少 llm.vllm.base_url 配置。")
        return VLLMClient(
            str(base_url),
            model=str(config.get("llm.vllm.model") or config.get("llm.model") or "Qwen3-32B-AWQ"),
            served_model_name=str(config.get("llm.vllm.served_model_name") or "") or None,
            timeout_ms=int(config.get("llm.timeout_ms", 20000)),
            api_key=str(config.get("llm.vllm.api_key") or "") or None,
            max_tokens=int(config.get("llm.max_tokens", 900)),
        )

    raise ConfigError(
        f"未知的 llm.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['llm'])}。"
    )


def build_embedder(config: AppConfig, provider: str):
    """按 ``embedder.provider`` 构造嵌入模型（TA-4）。"""
    if provider == "fake":
        from vnokh.adapters.fake_models import FakeEmbedder

        return FakeEmbedder(dim=int(config.get("embedder.dim", 1024)))

    if provider == "tei":
        from vnokh.adapters.tei_client import TEIEmbedder

        base_url = config.get("embedder.tei.base_url")
        if not base_url:
            raise ConfigError("embedder.provider = 'tei' 缺少 embedder.tei.base_url 配置。")
        return TEIEmbedder(
            str(base_url),
            dim=int(config.get("embedder.dim", 1024)),
            model=str(config.get("embedder.model") or "bge-m3"),
            timeout_ms=int(config.get("embedder.timeout_ms", 20000)),
        )

    raise ConfigError(
        f"未知的 embedder.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['embedder'])}。"
    )


def build_reranker(config: AppConfig, provider: str):
    """按 ``reranker.provider`` 构造重排模型（TA-8）。"""
    if provider == "fake":
        from vnokh.adapters.fake_models import FakeReranker

        return FakeReranker()

    if provider == "tei":
        from vnokh.adapters.tei_client import TEIReranker

        base_url = config.get("reranker.tei.base_url")
        if not base_url:
            raise ConfigError("reranker.provider = 'tei' 缺少 reranker.tei.base_url 配置。")
        return TEIReranker(
            str(base_url),
            model=str(config.get("reranker.model") or "bge-reranker-v2-m3"),
            timeout_ms=int(config.get("reranker.timeout_ms", 20000)),
        )

    raise ConfigError(
        f"未知的 reranker.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['reranker'])}。"
    )


def build_rate_limit_backend(config: AppConfig, provider: str):
    """按 ``rate_limit.provider`` 构造限流计数后端（SEC-5）。

    | provider | 实现 | 多副本 |
    |---|---|---|
    | ``memory`` | ``InMemoryRateLimitBackend`` | ❌ 配额按副本数放大 |
    | ``redis`` | ``RedisRateLimitBackend`` | ✅ 共享配额 |

    **prod 形态禁止 ``memory``** —— ``server.workers=8`` 意味着单进程 8 个
    worker，进程内计数就已经把配额放大 8 倍；再横向扩副本会继续放大。
    这不是性能问题，是滥用防线的失效。
    """
    if provider == "memory":
        if config.profile == "prod":
            raise ConfigError(
                "rate_limit.provider = 'memory' 在生产形态不可用："
                "进程内计数会让配额按副本数线性放大（滥用防线失效）。"
                "请配置 rate_limit.provider = 'redis'。"
            )
        from vnokh.services.limits import InMemoryRateLimitBackend

        return InMemoryRateLimitBackend()

    if provider == "redis":
        from vnokh.adapters.redis_rate_limit import RedisRateLimitBackend

        url = config.get("rate_limit.redis.url")
        if not url:
            raise ConfigError("rate_limit.provider = 'redis' 缺少 rate_limit.redis.url 配置。")
        return RedisRateLimitBackend(str(url))

    raise ConfigError(
        f"未知的 rate_limit.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['rate_limit'])}。"
    )


def build_graph_cache_backend(config: AppConfig, provider: str):
    """按 ``graph_cache.provider`` 构造图缓存后端（M3 / PRD 风险 6）。

    | provider | 实现 | 多副本共享 |
    |---|---|---|
    | ``memory`` | ``InMemoryGraphCache`` | ❌ 各副本各缓存各的 |
    | ``redis`` | ``RedisGraphCache`` | ✅ 跨副本共享热点子图 |

    **prod 形态不禁止 memory** —— 缓存是**纯性能优化**，
    缓存失效只是变慢，不是变错（后端异常 → 直连图库）。
    但多副本部署下 memory 形态的命中率会大打折扣，
    配置里会写明建议。
    """
    if provider == "memory":
        from vnokh.services.cache import InMemoryGraphCache

        return InMemoryGraphCache(
            max_entries=int(config.get("graph_cache.max_entries", 2048)),
            ttl_seconds=float(config.get("graph_cache.ttl_seconds", 300)),
        )

    if provider == "redis":
        from vnokh.adapters.redis_graph_cache import RedisGraphCache

        url = config.get("graph_cache.redis.url")
        if not url:
            raise ConfigError("graph_cache.provider = 'redis' 缺少 graph_cache.redis.url 配置。")
        return RedisGraphCache(str(url))

    raise ConfigError(
        f"未知的 graph_cache.provider：'{provider}'。"
        f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['graph_cache'])}。"
    )


__all__ = [
    "ALLOW_DEGRADE",
    "DEFAULT_PROVIDER",
    "IMPLEMENTED_PROVIDERS",
    "AssemblyResult",
    "ProviderDispatcher",
    "ProviderResolution",
    "build_audit_store",
    "build_embedder",
    "build_graph_cache_backend",
    "build_keyword_store",
    "build_llm",
    "build_meta_store",
    "build_rate_limit_backend",
    "build_reranker",
    "build_vector_store",
    "resolve_model_name",
    "resolve_pricing_table",
]
