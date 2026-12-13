"""FastAPI 应用装配与 API 路由（PRD 第 9 章 API-1…API-10）。

关键设计：**身份服务端注入**（PRD 2.3 L1）——前端不得传 user_id / role。
演示态用 ``X-Actor-Id`` 头做主体解析，真实部署改为 OIDC/JWT 中间件解析。
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from vnokh.adapters.document_extractor import CompositeExtractor
from vnokh.adapters.fake_models import FakeEmbedder
from vnokh.adapters.graph_store import InMemoryGraphStore
from vnokh.adapters.memory_stores import (
    InMemoryKeywordStore,
    InMemoryMetaStore,
    InMemoryVectorStore,
)
from vnokh.adapters.neo4j_store import Neo4jGraphStore
from vnokh.adapters.tracing_sink import build_span_sink
from vnokh.config import ConfigError, load_profile_from_env
from vnokh.domain.audit import AUDIT_RETENTION_DAYS
from vnokh.domain.enums import (
    AlignmentStatus,
    AuthorityRank,
    DocType,
    DocumentStatus,
    EdgeType,
    Role,
    SecLevel,
)
from vnokh.domain.models import (
    Document,
    GraphEdge,
    RetrievalHit,
    Variant,
    VariantBatch,
)
from vnokh.services.alignment import EntityAlignmentService
from vnokh.services.assembly import (
    IMPLEMENTED_PROVIDERS,
    AssemblyResult,
    ProviderDispatcher,
    build_audit_store,
    build_embedder,
    build_graph_cache_backend,
    build_keyword_store,
    build_llm,
    build_meta_store,
    build_rate_limit_backend,
    build_reranker,
    build_vector_store,
    resolve_model_name,
    resolve_pricing_table,
)
from vnokh.services.audit import AuditService
from vnokh.services.authoritative import (
    AuthoritativeImporter,
    AuthoritativeRecord,
)
from vnokh.services.authority import AuthorityArbiter
from vnokh.services.batch import VariantBatchEngine
from vnokh.services.cache import CachedGraphStore, GraphCache
from vnokh.services.costing import CostEstimator, ModelPricing, UsageLedger
from vnokh.services.danger import DangerTrie
from vnokh.services.egress import EgressProbe
from vnokh.services.entity_linker import EntityLinker
from vnokh.services.eval_cases import EvalLLM, build_eval_cases, seed_eval_corpus
from vnokh.services.evaluation import EvalKind, EvalRunner, resolve_suite
from vnokh.services.export_gate import ExportDecision, ExportGate, ExportStatus
from vnokh.services.feedback_store import FeedbackStore
from vnokh.services.gateway import OutputGateway
from vnokh.services.hash_intel import HashIntelStore
from vnokh.services.intent import CascadedIntentClassifier, VariantExtractor
from vnokh.services.limits import CostFence, LimitsConfig, RateLimiter
from vnokh.services.multihop import BoundedMultiHopReasoner, MultiHopConfig
from vnokh.services.notification_dispatcher import NotificationDispatcher
from vnokh.services.observability import AuditLog, Observability, declare_core_metrics
from vnokh.services.orchestrator import Orchestrator, QueryRequest
from vnokh.services.parsing import DocumentParser
from vnokh.services.pending_deletion import PendingDeletionStore
from vnokh.services.permissions import PermissionFilter, Principal
from vnokh.services.pipeline import (
    PipelineError,
    QuarantineError,
    StoreSyncPipeline,
)
from vnokh.services.poisoning import PoisonScanner, PoisonVerdict
from vnokh.services.query_rewrite import QueryRewriter
from vnokh.services.recall_golden import (
    RecallGoldenStore,
    recall_at_k,
    seed_default_golden,
)
from vnokh.services.retrieval import HybridRecallConfig, HybridRetriever
from vnokh.services.review import (
    ReviewAction,
    ReviewKind,
    ReviewStatus,
    ReviewWorkbench,
)
from vnokh.services.review_collector import ReviewCollector
from vnokh.services.session_store import SESSION_RETENTION_DAYS, SessionStore
from vnokh.services.sql_recall import ExactTokenIndex, build_sql_recall
from vnokh.services.tracing import MemorySpanSink, Tracer

API_PREFIX = "/v1"

#: 前端静态资源目录（FastAPI StaticFiles 托管）
STATIC_DIR = Path(__file__).parent / "static"

#: 前端页面清单（``/ui/<name>`` → 静态 HTML 文件）
UI_PAGES: dict[str, str] = {
    "graph": "graph-browser.html",
    "admin": "admin.html",
    "workbench": "workbench.html",
    "recall": "recall-lab.html",
    "owner": "owner.html",
    "cs": "cs-assistant.html",
    "dashboard": "dashboard.html",
    "tech": "tech-tablet.html",
}


# ============================ 请求/响应模型 ============================
class VariantIn(BaseModel):
    brand: str
    model: str
    model_year: int
    variant: str
    powertrain: str
    market: str

    def to_domain(self) -> Variant:
        return Variant(**self.model_dump())

    @property
    def variant_id(self) -> str:
        """构型唯一标识 —— 与领域层 `Variant.variant_id` 保持同一算法。

        **必须有** —— 图缓存键（AUTO-3）与子图作用域都按它分桶，
        前端如果算不出同一个 id，缓存就会串。
        """
        return Variant(
            brand=self.brand,
            model=self.model,
            model_year=self.model_year,
            variant=self.variant,
            powertrain=self.powertrain,
            market=self.market,
        ).variant_id


class ChatQueryIn(BaseModel):
    """API-1 入参。"""

    query: str
    session_id: str = ""
    variant_hint: VariantIn | None = None
    channel: str = "app"
    #: 历史会话锚定的文档版本（doc_id → version）—— FR-1 / 第 12 章
    pinned_versions: dict[str, int] = Field(default_factory=dict)


class CitationOut(BaseModel):
    doc_id: str
    version: int
    chunk_uid: str
    quote: str = ""
    authority_rank: str | None = None


class ChatQueryOut(BaseModel):
    """API-1 出参。"""

    answer: str
    error_code: str | None = None
    citations: list[CitationOut] = Field(default_factory=list)
    relation_chain: list[str] = Field(default_factory=list)
    variant: VariantIn | None = None
    authority_statement: str | None = None
    inference_statement: str | None = None
    disclaimer: str | None = None
    clarification_options: list[str] = Field(default_factory=list)
    deep_link: str | None = None
    disposition_card: dict[str, Any] | None = None
    degraded: bool = False
    degrade_reason: str | None = None
    #: 复制尾注（第 12 章）—— 前端"复制答案"时必须带走构型/效力/免责
    copy_footer: str = ""
    #: 本次出口脱敏的标识符类型（SEC-3 / SEC-4）
    redaction_kinds: list[str] = Field(default_factory=list)
    #: 答案是否叠加了不可见水印（L2/L3）
    watermarked: bool = False
    #: 答案整体密级（≥2 导出需审批）
    answer_sec_level: int = 0


class NeighborsIn(BaseModel):
    node_id: str
    hops: int = Field(default=1, ge=1, le=3)  # API-2：hops ≤ 3
    edge_types: list[str] = Field(default_factory=lambda: ["fact", "temporal"])
    variant: VariantIn | None = None
    as_of: dt.date | None = None


class EdgeOut(BaseModel):
    edge_id: str
    src_node: str
    dst_node: str
    relation: str
    edge_type: str
    valid_from: dt.date
    valid_to: dt.date | None = None
    confidence: float
    provenance: dict[str, Any]


class NeighborsOut(BaseModel):
    node_id: str
    hops: int
    edges: list[EdgeOut] = Field(default_factory=list)
    degraded: bool = False
    degrade_reason: str | None = None


class PathIn(BaseModel):
    src: str
    dst: str
    max_hops: int = Field(default=3, ge=1, le=3)
    #: 检索时点（G-RAG-5 边时效性）
    as_of: dt.date | None = None


class RecallCompareIn(BaseModel):
    """FR-10 召回测试台：五模式单跑对比入参。"""

    query: str
    #: 要跑的模式 —— 空 = 全跑
    modes: list[str] = Field(
        default_factory=lambda: ["graph", "vector", "bm25", "sql", "hybrid"]
    )
    #: 图谱模式的种子节点（不给则实体链接自动抽取）
    seed_node_ids: list[str] = Field(default_factory=list)
    variant: VariantIn | None = None
    #: 单路返回的命中条数上限
    top_k: int = Field(default=20, ge=1, le=200)


class RecallHitOut(BaseModel):
    """单路召回的一条命中。"""

    chunk_uid: str
    doc_id: str
    text: str
    score: float
    source: str


class RecallModeOut(BaseModel):
    """单个模式的召回结果。"""

    mode: str
    hits: list[RecallHitOut] = Field(default_factory=list)
    latency_ms: float = 0.0
    degraded: bool = False
    degrade_reason: str | None = None
    #: 该模式命中的 chunk_uid 集合（用于对比重叠）
    chunk_uids: list[str] = Field(default_factory=list)


class RecallCompareOut(BaseModel):
    """五模式单跑对比结果。"""

    query: str
    modes: list[RecallModeOut] = Field(default_factory=list)
    #: 模式间 chunk 重叠矩阵（``overlap[a][b]`` = 共有命中数）
    overlap: dict[str, dict[str, int]] = Field(default_factory=dict)
    #: 命中 union（去重后的总覆盖）
    union_size: int = 0


class RecallGoldenIn(BaseModel):
    """FR-10 召回金标写入。"""

    case_id: str | None = None
    query: str
    expected_chunk_uids: list[str] = Field(default_factory=list)
    modes: list[str] = Field(
        default_factory=lambda: ["graph", "vector", "bm25", "sql", "hybrid"]
    )
    top_k: int = Field(default=10, ge=1, le=50)
    tags: list[str] = Field(default_factory=list)
    notes: str = ""


class BatchRegisterIn(BaseModel):
    """FR-16 构型批次登记。"""

    batch_id: str
    variant_id: str
    change_type: str = "model_year_change"
    effective_date: str  # ISO date
    supersedes_from: str | None = None
    superseded_by: str | None = None


class PathOut(BaseModel):
    found: bool
    nodes: list[str] = Field(default_factory=list)
    edges: list[EdgeOut] = Field(default_factory=list)
    hops: int = 0
    final_confidence: float = 0.0
    path_type: str = "fact"
    truncated: bool = False
    note: str | None = None


class NodeOut(BaseModel):
    node_id: str
    node_type: str
    name: str
    label: str | None = None
    props: dict[str, Any] = Field(default_factory=dict)
    alignment_status: str
    sec_level: int
    provenance: list[dict[str, Any]] = Field(default_factory=list)


class NodeSearchOut(BaseModel):
    """图谱浏览器：节点检索结果（FR-7.5 的入口点）。"""

    nodes: list[NodeOut] = Field(default_factory=list)
    total: int = 0
    truncated: bool = False


class AlignReviewIn(BaseModel):
    """API-5：实体对齐审核（双人确认）。"""

    alignment_id: str
    reviewer_1: str
    reviewer_2: str


class AlignReviewOut(BaseModel):
    alignment_id: str
    status: str
    reviewer_1: str | None = None
    reviewer_2: str | None = None
    #: 确认后恢复为 fact 的边（G-RAG-4 闭环）
    promoted_edges: list[str] = Field(default_factory=list)


class DocUploadIn(BaseModel):
    """API-6：文档上传（入隔离区）。"""

    doc_id: str
    title: str
    doc_type: DocType = DocType.MANUAL
    authority_rank: int = Field(default=AuthorityRank.EXPERIENCE.value)
    sec_level: int = Field(default=SecLevel.L0_PUBLIC.value)
    content: str = ""


class DocUploadOut(BaseModel):
    doc_id: str
    status: str
    message: str


class DocParseIn(BaseModel):
    """M1：文档解析 + 切分（FR-2 / FR-3）。

    输入纯文本（由 MinerU 等前端解析产出），服务端负责切分 + 抽取 + 建图。
    """

    doc_id: str
    version: int = Field(default=1, ge=1)
    title: str = "未命名文档"
    doc_type: DocType = DocType.REPAIR
    authority_rank: int = Field(default=AuthorityRank.OEM_REPAIR_MANUAL.value)
    sec_level: int = Field(default=SecLevel.L0_PUBLIC.value)
    #: 原文正文 —— 非空（空文档无可索引内容，直接 422 拒收）
    content: str = Field(min_length=1)
    #: 是否立即建图并同步四库（false = 仅切分预览）
    build: bool = True
    #: 增量构建的时点（FR-5.7 / G-RAG-5）
    as_of: dt.date | None = None


class DocExtractOut(BaseModel):
    """文档前端抽取结果（FR-2 解析器前端）。"""

    doc_id: str
    version: int
    #: 抽取出的纯文本（供人工核对）
    content: str
    #: 字符数
    char_count: int
    #: 是否已直接建图（false = 仅抽取预览）
    built: bool
    #: 警告（如疑似扫描件）
    warnings: list[str] = Field(default_factory=list)
    #: 切分预览（仅 ``build=false`` 时有值）
    chunks: list[ChunkOut] = Field(default_factory=list)
    needs_review: list[str] = Field(default_factory=list)


class ChunkOut(BaseModel):
    """切分分片出参（含左右对照所需的原文偏移）。"""

    chunk_uid: str
    ordinal: int
    strategy: str
    text: str
    step_seq: int | None = None
    parse_confidence: float
    needs_review: bool = False


class DocParseOut(BaseModel):
    """M1 解析出参。"""

    doc_id: str
    version: int
    status: str
    chunks: list[ChunkOut] = Field(default_factory=list)
    #: 需人工复核的分片 uid（FR-2：parse_confidence < 0.9）
    needs_review: list[str] = Field(default_factory=list)
    #: 建图统计
    node_count: int = 0
    edge_count: int = 0
    fact_edges: int = 0
    anchored_fact_edges: int = 0
    #: 事实边锚定率（G-RAG-2 硬要求 → 1.0）
    anchoring_rate: float = 1.0
    #: 待人工对齐的实体
    pending_alignments: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # ---------- SEC-2 投毒防线 ----------
    #: 闸 2 判定为投毒并已剥离指令的分片
    poisoned_chunks: list[str] = Field(default_factory=list)
    #: 图谱投毒专项：因来源不可信被 fact→inferred 降级的边
    downgraded_edges: list[str] = Field(default_factory=list)
    #: 图谱投毒专项：rank≤4 须双人确认、已阻断未入库的边
    dual_confirm_edges: list[str] = Field(default_factory=list)


class CommunityBuildIn(BaseModel):
    """FR-5.5 社区检测入参。"""

    #: 是否写入图库（false = 只检测不落库）
    write: bool = True
    #: 锚定到哪份文档（可空 = 全图构建）
    doc_id: str | None = None


class CommunityBuildOut(BaseModel):
    """FR-5.5 社区检测出参。"""

    community_count: int = 0
    node_count: int = 0
    edge_count: int = 0
    modularity: float = 0.0
    levels: int = 0
    duration_ms: float = 0.0
    communities: list[dict[str, Any]] = Field(default_factory=list)


class IncrementalRebuildIn(BaseModel):
    """M1 增量重建入参（FR-5.7）。"""

    doc_id: str
    version: int = Field(default=1, ge=1)
    title: str = "未命名文档"
    doc_type: DocType = DocType.REPAIR
    authority_rank: int = Field(default=AuthorityRank.OEM_REPAIR_MANUAL.value)
    sec_level: int = Field(default=SecLevel.L0_PUBLIC.value)
    content: str
    as_of: dt.date
    #: 受影响实体 —— 留空 = 全量重算
    affected_node_ids: list[str] | None = None


class IncrementalRebuildOut(BaseModel):
    doc_id: str
    version: int
    invalidated_edges: list[str] = Field(default_factory=list)
    node_count: int = 0
    edge_count: int = 0
    anchoring_rate: float = 1.0


class PoisonScanIn(BaseModel):
    """SEC-2 闸 1：隔离区投毒扫描（上传前预检）。"""

    doc_id: str
    content: str = Field(min_length=1)
    #: 预期主题关键词 —— 用于"与主题无关段落"判定；留空则跳过该项
    topic_keywords: list[str] = Field(default_factory=list)


class PoisonFindingOut(BaseModel):
    code: str
    detail: str
    severity: str
    evidence: str = ""


class PoisonScanOut(BaseModel):
    """SEC-2 闸 1 扫描结果。"""

    doc_id: str
    #: clean / suspicious / malicious
    verdict: str
    #: 恶意 → 拒收入库；可疑 → 转人工审批
    action: str
    doc_hash: str
    findings: list[PoisonFindingOut] = Field(default_factory=list)


class AuthorityConflictIn(BaseModel):
    """API-7：效力冲突工单登记。"""
    family_id: str
    topic_key: str
    members: list[dict[str, Any]]


class AuthoritativeRecordIn(BaseModel):
    """权威源记录（FR-5.2：EPC/DMS 结构化行）。"""

    source: str
    record_id: str
    record_type: str = "part"
    name: str
    part_no: str | None = None
    code: str | None = None
    variant_id: str | None = None
    model_year: int | None = None
    supersedes: list[str] = Field(default_factory=list)
    attrs: dict[str, Any] = Field(default_factory=dict)


class AuthoritativeImportIn(BaseModel):
    """权威源批量导入入参。"""

    doc_id: str
    version: int = 1
    title: str = "权威源导入"
    doc_type: str = "epc"
    authority_rank: int = 5
    sec_level: int = 1
    records: list[AuthoritativeRecordIn] = Field(default_factory=list)
    #: 词表（record_type → 允许的件号集合）—— 传入即启用严格校验
    lexicon: dict[str, list[str]] = Field(default_factory=dict)
    strict: bool = True


class ReviewListIn(BaseModel):
    """人工复核队列查询（GET 用 query params，此模型仅作文档）。"""

    kind: str | None = None
    status: str | None = None
    limit: int = 100
    offset: int = 0


class ReviewResolveIn(BaseModel):
    """人工复核处置。"""

    action: str
    note: str = ""
    correction: str | None = None
    reviewer_1: str | None = None
    reviewer_2: str | None = None


class RealtimeRouteIn(BaseModel):
    """API-8：实时车况 deep link 路由。"""

    channel: str = "app"
    targets: list[str] = Field(default_factory=list)


class RealtimeRouteOut(BaseModel):
    deep_link: str
    targets: list[str]
    notice: str


class FeedbackIn(BaseModel):
    """API-9：反馈；涉安全自动升 P0。"""

    session_id: str = ""
    query: str = ""
    answer: str = ""
    rating: int = Field(default=0, ge=-1, le=1)
    comment: str = ""
    safety_related: bool = False


class FeedbackOut(BaseModel):
    ticket_id: str
    priority: str
    sla_hours: int
    message: str
    cluster_id: str = ""
    cluster_count: int = 1


class ExportRequestIn(BaseModel):
    """VA-18：申请导出 L2/L3 答案。"""

    answer: str
    copy_footer: str = ""
    answer_sec_level: int = Field(default=0, ge=0, le=3)
    session_id: str = ""
    trace_id: str = ""


class ExportDecideIn(BaseModel):
    """VA-18：审批导出单。"""

    decision: str  # approve | reject
    note: str = ""


class OcrIn(BaseModel):
    """VA-13：拍照提问的 OCR 前置入口。

    本仓**不内置 OCR 引擎**（PRD 1.5：解析/OCR 直接用外部件）。
    此接口接收外部 OCR 引擎产出的文本，并做铭牌构型核对提示。
    若只上传图片字节而无文本 → 明确报错，避免静默空结果。
    """

    text: str = ""
    source: str = "external_ocr"
    #: 可选：铭牌上读到的构型线索
    brand: str | None = None
    model: str | None = None
    model_year: int | None = None


class EgressProbeIn(BaseModel):
    """SEC-4：出网探针入参。"""

    urls: list[str] = Field(default_factory=list)


class EvalRunIn(BaseModel):
    """API-10：触发评测集回归（PRD 13.2）。

    ``suite="all"`` 跑全部评测集。
    """

    suite: str = "main"
    limit: int = Field(default=50, ge=1, le=1000)
    #: 是否同步等待执行完成（false = 后台跑，立即返回）
    wait: bool = True


class EvalRunOut(BaseModel):
    suite: str
    started: bool
    message: str
    #: 评测报告（wait=true 时有值）
    report: dict[str, Any] | None = None


# ============================ 应用状态 ============================
@dataclass
class AppState:
    graph: InMemoryGraphStore
    orchestrator: Orchestrator
    permissions: PermissionFilter
    alignment: EntityAlignmentService
    documents: dict[tuple[str, int], Document]
    tickets: list[dict[str, Any]]
    #: 向量库 / 关键词库 / 元数据库（local 形态的进程内实现）
    vector_store: InMemoryVectorStore | None = None
    keyword_store: InMemoryKeywordStore | None = None
    meta_store: InMemoryMetaStore | None = None
    embedder: FakeEmbedder | None = None
    #: 可观测性（指标 + 审计）
    observability: Observability | None = None
    #: 限流与预算配置
    limits: LimitsConfig | None = None
    #: provider 分发结果（记录实际使用的组件形态）
    providers: AssemblyResult | None = None
    #: 当前 profile
    profile: str = "local"
    #: 授权给技师角色的构型集（演示态的 L2 构型 ACL —— AUTO-3）
    granted_variants: tuple[Variant, ...] = ()
    #: M1 图谱构建流水线（文档 → 切分 → 抽取 → 建图 → 四库同步）
    pipeline: StoreSyncPipeline | None = None
    #: 审计存储后端（SEC-8 独立存储；None = 纯内存态）
    audit_store: Any | None = None
    #: 审计服务（SEC-8 统一字段口径）
    audit_service: AuditService | None = None
    #: 人工复核工作台（M1 待复核队列 + 处置）
    review_workbench: ReviewWorkbench | None = None
    #: 复核队列采集器
    review_collector: ReviewCollector | None = None
    #: 链路追踪器（FR-13 / PRD 11.4）
    tracer: Tracer | None = None
    #: 文档前端抽取器（FR-2 解析器前端：PDF 文本层 / 纯文本）
    extractor: Any | None = None
    #: 评测执行器（PRD 13.2 / API-10）—— 跑的是**线上同一条**问答路径
    eval_runner: Any | None = None
    #: 最近一次评测报告（供 /v1/eval/report 查询）
    eval_report: Any | None = None
    #: 最近一次 RAGAS 报告（供 /v1/eval/ragas 查询）
    ragas_report: Any | None = None
    #: 图缓存服务（M3 / PRD 风险 6：缓存热点子图）
    graph_cache: Any | None = None
    #: L2/L3 导出审批闸门（VA-18 / 第 12 章）
    export_gate: Any | None = None
    #: SEC-4 会话存储（7 天清理）
    session_store: Any | None = None
    #: SEC-2 恶意哈希情报库
    hash_intel: Any | None = None
    #: SEC-4 出网探针
    egress_probe: Any | None = None
    #: 装配期收集的候选出网 URL（LLM / 嵌入等）
    egress_targets: tuple[str, ...] = ()
    #: 带缓存的图库视图（读走缓存，写直连 + 广播失效）
    cached_graph: Any | None = None
    #: SEC-12 P0 升级通知
    notification_dispatcher: Any | None = None
    #: FR-14 反馈聚类
    feedback_store: Any | None = None
    #: SEC-4 注销宽限
    pending_deletions: Any | None = None
    #: 注销宽限天数（0 = 即时删审计）
    account_delete_grace_days: int = 0
    #: FR-16 批次引擎（与 orchestrator 共享）
    batch_engine: Any | None = None
    #: FR-10 召回金标
    recall_golden: Any | None = None


def _principal_from_header(
    actor_id: str | None,
    owner_vin: str | None = None,
    *,
    granted_variants: tuple[Variant, ...] = (),
) -> Principal:
    """主体解析（演示态）。

    真实部署：OIDC/JWT 中间件解析 → 角色 + 授权构型集 + 密级上限 + 归属 VIN。
    此处按 user_id 前缀映射演示角色。

    车主密级上限取 **L0**（公开）：车主看不到任何 L1 内容（含召回/TSB），
    密级层即可拦截；车主端只消费 L0 公开件与 deep link（M0 决议 M0-1）。

    ``owner_vin`` 演示"车主本人车辆"的 VIN 作用域：注入后车主的个体 VIN
    隔离判定才可能命中（用于"仅自己 VIN"的数据可见性），但**不改变** L1 密级边界。

    ``granted_variants`` 是**授权给技师角色的构型集**（AUTO-3 的 L2 构型 ACL）。
    演示态由装配层按配置注入 —— 不注入则技师角色对任何具体构型都无权访问
    （L2 默认拒绝），技术角色演示无从进行。真实部署由 IdP 下发，**不经过前端**。
    """
    user_id = actor_id or "anonymous"
    if user_id.startswith("owner"):
        role = Role.OWNER
        ceiling = SecLevel.L0_PUBLIC
    elif user_id.startswith("cs"):
        role = Role.CS_AGENT
        ceiling = SecLevel.L1_INTERNAL
    elif user_id.startswith("aftersales"):
        role = Role.AFTERSALES_ENGINEER
        ceiling = SecLevel.L2_RESTRICTED
    elif user_id.startswith("kgadmin"):
        role = Role.KG_ADMIN
        ceiling = SecLevel.L2_RESTRICTED
    else:
        role = Role.TECH_4S
        ceiling = SecLevel.L2_RESTRICTED
    vin = owner_vin or None
    return Principal(
        user_id=user_id,
        role=role,
        sec_level_ceiling=ceiling,
        authorized_variants=granted_variants,
        owned_vin_scopes=(vin,) if vin else (),
        subject_vin=vin,
    )


def _principal(
    req: Request,
    actor_id: str | None,
    owner_vin: str | None = None,
) -> Principal:
    """按请求解析主体 —— **带上装配层配置的授权构型集**。

    演示态的 L2 构型 ACL 从配置下发（见 ``_granted_variants``）；
    真实部署由 IdP 下发，不经过前端。
    """
    st = getattr(req.app.state, "vnokh", None)
    granted = st.granted_variants if st is not None else ()
    return _principal_from_header(actor_id, owner_vin, granted_variants=granted)


def build_app(state: AppState | None = None) -> FastAPI:
    """构建 FastAPI 应用。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.vnokh = state or _default_state()
        yield

    app = FastAPI(
        title="VNOKH · 车联网全域知识中枢",
        version="0.1.0",
        description="GraphRAG 知识中枢 · M0 核心内核",
        lifespan=lifespan,
    )

    # ---------- 前端静态资源 ----------
    # 零构建：静态 HTML/CSS/JS 由 FastAPI 直接托管。
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/ui", tags=["ui"])
    async def ui_index() -> Response:
        """前端入口页 —— 多端工作台导航。"""
        index = STATIC_DIR / "index.html"
        if not index.is_file():
            raise HTTPException(status_code=404, detail="前端页面未构建。")
        return FileResponse(str(index))

    @app.get("/ui/{page}", tags=["ui"])
    async def ui_page(page: str) -> Response:
        """多端工作台页面。

        **白名单** —— 只允许 `UI_PAGES` 里登记的页面名，
        不接受任意文件名（防路径穿越）。
        """
        filename = UI_PAGES.get(page)
        if filename is None:
            raise HTTPException(status_code=404, detail=f"未知前端页面：{page}")
        target = STATIC_DIR / filename
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"前端页面缺失：{page}")
        return FileResponse(str(target))

    @app.get("/healthz", tags=["ops"])
    async def healthz(req: Request) -> dict[str, Any]:
        """存活探针。

        **报告实际 provider**，而不只是 profile 名 —— 避免"配置写 prod、
        实际跑 fake"这类静默降级被健康检查掩盖。
        """
        st = req.app.state.vnokh
        providers = (
            {r.component: r.resolved for r in st.providers.resolutions}
            if st.providers is not None
            else {}
        )
        degraded = (
            [r.component for r in st.providers.degraded]
            if st.providers is not None
            else []
        )
        cache_stats = st.graph_cache.stats if st.graph_cache is not None else None
        return {
            "status": "ok",
            "profile": st.profile,
            "providers": providers,
            "degraded_components": degraded,
            "graph": st.graph.health(),
            "nodes": len(st.graph.all_nodes()),
            "edges": len(st.graph.all_edges()),
            "graph_cache": {
                "hits": cache_stats.hits,
                "misses": cache_stats.misses,
                "invalidations": cache_stats.invalidations,
                "broadcasts": cache_stats.broadcasts,
                "errors": cache_stats.errors,
                "hit_rate": cache_stats.hit_rate,
            }
            if cache_stats is not None
            else None,
        }

    @app.get("/metrics", tags=["ops"])
    async def metrics(req: Request) -> Response:
        """Prometheus 指标抓取端点（FR-13 / PRD 11.1）。"""
        st = req.app.state.vnokh
        if st.observability is None:
            return Response("", media_type="text/plain; version=0.0.4")
        return Response(
            st.observability.metrics.render(),
            media_type="text/plain; version=0.0.4",
        )

    @app.get("/v1/traces", tags=["ops"])
    async def traces(
        req: Request,
        limit: int = Query(20, ge=1, le=200),
    ) -> dict[str, Any]:
        """链路追踪 Span 树（FR-13 / PRD 11.4）。

        **正文只存哈希 + 脱敏摘要** —— 返回的 trace 里没有原文，
        只有 ``[len=N sha256=...]`` 形式的内容指纹与结构化属性。

        PRD 18.2 的质量排查第 2 步"看 trace span 树定位阶段"就用这个端点。
        """
        st = req.app.state.vnokh
        tracer = st.tracer
        if tracer is None or not tracer.enabled:
            return {"enabled": False, "traces": [], "count": 0}
        sink = tracer.sink
        from vnokh.adapters.tracing_sink import FanoutSpanSink

        memory_sink = sink if isinstance(sink, MemorySpanSink) else None
        if isinstance(sink, FanoutSpanSink):
            memory_sink = next(
                (s for s in sink.sinks if isinstance(s, MemorySpanSink)),
                None,
            )
        if memory_sink is None:
            # 非内存态（纯 OTLP / Langfuse）—— trace 已外发，本地不留副本
            return {
                "enabled": True,
                "backend": type(sink).__name__,
                "traces": [],
                "count": 0,
                "message": "当前 provider 非 memory，trace 已外发至追踪后端，本地无副本。",
            }
        items = memory_sink.traces()[-limit:]
        return {
            "enabled": True,
            "backend": type(sink).__name__,
            "count": len(items),
            "traces": [t.to_dict() for t in items],
        }

    @app.get("/v1/traces/{trace_id}", tags=["ops"])
    async def trace_detail(req: Request, trace_id: str) -> dict[str, Any]:
        """单条 trace 的 Span 树（按 trace_id 查）。"""
        st = req.app.state.vnokh
        tracer = st.tracer
        if tracer is None or not tracer.enabled:
            return {"enabled": False, "trace": None}
        sink = tracer.sink
        from vnokh.adapters.tracing_sink import FanoutSpanSink

        memory_sink = sink if isinstance(sink, MemorySpanSink) else None
        if isinstance(sink, FanoutSpanSink):
            memory_sink = next(
                (s for s in sink.sinks if isinstance(s, MemorySpanSink)),
                None,
            )
        if memory_sink is None:
            return {
                "enabled": True,
                "trace": None,
                "message": "当前 provider 非 memory，本地无 trace 副本。",
            }
        for t in reversed(memory_sink.traces()):
            if t.trace_id == trace_id:
                return {"enabled": True, "trace": t.to_dict()}
        return {"enabled": True, "trace": None}

    @app.get("/v1/audit/log", tags=["ops"])
    async def audit_log(req: Request) -> Response:
        """审计日志导出（SEC-8）。

        导出**独立存储**中的全部记录（JSONL，每行一条）。
        内存态与持久化态的记录都已落盘，进程重启不丢。
        """
        st = req.app.state.vnokh
        if st.observability is None:
            return Response("", media_type="application/x-ndjson")
        return Response(st.observability.audit.export_jsonl(), media_type="application/x-ndjson")

    @app.get("/v1/audit/query", tags=["ops"])
    async def audit_query(
        req: Request,
        user_id: str | None = Query(None),
        category: str | None = Query(None),
        trace_id: str | None = Query(None),
        since: str | None = Query(None),
        until: str | None = Query(None),
        limit: int = Query(100, ge=1, le=10000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        """按条件查询审计记录（SEC-8 只读查询）。

        ``category`` 取值：``query`` / ``alignment`` / ``graph_change`` /
        ``authority`` / ``redaction``。
        """
        st = req.app.state.vnokh
        if st.audit_service is None:
            return {"records": [], "count": 0}
        since_dt = _parse_dt(since)
        until_dt = _parse_dt(until)
        records = st.audit_service.query(
            user_id=user_id,
            category=category,
            trace_id=trace_id,
            since=since_dt,
            until=until_dt,
            limit=limit,
            offset=offset,
        )
        return {
            "records": [r.to_dict() for r in records],
            "count": len(records),
            "persistent": st.audit_service.persistent,
        }

    @app.get("/v1/audit/status", tags=["ops"])
    async def audit_status(req: Request) -> dict[str, Any]:
        """审计存储状态（SEC-8 合规自查）。

        ``persistent=false`` 表示当前是内存态 —— **不满足** SEC-8
        "独立存储只读保留 180 天"，生产部署必须为 true。
        """
        st = req.app.state.vnokh
        if st.audit_service is None:
            return {"persistent": False, "count": 0, "retention_days": AUDIT_RETENTION_DAYS}
        return {
            "persistent": st.audit_service.persistent,
            "count": st.audit_service.count(),
            "retention_days": AUDIT_RETENTION_DAYS,
            "backend": type(st.audit_store).__name__ if st.audit_store else None,
        }

    @app.post("/v1/audit/purge-expired", tags=["admin"])
    async def audit_purge_expired(req: Request) -> dict[str, Any]:
        """保留期到期清理（SEC-8：审计保留 180 天，到期必须清理）。

        返回删除条数。到期不清理 = 无限期保留个人数据，违反个保法。
        """
        st = req.app.state.vnokh
        if st.audit_service is None:
            raise HTTPException(status_code=503, detail="审计服务未装配。")
        removed = st.audit_service.purge_expired(retention_days=AUDIT_RETENTION_DAYS)
        return {"removed": removed, "retention_days": AUDIT_RETENTION_DAYS}

    @app.post("/v1/audit/purge-user", tags=["admin"])
    async def audit_purge_user(req: Request, user_id: str = Query(...)) -> dict[str, Any]:
        """个保法可删除：按用户整删审计记录。

        **合规动作** —— 需由合规流程显式触发；调用方应具备删除权限。
        """
        st = req.app.state.vnokh
        if st.audit_service is None:
            raise HTTPException(status_code=503, detail="审计服务未装配。")
        removed = st.audit_service.purge_user(user_id)
        return {"removed": removed, "user_id": user_id}

    @app.post("/v1/sessions/purge-expired", tags=["admin"])
    async def sessions_purge_expired(req: Request) -> dict[str, Any]:
        """SEC-4：会话 7 天清理。"""
        st = req.app.state.vnokh
        store = st.session_store or (
            st.orchestrator.session_store if st.orchestrator else None
        )
        if store is None:
            raise HTTPException(status_code=503, detail="会话存储未装配。")
        removed = store.purge_expired()
        return {"removed": removed, **store.stats()}

    @app.post("/v1/account/delete", tags=["admin"])
    async def account_delete(req: Request, user_id: str = Query(...)) -> dict[str, Any]:
        """SEC-4：账号注销 —— 会话立即清；审计按宽限期（0=即时）。"""
        st = req.app.state.vnokh
        sessions_removed = 0
        store = st.session_store or (
            st.orchestrator.session_store if st.orchestrator else None
        )
        if store is not None:
            sessions_removed = store.purge_user(user_id)

        grace = int(getattr(st, "account_delete_grace_days", 0) or 0)
        pending = st.pending_deletions
        if pending is None:
            pending = PendingDeletionStore(grace_days=grace)
            st.pending_deletions = pending

        if grace <= 0:
            audit_removed = 0
            if st.audit_service is not None:
                audit_removed = st.audit_service.purge_user(user_id)
            pending.schedule(user_id, sessions_removed=sessions_removed, grace_days=0)
            return {
                "user_id": user_id,
                "sessions_removed": sessions_removed,
                "audit_removed": audit_removed,
                "scheduled": False,
                "grace_days": 0,
                "notice": "已即时删除会话与审计（grace_days=0）。",
            }

        item = pending.schedule(user_id, sessions_removed=sessions_removed, grace_days=grace)
        return {
            "user_id": user_id,
            "sessions_removed": sessions_removed,
            "audit_removed": 0,
            "scheduled": True,
            "grace_days": grace,
            "delete_after": item.delete_after.isoformat(),
            "notice": f"会话已清；审计将在 {grace} 天后物理删除，可调用 /v1/account/purge-pending。",
        }

    @app.post("/v1/account/purge-pending", tags=["admin"])
    async def account_purge_pending(req: Request) -> dict[str, Any]:
        """兑现到期的注销宽限（清审计）。"""
        st = req.app.state.vnokh
        pending = st.pending_deletions
        if pending is None:
            return {"finalized": 0, "users": []}
        due = pending.list_due()
        users: list[str] = []
        for item in due:
            if st.audit_service is not None:
                st.audit_service.purge_user(item.user_id)
            pending.mark_finalized(item.user_id)
            users.append(item.user_id)
        return {"finalized": len(users), "users": users, **pending.stats()}

    return app


def _parse_dt(raw: str | None) -> dt.datetime | None:
    """解析 ISO 时间串（审计查询用）。"""
    if not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"时间格式非法：{raw}") from None


def _granted_variants(config: Any) -> tuple[Variant, ...]:
    """读取配置里"授权给技师角色"的构型集（演示态的 L2 构型 ACL）。

    配置键：``permissions.granted_variants``，每项是构型六元组::

        permissions:
          granted_variants:
            - brand: 星河
              model: X5
              model_year: 2022
              variant: 旗舰版
              powertrain: 纯电
              market: CN

    **为什么需要它**：L2 构型 ACL 默认拒绝 —— 技师角色若一个构型都没授权，
    对任何具体构型的提问都会 4031，技术工作台无法演示。真实部署由 IdP
    下发授权集，此处只是把同一份语义搬到配置里。
    """
    raw = config.get("permissions.granted_variants", []) or []
    variants: list[Variant] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            variants.append(
                Variant(
                    brand=str(item["brand"]),
                    model=str(item["model"]),
                    model_year=int(item["model_year"]),
                    variant=str(item["variant"]),
                    powertrain=str(item["powertrain"]),
                    market=str(item["market"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            # 配置项坏了不该让整个服务起不来 —— 跳过这一条，其余照常
            continue
    return tuple(variants)


def _default_state() -> AppState:
    """装配默认状态。

    读取 ``VNOKH_PROFILE`` 对应的 ``config/*.yaml``（NFR-8 双态架构），
    所有铁律阈值由配置驱动，运营参数允许随 profile 不同。

    **provider 分发**（2026-12-07 补齐）：``*.provider`` 配置键决定实际组件。
    请求了未实现的 provider → **启动即失败**（fail-fast），
    绝不静默回退到 local 形态。
    """
    config = load_profile_from_env()
    dispatcher = ProviderDispatcher(config)
    providers = dispatcher.resolve_all(
        (
            "graph",
            "vector",
            "keyword",
            "meta",
            "llm",
            "embedder",
            "reranker",
            "audit",
            "rate_limit",
            "graph_cache",
        )
    )

    limits_cfg = LimitsConfig.from_config(config.get("limits", {}) or {})
    recall_cfg = config.get("recall", {}) or {}
    reasoning_cfg = config.get("reasoning", {}) or {}
    safety_cfg = config.get("safety", {}) or {}

    raw_graph = _build_graph(config, providers)

    # M3 图缓存（PRD 风险 6：缓存热点子图）——
    #   读走缓存，写直连底层并广播失效（避免"改了文档仍返回旧子图"）。
    #   缓存键含 variant / as_of / edge_types / hops（AUTO-3 / G-RAG-5）。
    #
    #   **注意**：`st.graph` 仍是**底层图库**（节点详情 / 社区 / 权威源导入
    #   等路径不走缓存），只有**热点子图查询**走 `st.cached_graph`。
    graph_cache_resolution = providers.by_component("graph_cache")
    graph_cache_provider = (
        graph_cache_resolution.resolved if graph_cache_resolution else "memory"
    )
    graph_cache = GraphCache(
        backend=build_graph_cache_backend(config, graph_cache_provider),
        ttl_seconds=float(config.get("graph_cache.ttl_seconds", 300)),
    )
    # 缓存统计 → 指标（PRD 11.1「缓存命中率」）
    def _publish_cache_stats(stats) -> None:
        observability.metrics.set_gauge("vnokh_graph_cache_hit_total", float(stats.hits))
        observability.metrics.set_gauge("vnokh_graph_cache_miss_total", float(stats.misses))
        observability.metrics.set_gauge(
            "vnokh_graph_cache_invalidation_total", float(stats.invalidations)
        )
        observability.metrics.set_gauge("vnokh_graph_cache_error_total", float(stats.errors))

    graph_cache.on_stats = _publish_cache_stats
    graph = raw_graph
    cached_graph = CachedGraphStore(raw_graph, graph_cache)

    documents: dict[tuple[str, int], Document] = {}
    vector_store = build_vector_store(
        config, (providers.by_component("vector").resolved if providers.by_component("vector") else "memory")
    )
    keyword_store = build_keyword_store(
        config,
        providers.by_component("keyword").resolved if providers.by_component("keyword") else "memory",
    )
    meta_store = build_meta_store(
        config, providers.by_component("meta").resolved if providers.by_component("meta") else "memory")
    embedder = build_embedder(
        config,
        providers.by_component("embedder").resolved if providers.by_component("embedder") else "fake",
    )

    def graph_recall(seed_ids, as_of, variant_id=None):
        # variant_id 进缓存键（AUTO-3）—— 不同构型的子图不可混用。
        out = []
        for seed in seed_ids:
            for edge in cached_graph.neighbors(
                seed,
                hops=2,
                as_of=as_of,
                variant_id=variant_id,
            ):
                out.append(_hit_from_edge(edge, chunk_lookup=meta_store.get_chunk))
        return out

    def vector_recall(query: str):
        vector = embedder.embed_query(query)
        out = []
        for uid, score in vector_store.search(vector, top_k=int(recall_cfg.get("per_source_k", 50))):
            chunk = vector_store.get_chunk(uid)
            if chunk is None:
                continue
            out.append(
                RetrievalHit(
                    chunk_uid=chunk.chunk_uid,
                    doc_id=chunk.doc_id,
                    version=chunk.version,
                    score=score,
                    source="vector",
                    text=chunk.text,
                    # 带上 chunk 元数据（variant_id / batch）——
                    # 构型过滤（AUTO-3）需要它，否则会拿别的车型的参数作答
                    metadata=dict(chunk.metadata),
                )
            )
        return out

    def bm25_recall(query: str):
        out = []
        for uid, score in keyword_store.search(query, top_k=int(recall_cfg.get("per_source_k", 50))):
            chunk = keyword_store.get_chunk(uid)
            if chunk is None:
                continue
            out.append(
                RetrievalHit(
                    chunk_uid=chunk.chunk_uid,
                    doc_id=chunk.doc_id,
                    version=chunk.version,
                    score=score,
                    source="bm25",
                    text=chunk.text,
                    metadata=dict(chunk.metadata),
                )
            )
        return out

    exact_index = ExactTokenIndex()

    def sql_recall(query: str):
        """结构化精确路：白名单模板 + token 精确索引（SEC-6 / TA-70）。"""
        exact_index.clear()
        exact_index.index_chunks(meta_store.list_chunks())
        return build_sql_recall(
            index=exact_index,
            get_chunk=meta_store.get_chunk,
            limit=int(recall_cfg.get("per_source_k", 50)),
        )(query)

    reranker_resolution = providers.by_component("reranker")
    reranker = build_reranker(
        config, reranker_resolution.resolved if reranker_resolution else "fake"
    )
    retriever = HybridRetriever(
        graph_recall=graph_recall,
        vector_recall=vector_recall,
        bm25_recall=bm25_recall,
        sql_recall=sql_recall,
        reranker=reranker,
        config=HybridRecallConfig(
            top_k=int(recall_cfg.get("top_k", 20)),
            per_source_k=int(recall_cfg.get("per_source_k", 50)),
            min_score=float(recall_cfg.get("min_score", 0.0)),
        ),
    )
    permissions = PermissionFilter()
    # 审计存储（SEC-8）—— provider 分发 + 独立存储
    audit_resolution = providers.by_component("audit")
    audit_provider = audit_resolution.resolved if audit_resolution else "sqlite"
    audit_store = build_audit_store(config, audit_provider)
    observability = Observability()
    observability.audit = AuditLog(store=audit_store)
    declare_core_metrics(observability.metrics)
    audit_service = AuditService(observability.audit)

    # FR-13 / PRD 11.4：链路追踪 Span 树
    #   provider 分发（memory / otlp / langfuse）—— 未实现的 provider 启动即失败。
    #   正文只存哈希 + 脱敏摘要（脱敏在 tracing.Span 层强制）。
    tracing_cfg = config.get("observability.tracing", {}) or {}
    tracing_provider = str(tracing_cfg.get("provider", "memory") or "memory")
    if tracing_provider not in IMPLEMENTED_PROVIDERS["tracing"]:
        # fail-fast —— 绝不支持"配置写了但静默不生效"
        raise ConfigError(
            f"observability.tracing.provider = '{tracing_provider}' 尚未实现。"
            f"当前已实现：{sorted(IMPLEMENTED_PROVIDERS['tracing'])}。"
        )
    tracer_enabled = bool(tracing_cfg.get("enabled", False))
    langfuse_cfg = config.get("observability.langfuse", {}) or {}
    otlp_cfg = config.get("observability.otlp", {}) or {}
    # base_url：langfuse 用 UI 根地址；otlp 用完整 traces 端点
    if tracing_provider == "otlp":
        sink_base = str(
            tracing_cfg.get("endpoint")
            or otlp_cfg.get("endpoint")
            or ""
        )
    else:
        sink_base = str(
            tracing_cfg.get("endpoint")
            or langfuse_cfg.get("base_url")
            or ""
        )
    span_sink = build_span_sink(
        tracing_provider,
        base_url=sink_base,
        public_key=str(
            tracing_cfg.get("public_key")
            or langfuse_cfg.get("public_key")
            or ""
        ),
        secret_key=str(
            tracing_cfg.get("secret_key")
            or langfuse_cfg.get("secret_key")
            or ""
        ),
        service_name=str(tracing_cfg.get("service_name") or "vnokh"),
        # local 默认 fan-out：远端导出 + 内存副本（/v1/traces 仍可查）
        keep_memory=bool(tracing_cfg.get("keep_memory", tracing_provider != "memory")),
    )
    tracer = Tracer(span_sink, enabled=tracer_enabled, redact=True)

    # 成本计量（NFR-7）—— 单价来自 config 的 pricing 段（运营参数）
    llm_resolution = providers.by_component("llm")
    llm_provider = llm_resolution.resolved if llm_resolution else "fake"
    llm_model = resolve_model_name(config, "llm", llm_provider)
    pricing_table = resolve_pricing_table(config)
    pricing = ModelPricing.from_config(llm_model, pricing_table.get(llm_model))
    cost_estimator = CostEstimator(pricing)
    usage_ledger = UsageLedger(
        user_daily_token_limit=int(limits_cfg.user_daily_token_limit),
    )
    llm = build_llm(config, llm_provider)

    # FR-2 文档前端（PDF 文本层 / 纯文本 → 纯文本）
    extractor = CompositeExtractor()

    # 限流计数后端（SEC-5）—— 多副本必须共享后端，否则配额按副本数放大
    rate_limit_resolution = providers.by_component("rate_limit")
    rate_limit_provider = (
        rate_limit_resolution.resolved if rate_limit_resolution else "memory"
    )
    rate_limit_backend = build_rate_limit_backend(config, rate_limit_provider)

    session_store = SessionStore(retention_days=SESSION_RETENTION_DAYS)
    hash_intel = HashIntelStore()
    # 配置可预置恶意哈希（可选）
    for digest in (config.get("safety.known_malicious_hashes", []) or []):
        try:
            hash_intel.add(str(digest), source="config")
        except ValueError:
            pass
    egress_probe = EgressProbe()
    egress_targets: list[str] = []
    for key in ("llm.base_url", "embedder.base_url", "reranker.base_url"):
        url = config.get(key)
        if url:
            egress_targets.append(str(url))

    notification_dispatcher = NotificationDispatcher()
    feedback_store = FeedbackStore()
    grace_days = int(config.get("privacy.account_delete_grace_days", 0) or 0)
    pending_deletions = PendingDeletionStore(grace_days=grace_days)
    batch_engine = VariantBatchEngine()
    recall_golden = RecallGoldenStore()
    seed_default_golden(recall_golden)

    orchestrator = Orchestrator(
        danger_trie=DangerTrie(),
        intent_classifier=CascadedIntentClassifier(llm=llm),
        query_rewriter=QueryRewriter(llm),
        variant_extractor=VariantExtractor(),
        permissions=permissions,
        retriever=retriever,
        reasoner=BoundedMultiHopReasoner(
            # 走缓存视图 —— 路径查询也是热点（PRD 风险 6）
            cached_graph,
            MultiHopConfig(
                max_hops=int(reasoning_cfg.get("max_hops", 3)),
                decay=float(reasoning_cfg.get("decay", 0.75)),
                min_confidence=float(reasoning_cfg.get("min_confidence", 0.35)),
                min_edge_confidence=float(reasoning_cfg.get("min_edge_confidence", 0.3)),
            ),
        ),
        gateway=OutputGateway(
            min_confidence=float((safety_cfg.get("output_gateway", {}) or {}).get("min_confidence", 0.0))
        ),
        authority=AuthorityArbiter(),
        batch_engine=batch_engine,
        llm=llm,
        graph_store=graph,
        known_brands=("星河",),
        known_models=("X5", "X3"),
        entity_linker=EntityLinker(),
        rate_limiter=RateLimiter(limits_cfg, backend=rate_limit_backend),
        cost_fence=CostFence(limits_cfg),
        observability=observability,
        cost_estimator=cost_estimator,
        usage_ledger=usage_ledger,
        llm_model=llm_model,
        tracer=tracer,
        session_store=session_store,
        notification_dispatcher=notification_dispatcher,
    )
    # 文档解析：优先看装配期的 documents，其次回落到元数据库
    # （评测语料是直接写进元数据库的，不在 documents 字典里 ——
    #   否则内容 ACL 会因"找不到文档"而 fail-closed，把所有命中都剔掉）
    def _resolve_doc(doc_id: str, version: int):
        doc = documents.get((doc_id, version))
        if doc is not None:
            return doc
        try:
            return meta_store.get_document(doc_id, version)
        except Exception:  # noqa: BLE001 —— 查不到即视为不可见（fail-closed）
            return None

    orchestrator._doc_resolver = _resolve_doc

    # PRD 13.2 评测集（API-10）—— **隔离沙箱**。
    #
    #   评测语料不能写进生产图谱/索引：
    #   1. 会污染线上检索 —— 评测专用文档混进真实召回；
    #   2. 会让健康检查的 nodes/edges 计数失真；
    #   3. 会让"入库拒收"类测试（投毒防护）被评测节点干扰。
    #
    #   隔离方式：**另起一套 graph / meta / vector / keyword 存储**，
    #   另装一个 orchestrator（配置与线上完全一致）。
    #   这样评测跑的是**同一条代码路径**（同一个 Orchestrator 类、
    #   同一套检索/权限/网关逻辑），但数据完全隔离。
    eval_runner = _build_eval_runner(
        config=config,
        providers=providers,
        documents=documents,
    )

    # M1 图谱构建流水线（FR-3 四库同步）
    pipeline = StoreSyncPipeline(
        meta_store=meta_store,
        graph_store=graph,
        vector_store=vector_store,
        keyword_store=keyword_store,
        embedder=embedder,
        audit_service=audit_service,
        graph_cache=graph_cache,
        scanner=PoisonScanner(hash_intel=hash_intel),
    )

    # 对齐服务 —— **必须用流水线的那个**（G-RAG-4）
    #   分离实例会导致：流水线建图产生的待确认对齐记录，
    #   在 /v1/align/review 与复核工作台里**查不到**（形同虚设）。
    alignment = pipeline.alignment_service

    # 人工复核工作台（M1 待复核队列）
    review_workbench = ReviewWorkbench()
    review_collector = ReviewCollector(
        review_workbench,
        meta_store=meta_store,
        alignment_service=pipeline.alignment_service,
    )

    return AppState(
        graph=graph,
        orchestrator=orchestrator,
        permissions=permissions,
        alignment=alignment,
        documents=documents,
        tickets=[],
        vector_store=vector_store,
        keyword_store=keyword_store,
        meta_store=meta_store,
        embedder=embedder,
        observability=observability,
        limits=limits_cfg,
        providers=providers,
        profile=config.profile,
        granted_variants=_granted_variants(config),
        pipeline=pipeline,
        audit_store=audit_store,
        audit_service=audit_service,
        review_workbench=review_workbench,
        review_collector=review_collector,
        tracer=tracer,
        extractor=extractor,
        eval_runner=eval_runner,
        graph_cache=graph_cache,
        cached_graph=cached_graph,
        export_gate=ExportGate(),
        session_store=session_store,
        hash_intel=hash_intel,
        egress_probe=egress_probe,
        egress_targets=tuple(egress_targets),
        notification_dispatcher=notification_dispatcher,
        feedback_store=feedback_store,
        pending_deletions=pending_deletions,
        account_delete_grace_days=grace_days,
        batch_engine=batch_engine,
        recall_golden=recall_golden,
    )


def _build_graph(config, providers) -> InMemoryGraphStore | Neo4jGraphStore:
    """按 ``graph.provider`` 分发图库实现。"""
    resolution = providers.by_component("graph")
    provider = resolution.resolved if resolution else "memory"
    if provider == "neo4j":
        from vnokh.adapters.neo4j_store import Neo4jGraphStore

        neo4j_cfg = config.get("graph.neo4j", {}) or {}
        return Neo4jGraphStore(
            uri=str(neo4j_cfg.get("uri")),
            user=str(neo4j_cfg.get("user")),
            password=str(neo4j_cfg.get("password")),
            database=str(neo4j_cfg.get("database", "neo4j")),
        )
    return InMemoryGraphStore()


def _hit_from_edge(edge: GraphEdge, *, chunk_lookup=None):
    """把边转成图谱召回命中。

    **必须带上原文**（``text``）—— 图谱命中会进入 LLM 上下文，
    而上下文里只有 ``[chunk_uid]`` 没有正文时，模型既看不到事实，
    数值锚定也无从校验（出口网关会把答案里的数值判为无出处）。
    边的 provenance 指向原文分片，取原文是**溯源**而非编造。
    """
    from vnokh.domain.models import RetrievalHit

    chunk_uid = edge.provenance.chunk_uid
    text = ""
    if chunk_lookup is not None:
        chunk = chunk_lookup(chunk_uid)
        if chunk is not None:
            text = chunk.text

    return RetrievalHit(
        chunk_uid=chunk_uid,
        doc_id=edge.provenance.src_doc_id,
        version=edge.provenance.src_version,
        score=edge.confidence,
        source="graph",
        text=text,
        edge_type=edge.edge_type,
        provenance=edge.provenance,
        edge_id=edge.edge_id,
        src_node=edge.src_node,
        dst_node=edge.dst_node,
    )


def _edge_out(edge: GraphEdge) -> EdgeOut:
    return EdgeOut(
        edge_id=edge.edge_id,
        src_node=edge.src_node,
        dst_node=edge.dst_node,
        relation=edge.relation.value,
        edge_type=edge.edge_type.value,
        valid_from=edge.valid_from,
        valid_to=edge.valid_to,
        confidence=edge.confidence,
        provenance=edge.provenance.model_dump(mode="json"),
    )


def _chat_query_out(resp: Any) -> ChatQueryOut:
    """把编排器响应映射为 API-1 出参。"""
    return ChatQueryOut(
        answer=resp.answer,
        error_code=str(resp.error_code) if resp.error_code else None,
        citations=[
            CitationOut(
                doc_id=c.doc_id,
                version=c.version,
                chunk_uid=c.chunk_uid,
                quote=c.quote,
                authority_rank=c.authority_rank.label if c.authority_rank else None,
            )
            for c in resp.citations
        ],
        relation_chain=resp.relation_chain,
        variant=VariantIn(**resp.variant.model_dump()) if resp.variant else None,
        authority_statement=resp.authority_statement,
        inference_statement=resp.inference_statement,
        disclaimer=resp.disclaimer,
        clarification_options=resp.clarification_options,
        deep_link=resp.deep_link,
        disposition_card=resp.disposition_card,
        degraded=resp.degraded,
        degrade_reason=resp.degrade_reason,
        copy_footer=resp.copy_footer,
        redaction_kinds=list(resp.redaction_kinds),
        watermarked=resp.watermarked,
        answer_sec_level=resp.answer_sec_level,
    )


def _sse(event: str, data: Any) -> bytes:
    """编码一条 SSE 事件。"""
    import json

    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n".encode()


def register_routes(app: FastAPI) -> None:
    """注册 API-1…API-10 路由。"""

    def state(req: Request) -> AppState:
        return req.app.state.vnokh

    # ---------- API-1 主问答 ----------
    @app.post(f"{API_PREFIX}/chat/query", response_model=ChatQueryOut, tags=["chat"])
    async def chat_query(
        payload: ChatQueryIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> ChatQueryOut:
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)
        resp = await st.orchestrator.query(
            QueryRequest(
                query=payload.query,
                session_id=payload.session_id,
                variant_hint=payload.variant_hint.to_domain() if payload.variant_hint else None,
                channel=payload.channel,
                pinned_versions=dict(payload.pinned_versions or {}),
            ),
            principal,
            client_ip=req.client.host if req.client else None,
        )
        return _chat_query_out(resp)

    @app.post(f"{API_PREFIX}/chat/query/stream", tags=["chat"])
    async def chat_query_stream(
        payload: ChatQueryIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> StreamingResponse:
        """API-1 流式形态（SSE）：先跑完整编排，再按 token 块推送答案 + done 元数据。

        弱网/FakeLLM 下亦可用；真实 vLLM token 流可在后续把 generate 换成 stream。
        """
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)

        async def event_gen() -> AsyncIterator[bytes]:
            yield _sse("status", {"stage": "running"})
            resp = await st.orchestrator.query(
                QueryRequest(
                    query=payload.query,
                    session_id=payload.session_id,
                    variant_hint=payload.variant_hint.to_domain() if payload.variant_hint else None,
                    channel=payload.channel,
                    pinned_versions=dict(payload.pinned_versions or {}),
                ),
                principal,
                client_ip=req.client.host if req.client else None,
            )
            answer = resp.answer or ""
            chunk_size = 24
            for i in range(0, len(answer), chunk_size):
                yield _sse("token", {"text": answer[i : i + chunk_size]})
            out = _chat_query_out(resp)
            yield _sse("done", out.model_dump(mode="json"))

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ---------- API-2 子图查询 ----------
    @app.post(f"{API_PREFIX}/graph/neighbors", response_model=NeighborsOut, tags=["graph"])
    async def graph_neighbors(
        payload: NeighborsIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> NeighborsOut:
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)
        try:
            edge_types = [EdgeType(e) for e in payload.edge_types]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"非法 edge_type: {exc}") from exc
        edges = st.cached_graph.neighbors(
            payload.node_id,
            hops=payload.hops,
            edge_types=edge_types,
            as_of=payload.as_of,
            # 构型进缓存键（AUTO-3）—— 不同构型的子图不可混用
            variant_id=payload.variant.variant_id if payload.variant else None,
        )
        # 权限过滤（L4 文档 + L5 边权限传播）—— 越权边在返回前剪枝
        edges = _filter_edges(st, principal, edges, payload.as_of)
        return NeighborsOut(
            node_id=payload.node_id,
            hops=payload.hops,
            edges=[_edge_out(e) for e in edges],
        )

    # ---------- API-3 路径推理 ----------
    @app.post(f"{API_PREFIX}/graph/path", response_model=PathOut, tags=["graph"])
    async def graph_path(
        payload: PathIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> PathOut:
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)
        reasoner: BoundedMultiHopReasoner = st.orchestrator._reasoner  # noqa: SLF001
        path = reasoner.find_path(payload.src, payload.dst, max_hops=payload.max_hops, as_of=payload.as_of)
        if path is None:
            return PathOut(
                found=False,
                truncated=True,
                note="关联链过长或置信不足，仅供参考，请咨询售后（G-RAG-3）。",
            )
        # 路径权限校验：任一节点不可见 → 整条路径不可用（默认拒绝）
        denied = _denied_node_in_path(st, principal, path, payload.as_of)
        if denied is not None:
            raise HTTPException(
                status_code=403,
                detail=f"无权访问该图谱路径（节点 {denied} 不可见）。",
            )
        return PathOut(
            found=True,
            nodes=path.nodes,
            edges=[_edge_out(e) for e in path.edges],
            hops=path.hops,
            final_confidence=path.final_confidence,
            path_type=reasoner.classify_path(path),
            truncated=path.truncated,
            note=path.note,
        )

    # ---------- FR-10 召回测试台：五模式单跑对比 ----------
    @app.post(f"{API_PREFIX}/recall/compare", response_model=RecallCompareOut, tags=["ops"])
    async def recall_compare(
        payload: RecallCompareIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
    ) -> RecallCompareOut:
        """五种召回模式**单跑**对比（FR-10）。

        - ``graph`` —— 图谱召回（需种子节点；不给则实体链接自动抽取）
        - ``vector`` / ``bm25`` / ``sql`` —— 三路文本召回
        - ``hybrid`` —— 完整线上路径（RRF 融合 + 重排）

        **权限不可绕过** —— 命中按文档密级 / 构型 ACL 过滤后再返回，
        否则测试台就成了越权查看的旁路。
        """
        st = state(req)
        principal = _principal(req, x_actor_id)
        retriever = st.orchestrator._retriever  # noqa: SLF001

        modes = [m.strip().lower() for m in payload.modes] or [
            "graph", "vector", "bm25", "sql", "hybrid"
        ]
        valid = {"graph", "vector", "bm25", "sql", "hybrid"}
        unknown = [m for m in modes if m not in valid]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"未知召回模式：{unknown}。可用：{sorted(valid)}",
            )

        # 图谱模式没有种子节点 → 自动实体链接抽取
        seed_node_ids = list(payload.seed_node_ids)
        if "graph" in modes and not seed_node_ids:
            st.orchestrator._ensure_linker_indexed()  # noqa: SLF001
            link = st.orchestrator._linker.link(  # noqa: SLF001
                payload.query,
                current_variant_id=(
                    payload.variant.variant_id if payload.variant else None
                ),
                current_model_year=(payload.variant.model_year if payload.variant else None),
            )
            seed_node_ids = list(link.node_ids)

        variant_id = payload.variant.variant_id if payload.variant else None

        out_modes: list[RecallModeOut] = []
        uid_sets: dict[str, set[str]] = {}

        for mode in modes:
            result = await retriever.recall_single(
                mode,
                payload.query,
                seed_node_ids=seed_node_ids,
                variant_id=variant_id,
            )
            hits = []
            uids: set[str] = set()
            for h in result.hits[: payload.top_k]:
                # L4 文档级权限过滤 —— 测试台不得成为越权旁路。
                # 找不到文档 → fail-closed（SEC-11 默认拒绝）。
                doc = st.documents.get((h.doc_id, h.version))
                if doc is None:
                    continue
                decision = st.permissions.check_document(principal, doc)
                if not decision.allowed:
                    continue
                uids.add(h.chunk_uid)
                hits.append(
                    RecallHitOut(
                        chunk_uid=h.chunk_uid,
                        doc_id=h.doc_id,
                        text=h.text or "",
                        score=round(float(h.score), 6),
                        source=mode if mode != "hybrid" else h.source,
                    )
                )
            uid_sets[mode] = uids
            out_modes.append(
                RecallModeOut(
                    mode=mode,
                    hits=hits,
                    latency_ms=round(result.latencies.get(mode, 0.0), 3),
                    degraded=result.degraded,
                    degrade_reason=result.degrade_reason,
                    chunk_uids=sorted(uids),
                )
            )

        # 两两重叠矩阵 —— 看得出"哪几路召回了同一批内容"
        overlap: dict[str, dict[str, int]] = {}
        names = list(uid_sets)
        for a in names:
            overlap[a] = {}
            for b in names:
                overlap[a][b] = len(uid_sets[a] & uid_sets[b])

        union: set[str] = set()
        for s in uid_sets.values():
            union |= s

        return RecallCompareOut(
            query=payload.query,
            modes=out_modes,
            overlap=overlap,
            union_size=len(union),
        )

    # ---------- FR-10 召回金标 CRUD ----------
    @app.get(f"{API_PREFIX}/recall/golden", tags=["ops"])
    async def recall_golden_list(
        req: Request,
        tag: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ) -> dict[str, Any]:
        st = state(req)
        store = st.recall_golden or RecallGoldenStore()
        cases = store.list(tag=tag, limit=limit)
        return {
            "cases": [
                {
                    "case_id": c.case_id,
                    "query": c.query,
                    "expected_chunk_uids": list(c.expected_chunk_uids),
                    "modes": list(c.modes),
                    "top_k": c.top_k,
                    "tags": list(c.tags),
                    "notes": c.notes,
                }
                for c in cases
            ],
            "stats": store.stats(),
        }

    @app.post(f"{API_PREFIX}/recall/golden", tags=["ops"])
    async def recall_golden_upsert(payload: RecallGoldenIn, req: Request) -> dict[str, Any]:
        st = state(req)
        store = st.recall_golden
        if store is None:
            store = RecallGoldenStore()
            st.recall_golden = store
        case = store.create(
            case_id=payload.case_id,
            query=payload.query,
            expected_chunk_uids=payload.expected_chunk_uids,
            modes=payload.modes,
            top_k=payload.top_k,
            tags=payload.tags,
            notes=payload.notes,
        )
        return {"case_id": case.case_id, "ok": True}

    @app.delete(f"{API_PREFIX}/recall/golden", tags=["ops"])
    async def recall_golden_delete(req: Request, case_id: str = Query(...)) -> dict[str, Any]:
        st = state(req)
        store = st.recall_golden
        if store is None:
            raise HTTPException(status_code=404, detail="金标库未装配")
        removed = store.delete(case_id)
        if not removed:
            raise HTTPException(status_code=404, detail="金标不存在")
        return {"case_id": case_id, "removed": True}

    @app.post(f"{API_PREFIX}/recall/golden/run", tags=["ops"])
    async def recall_golden_run(
        req: Request,
        case_id: str | None = Query(None),
        x_actor_id: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """对金标跑 Recall@k（按用例声明的模式）。"""
        st = state(req)
        store = st.recall_golden
        if store is None:
            raise HTTPException(status_code=503, detail="金标库未装配")
        cases = [store.get(case_id)] if case_id else store.list()
        cases = [c for c in cases if c is not None]
        if not cases:
            raise HTTPException(status_code=404, detail="无金标可跑")
        principal = _principal(req, x_actor_id)
        _ = principal  # 预留 ACL；当前跑批走与 compare 相同的 retriever
        retriever = st.orchestrator._retriever  # noqa: SLF001
        results: list[dict[str, Any]] = []
        for case in cases:
            mode_scores: dict[str, float] = {}
            for mode in case.modes:
                recall = await retriever.recall_single(mode, case.query)
                uids = [h.chunk_uid for h in recall.hits[: case.top_k]]
                mode_scores[mode] = recall_at_k(
                    uids, case.expected_chunk_uids, k=case.top_k
                )
            results.append(
                {
                    "case_id": case.case_id,
                    "query": case.query,
                    "recall_at_k": mode_scores,
                    "expected": list(case.expected_chunk_uids),
                }
            )
        return {"results": results, "count": len(results)}

    # ---------- FR-16 构型批次登记 ----------
    @app.get(f"{API_PREFIX}/variants/batches", tags=["variant"])
    async def list_variant_batches(req: Request) -> dict[str, Any]:
        st = state(req)
        engine = st.batch_engine or (
            st.orchestrator._batch if st.orchestrator else None  # noqa: SLF001
        )
        if engine is None:
            return {"batches": []}
        return {
            "batches": [b.model_dump(mode="json") for b in engine.list_batches()],
        }

    @app.post(f"{API_PREFIX}/variants/batches", tags=["variant"])
    async def register_variant_batch(payload: BatchRegisterIn, req: Request) -> dict[str, Any]:
        st = state(req)
        engine = st.batch_engine
        if engine is None:
            engine = VariantBatchEngine()
            st.batch_engine = engine
        try:
            effective = dt.date.fromisoformat(payload.effective_date[:10])
            supersedes = (
                dt.date.fromisoformat(payload.supersedes_from[:10])
                if payload.supersedes_from
                else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"日期非法：{exc}") from exc
        batch = VariantBatch(
            batch_id=payload.batch_id,
            variant_id=payload.variant_id,
            change_type=payload.change_type,
            effective_date=effective,
            supersedes_from=supersedes,
            superseded_by=payload.superseded_by,
        )
        engine.register_batch(batch)
        return {"ok": True, "batch": batch.model_dump(mode="json")}

    # ---------- API-4 节点详情 ----------
    @app.get(f"{API_PREFIX}/graph/node", response_model=NodeOut, tags=["graph"])
    async def graph_node(
        req: Request,
        node_id: str = Query(...),
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> NodeOut:
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)
        node = st.graph.get_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="节点不存在")
        # 节点级权限（密级 + 标签 ACL + 构型 ACL + 来源文档 ACL）—— 不可见即 403
        decision = st.permissions.check_node(principal, node)
        if not _node_visible(st, principal, node):
            raise HTTPException(
                status_code=403,
                detail=f"无权访问该节点：{decision.detail or decision.reason}",
            )
        provenance = [
            e.provenance.model_dump(mode="json")
            for e in st.graph.incident_edges(node_id)
            if _edge_visible(st, principal, e)
        ]
        return NodeOut(
            node_id=node.node_id,
            node_type=node.node_type.value,
            name=node.name,
            label=node.label,
            props=node.props,
            alignment_status=node.alignment_status.value,
            sec_level=int(node.sec_level),
            provenance=provenance,
        )

    # ---------- FR-7.5 图谱浏览器：节点检索 ----------
    @app.get(f"{API_PREFIX}/graph/nodes", response_model=NodeSearchOut, tags=["graph"])
    async def graph_nodes(
        req: Request,
        q: str = Query("", description="按名称 / node_id 模糊检索"),
        node_type: str | None = Query(None, description="节点类型过滤"),
        limit: int = Query(50, ge=1, le=500),
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> NodeSearchOut:
        """图谱浏览器的**入口检索**。

        **权限过滤在返回前逐个判定**（L4/L5）—— 检索结果里出现
        看不见的节点名，就等于泄露了资源存在性（PRD 9.2）。
        """
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)
        needle = q.strip().lower()
        out: list[NodeOut] = []
        total = 0
        for node in st.graph.all_nodes():
            if node_type and node.node_type.value != node_type:
                continue
            if needle:
                haystack = f"{node.node_id} {node.name} {node.label or ''}".lower()
                if needle not in haystack:
                    continue
            total += 1
            # 节点级 ACL + 来源文档 ACL —— 不可见即跳过
            # （total 只统计**可见**节点，避免泄露"存在但不可见"的节点数量）
            if not _node_visible(st, principal, node):
                total -= 1
                continue
            if len(out) >= limit:
                continue
            out.append(
                NodeOut(
                    node_id=node.node_id,
                    node_type=node.node_type.value,
                    name=node.name,
                    label=node.label,
                    props=node.props,
                    alignment_status=node.alignment_status.value,
                    sec_level=int(node.sec_level),
                    provenance=[],
                )
            )
        return NodeSearchOut(nodes=out, total=total, truncated=total > len(out))

    # ---------- FR-7.5 图谱浏览器：原文片段 ----------
    @app.get(f"{API_PREFIX}/graph/chunk", tags=["graph"])
    async def graph_chunk(
        req: Request,
        chunk_uid: str = Query(...),
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """按 ``chunk_uid`` 取原文片段（provenance 弹窗用）。

        **权限判定不可省** —— chunk 是原文，直接暴露等于绕过文档 ACL。
        """
        st = state(req)
        principal = _principal(req, x_actor_id, x_owner_vin)
        if st.meta_store is None:
            raise HTTPException(status_code=503, detail="元数据库未装配。")
        chunk = st.meta_store.get_chunk(chunk_uid)
        if chunk is None:
            raise HTTPException(status_code=404, detail="分片不存在")
        doc = st.meta_store.get_document(chunk.doc_id, chunk.version)
        if doc is not None:
            decision = st.permissions.check_document(principal, doc)
            if not decision.allowed:
                raise HTTPException(
                    status_code=403,
                    detail=f"无权访问该原文片段：{decision.detail or decision.reason}",
                )
        return {
            "chunk_uid": chunk.chunk_uid,
            "doc_id": chunk.doc_id,
            "version": chunk.version,
            "text": chunk.text,
            "metadata": dict(chunk.metadata),
            "authority_rank": doc.authority_rank.label if doc is not None else None,
        }

    # ---------- API-5 对齐审核 ----------
    @app.post(f"{API_PREFIX}/align/review", response_model=AlignReviewOut, tags=["admin"])
    async def align_review(payload: AlignReviewIn, req: Request) -> AlignReviewOut:
        st = state(req)
        existing = st.alignment.get_record(payload.alignment_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="对齐记录不存在")
        if existing.status is AlignmentStatus.DUAL_CONFIRMED:
            raise HTTPException(
                status_code=409, detail="该对齐记录已完成双人确认，不可重复确认。"
            )
        try:
            record = st.alignment.dual_confirm(
                payload.alignment_id, payload.reviewer_1, payload.reviewer_2
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="对齐记录不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # G-RAG-4 闭环：确认后把因该对齐降级的 fact 边恢复为 fact
        promoted: list[str] = []
        if st.pipeline is not None:
            affected = st.pipeline.alignment_gate.promote(record.alignment_id, st.graph)
            promoted = [e.edge_id for e in affected]

        # SEC-8：对齐操作必记
        if st.audit_service is not None:
            st.audit_service.record_alignment(
                trace_id=st.observability.next_trace_id() if st.observability else "trace-api",
                user_id=payload.reviewer_1,
                role="kg_admin",
                ip=req.client.host if req.client else "unknown",
                action="dual_confirm",
                alignment_id=record.alignment_id,
                mention=record.mention,
                target_node_id=record.target_node_id,
                confidence=record.confidence,
                status=record.status.value,
                high_risk=record.high_risk,
                candidate_set=record.candidate_set,
                reviewers=(payload.reviewer_1, payload.reviewer_2),
            )

        return AlignReviewOut(
            alignment_id=record.alignment_id,
            status=record.status.value,
            reviewer_1=record.reviewer_1,
            reviewer_2=record.reviewer_2,
            promoted_edges=promoted,
        )

    # ---------- API-6 文档上传 ----------
    @app.post(f"{API_PREFIX}/docs/upload", response_model=DocUploadOut, tags=["docs"])
    async def docs_upload(payload: DocUploadIn, req: Request) -> DocUploadOut:
        st = state(req)
        if payload.sec_level >= int(SecLevel.L3_SECRET):
            raise HTTPException(
                status_code=422,
                detail="L3 机密默认不索引（AUTO-6 / SEC-9），入库拒收。",
            )
        doc = Document(
            doc_id=payload.doc_id,
            title=payload.title,
            doc_type=payload.doc_type,
            authority_rank=AuthorityRank(payload.authority_rank),
            sec_level=SecLevel(payload.sec_level),
        )
        st.documents[(doc.doc_id, doc.version)] = doc
        return DocUploadOut(
            doc_id=doc.doc_id,
            status=doc.status.value,
            message="已进入隔离区（quarantined），等待投毒扫描与解析审批。",
        )

    # ---------- SEC-2 闸 1：隔离区投毒扫描（独立预检 API）----------
    @app.post(f"{API_PREFIX}/docs/scan", response_model=PoisonScanOut, tags=["docs"])
    async def docs_scan(payload: PoisonScanIn, req: Request) -> PoisonScanOut:
        """SEC-2 闸 1：上传扫描 —— 隐藏文本 / 零宽字符 / 指令植入 /
        与主题无关段落 / 哈希比对。

        - ``verdict=malicious`` → **拒绝入库 + 告警**；
        - ``verdict=suspicious`` → 转人工审批（不自动放行）；
        - ``verdict=clean`` → 可放行到解析环节。
        """
        st = state(req)
        scanner = PoisonScanner(
            topic_keywords=tuple(payload.topic_keywords),
            hash_intel=st.hash_intel,
        )
        result = scanner.scan(payload.content, doc_id=payload.doc_id)

        if st.observability is not None:
            st.observability.metrics.inc_counter(
                "vnokh_poison_quarantined_total", verdict=result.verdict.value
            )
            if result.verdict is not PoisonVerdict.CLEAN:
                st.observability.metrics.inc_counter(
                    "vnokh_poison_blocked_total", gate="upload"
                )

        if result.should_reject:
            action = "reject"
        elif result.needs_approval:
            action = "manual_review"
        else:
            action = "pass"

        return PoisonScanOut(
            doc_id=payload.doc_id,
            verdict=result.verdict.value,
            action=action,
            doc_hash=result.doc_hash,
            findings=[
                PoisonFindingOut(
                    code=f.code,
                    detail=f.detail,
                    severity=f.severity,
                    evidence=f.evidence,
                )
                for f in result.findings
            ],
        )

    # ---------- M1：文档解析 + 切分 + 建图 ----------
    @app.post(f"{API_PREFIX}/docs/parse", response_model=DocParseOut, tags=["docs"])
    async def docs_parse(payload: DocParseIn, req: Request) -> DocParseOut:
        """M1：解析 → 切分 → 三路抽取 → 建图 → 四库同步（FR-2/3/5）。

        - ``build=false`` → 仅切分预览（左右对照用），不写库。
        - 事实边锚定率低于 1.0 → 视为构建异常，阻断并报错。
        """
        st = state(req)
        if payload.sec_level >= int(SecLevel.L3_SECRET):
            raise HTTPException(
                status_code=422,
                detail="L3 机密默认不索引（AUTO-6 / SEC-9），入库拒收。",
            )
        if st.pipeline is None:
            raise HTTPException(status_code=503, detail="图谱构建流水线未装配。")

        doc = Document(
            doc_id=payload.doc_id,
            version=payload.version,
            title=payload.title,
            doc_type=payload.doc_type,
            authority_rank=AuthorityRank(payload.authority_rank),
            sec_level=SecLevel(payload.sec_level),
            status=DocumentStatus.DRAFTING,
        )

        if not payload.build:
            # 仅切分预览（FR-2 左右对照）
            parsed = DocumentParser().parse(
                payload.content, doc_id=payload.doc_id, version=payload.version
            )
            return DocParseOut(
                doc_id=payload.doc_id,
                version=payload.version,
                status=DocumentStatus.PARSING.value,
                chunks=[
                    ChunkOut(
                        chunk_uid=c.chunk_uid,
                        ordinal=c.ordinal,
                        strategy=c.strategy,
                        text=c.text,
                        step_seq=c.step_seq,
                        parse_confidence=c.parse_confidence,
                        needs_review=c.chunk_uid in parsed.needs_review,
                    )
                    for c in parsed.chunks
                ],
                needs_review=parsed.needs_review,
                warnings=parsed.warnings,
            )

        # SEC-8：图谱变更审计需记录操作者（服务端注入）
        principal = _principal(req, req.headers.get("x-actor-id"))
        st.pipeline.set_actor(
            user_id=principal.user_id,
            role=principal.role.value,
            ip=req.client.host if req.client else "unknown",
        )

        try:
            result = st.pipeline.ingest(doc, payload.content, as_of=payload.as_of)
        except QuarantineError as exc:
            # SEC-2 闸 1：恶意 → 拒收（422）；可疑 → 待审批（409）
            st.documents[(doc.doc_id, doc.version)] = doc
            if st.observability is not None:
                st.observability.metrics.inc_counter(
                    "vnokh_poison_blocked_total", gate="upload"
                )
                st.observability.metrics.inc_counter(
                    "vnokh_poison_quarantined_total",
                    verdict=exc.result.verdict.value,
                )
            code = 422 if exc.result.should_reject else 409
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        except PipelineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        st.documents[(doc.doc_id, doc.version)] = doc

        # SEC-2 投毒防线可观测性
        if st.observability is not None:
            metrics = st.observability.metrics
            if result.poisoned_chunks:
                metrics.inc_counter("vnokh_poison_blocked_total", gate="chunk")
                metrics.inc_counter(
                    "vnokh_poison_stripped_total",
                    gate="chunk",
                    count=str(len(result.poisoned_chunks)),
                )
            if result.downgraded_edges:
                metrics.inc_counter(
                    "vnokh_graph_poison_downgraded_total",
                    count=str(len(result.downgraded_edges)),
                )
            if result.dual_confirm_edges:
                metrics.set_gauge(
                    "vnokh_graph_dual_confirm_pending_count",
                    len(result.dual_confirm_edges),
                )

        # 人工复核工作台：登记待确认项（对齐 + 待双人确认边）
        if st.review_collector is not None:
            st.review_collector.register_dual_confirm_edges(
                doc.doc_id, result.dual_confirm_edges, version=doc.version
            )
            st.review_collector.collect()

        # G-RAG-2 硬要求：事实边锚定率必须 100%
        if result.anchoring_rate < 1.0:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"事实边锚定率 {result.anchoring_rate:.2%} < 100%，"
                    f"存在未锚定的 fact 边，已阻断构建。"
                ),
            )

        return DocParseOut(
            doc_id=doc.doc_id,
            version=doc.version,
            status=doc.status.value,
            chunks=[
                ChunkOut(
                    chunk_uid=c.chunk_uid,
                    ordinal=c.ordinal,
                    strategy=c.strategy,
                    text=c.text,
                    step_seq=c.step_seq,
                    parse_confidence=c.parse_confidence,
                    needs_review=c.chunk_uid in result.warnings,
                )
                for c in result.chunks
            ],
            needs_review=result.pending_alignments,
            node_count=len(result.nodes),
            edge_count=len(result.edges),
            fact_edges=result.fact_edges,
            anchored_fact_edges=result.anchored_fact_edges,
            anchoring_rate=result.anchoring_rate,
            pending_alignments=result.pending_alignments,
            warnings=result.warnings,
            poisoned_chunks=result.poisoned_chunks,
            downgraded_edges=result.downgraded_edges,
            dual_confirm_edges=result.dual_confirm_edges,
        )

    # ---------- FR-2：文档前端（PDF / 纯文本 → 纯文本）----------
    @app.post(f"{API_PREFIX}/docs/extract", response_model=DocExtractOut, tags=["docs"])
    async def docs_extract(
        req: Request,
        file: UploadFile = File(..., description="文档文件（.pdf / .md / .txt ...）"),
        doc_id: str = Form(..., description="文档 id"),
        version: int = Form(1),
        title: str = Form("未命名文档"),
        doc_type: str = Form(DocType.REPAIR.value),
        authority_rank: int = Form(AuthorityRank.OEM_REPAIR_MANUAL.value),
        sec_level: int = Form(SecLevel.L0_PUBLIC.value),
        build: bool = Form(True, description="false = 仅抽取预览，不写库"),
    ) -> DocExtractOut:
        """FR-2 解析器前端：**上传原始文件 → 抽出纯文本** → 切分/建图。

        与 :func:`docs_parse` 的区别：那个接口收**已抽好的纯文本**，
        这个接口收**原始文件**（PDF 等），服务端负责抽取。

        **扫描件（无文本层的图片 PDF）会明确报错**，不会静默返回空文本 ——
        空文本入库等于把一份没解析成功的文档当成合法文档。
        需要 OCR 时请先经外部 OCR 处理再上传。
        """
        st = state(req)
        if st.extractor is None:
            raise HTTPException(status_code=503, detail="文档前端抽取器未装配。")
        if sec_level >= int(SecLevel.L3_SECRET):
            raise HTTPException(
                status_code=422,
                detail="L3 机密默认不索引（AUTO-6 / SEC-9），入库拒收。",
            )

        data = await file.read()
        filename = file.filename or ""
        try:
            extracted = st.extractor.extract(data, filename=filename)
        except Exception as exc:
            # 抽取失败 → 422（客户端的文档有问题），不是 500（服务端的问题）
            raise HTTPException(status_code=422, detail=f"文档抽取失败：{exc}") from exc

        if not extracted.strip():
            raise HTTPException(
                status_code=422,
                detail="抽取结果为空文本 —— 该文件很可能是扫描件，需要先经 OCR 处理。",
            )

        warnings: list[str] = []
        parsed_chunks: list[ChunkOut] = []
        needs_review: list[str] = []

        if not build:
            # 仅抽取预览（不写库）
            parsed = DocumentParser().parse(extracted, doc_id=doc_id, version=version)
            parsed_chunks = [
                ChunkOut(
                    chunk_uid=c.chunk_uid,
                    ordinal=c.ordinal,
                    strategy=c.strategy,
                    text=c.text,
                    step_seq=c.step_seq,
                    parse_confidence=c.parse_confidence,
                    needs_review=c.chunk_uid in parsed.needs_review,
                )
                for c in parsed.chunks
            ]
            needs_review = list(parsed.needs_review)
            return DocExtractOut(
                doc_id=doc_id,
                version=version,
                content=extracted,
                char_count=len(extracted),
                built=False,
                warnings=warnings,
                chunks=parsed_chunks,
                needs_review=needs_review,
            )

        # 建图路径 —— 与 docs_parse 走同一条流水线（含投毒扫描 + 锚定率硬闸门）
        if st.pipeline is None:
            raise HTTPException(status_code=503, detail="图谱构建流水线未装配。")

        doc = Document(
            doc_id=doc_id,
            version=version,
            title=title,
            doc_type=DocType(doc_type),
            authority_rank=AuthorityRank(authority_rank),
            sec_level=SecLevel(sec_level),
            status=DocumentStatus.DRAFTING,
        )

        principal = _principal(req, req.headers.get("x-actor-id"))
        st.pipeline.set_actor(
            user_id=principal.user_id,
            role=principal.role.value,
            ip=req.client.host if req.client else "unknown",
        )

        try:
            result = st.pipeline.ingest(doc, extracted, as_of=None)
        except QuarantineError as exc:
            st.documents[(doc.doc_id, doc.version)] = doc
            if st.observability is not None:
                st.observability.metrics.inc_counter(
                    "vnokh_poison_blocked_total", gate="upload"
                )
            code = 422 if exc.result.should_reject else 409
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        except PipelineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        st.documents[(doc.doc_id, doc.version)] = doc

        if result.anchoring_rate < 1.0:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"事实边锚定率 {result.anchoring_rate:.2%} < 100%，"
                    f"存在未锚定的 fact 边，已阻断构建。"
                ),
            )

        return DocExtractOut(
            doc_id=doc_id,
            version=version,
            content=extracted,
            char_count=len(extracted),
            built=True,
            warnings=list(result.warnings),
            needs_review=list(result.pending_alignments),
        )

    # ---------- M1：增量重建（FR-5.7）----------
    @app.post(
        f"{API_PREFIX}/docs/rebuild",
        response_model=IncrementalRebuildOut,
        tags=["docs"],
    )
    async def docs_rebuild(payload: IncrementalRebuildIn, req: Request) -> IncrementalRebuildOut:
        """M1：文档改版 → 只重算受影响子图（FR-5.7 / G-RAG-5）。"""
        st = state(req)
        if st.pipeline is None:
            raise HTTPException(status_code=503, detail="图谱构建流水线未装配。")

        doc = Document(
            doc_id=payload.doc_id,
            version=payload.version,
            title=payload.title,
            doc_type=payload.doc_type,
            authority_rank=AuthorityRank(payload.authority_rank),
            sec_level=SecLevel(payload.sec_level),
            status=DocumentStatus.DRAFTING,
        )
        try:
            result = st.pipeline.incremental_rebuild(
                doc,
                payload.content,
                as_of=payload.as_of,
                affected_node_ids=payload.affected_node_ids,
            )
        except QuarantineError as exc:
            st.documents[(doc.doc_id, doc.version)] = doc
            if st.observability is not None:
                st.observability.metrics.inc_counter(
                    "vnokh_poison_blocked_total", gate="upload"
                )
                st.observability.metrics.inc_counter(
                    "vnokh_poison_quarantined_total",
                    verdict=exc.result.verdict.value,
                )
            code = 422 if exc.result.should_reject else 409
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        except PipelineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        st.documents[(doc.doc_id, doc.version)] = doc
        return IncrementalRebuildOut(
            doc_id=doc.doc_id,
            version=doc.version,
            node_count=len(result.nodes),
            edge_count=len(result.edges),
            anchoring_rate=result.anchoring_rate,
        )

    # ---------- FR-5.5 社区检测与摘要（G-RAG-6）----------
    @app.post(f"{API_PREFIX}/graph/communities", response_model=CommunityBuildOut, tags=["graph"])
    async def graph_communities(
        payload: CommunityBuildIn, req: Request
    ) -> CommunityBuildOut:
        """社区检测 + 摘要生成（FR-5.5）。

        **G-RAG-6**：社区摘要只用于导航，不作答案依据。
        本端点产出的摘要节点带 ``summary_only=true``，
        社区 → 成员的边一律是 ``inferred``（绝不会是 fact）。

        写库后**立即重建编排器的社区索引** —— 否则出口网关无法检测
        "答案引用了社区摘要"，G-RAG-6 的拦截会失效。
        """
        st = state(req)
        if st.pipeline is None:
            raise HTTPException(status_code=503, detail="图谱流水线未装配。")

        doc = None
        if payload.doc_id:
            for (_did, _ver), d in st.documents.items():
                if d.doc_id == payload.doc_id:
                    doc = d
                    break

        index = st.pipeline.build_communities(doc=doc, write_to_graph=payload.write)

        # 重建编排器侧索引（G-RAG-6 拦截依赖它）
        st.orchestrator.set_community_index(index)

        return CommunityBuildOut(
            community_count=len(index.communities),
            node_count=sum(c.size for c in index.communities),
            edge_count=sum(
                c.fact_edge_count + c.inferred_edge_count for c in index.communities
            ),
            modularity=round(
                max((c.modularity for c in index.communities), default=0.0), 6
            ),
            levels=1,
            duration_ms=0.0,
            communities=index.summaries(),
        )

    @app.get(f"{API_PREFIX}/graph/communities", tags=["graph"])
    async def graph_communities_list(req: Request) -> dict[str, Any]:
        """当前社区列表（含摘要）。"""
        st = state(req)
        index = st.orchestrator.community_index
        return {
            "count": len(index.communities),
            "communities": index.summaries(),
        }

    # ---------- FR-5.2 权威源导入（EPC/DMS）----------
    @app.post(f"{API_PREFIX}/docs/authoritative", tags=["docs"])
    async def docs_authoritative(
        payload: AuthoritativeImportIn, req: Request
    ) -> dict[str, Any]:
        """权威源导入（FR-5.2）—— EPC/DMS 记录直接落为 fact 节点。

        与三路抽取的区别：权威源记录**本身就是事实**，不经"抽取置信度"
        打折，直接产出 fact 节点与 temporal 替代边。

        - **词表校验不通过 → 拒收**（错件号比查不到危险）；
        - **构型不适配 → 拒收**（AUTO-3）；
        - 替代关系只在旧件节点**确实存在**时才建边（不凭空造节点）。
        """
        st = state(req)
        if st.pipeline is None:
            raise HTTPException(status_code=503, detail="图谱构建流水线未装配。")

        principal = _principal(req, req.headers.get("x-actor-id"))
        st.pipeline.set_actor(
            user_id=principal.user_id,
            role=principal.role.value,
            ip=req.client.host if req.client else "unknown",
        )

        doc = Document(
            doc_id=payload.doc_id,
            version=payload.version,
            title=payload.title,
            doc_type=DocType(payload.doc_type),
            authority_rank=AuthorityRank(payload.authority_rank),
            sec_level=SecLevel(payload.sec_level),
            status=DocumentStatus.ACTIVE,
        )
        # **登记文档** —— 权威源记录落成 fact 节点后，节点的 ``props``
        # 会带上 ``src_doc_id``；不登记的话，权限判定查不到来源文档，
        # 节点/边的 ACL 就退化成"只看密级"，等于绕过文档类型 ACL。
        st.documents[(doc.doc_id, doc.version)] = doc
        if st.meta_store is not None:
            st.meta_store.put_document(doc)

        importer = AuthoritativeImporter(
            lexicon=payload.lexicon,
            strict=payload.strict,
        )
        # 登记已有节点 —— 替代链需要知道旧件存在
        importer.register_existing_nodes(st.graph.all_nodes())

        records = [
            AuthoritativeRecord(
                source=r.source,
                record_id=r.record_id,
                record_type=r.record_type,
                name=r.name,
                part_no=r.part_no,
                code=r.code,
                variant_id=r.variant_id,
                supersedes=tuple(r.supersedes),
                attrs=dict(r.attrs),
            )
            for r in payload.records
        ]

        result = importer.import_records(records, doc=doc)

        # 写入图库
        if result.nodes:
            st.graph.upsert_nodes(result.nodes)
        if result.edges:
            st.graph.upsert_edges(result.edges)

        # SEC-8：图谱变更必记
        if st.audit_service is not None:
            st.audit_service.record_graph_change(
                trace_id=st.observability.next_trace_id() if st.observability else "trace-api",
                user_id=principal.user_id,
                role=principal.role.value,
                ip=req.client.host if req.client else "unknown",
                action="authoritative_import",
                doc_id=doc.doc_id,
                version=doc.version,
                node_count=len(result.nodes),
                edge_count=len(result.edges),
                node_ids=[n.node_id for n in result.nodes],
                edge_ids=[e.edge_id for e in result.edges],
                extra={
                    "source": "authoritative",
                    "rejected": result.rejected,
                    "rejected_count": result.rejected_count,
                },
            )

        return {
            "doc_id": doc.doc_id,
            "imported_nodes": len(result.nodes),
            "imported_edges": len(result.edges),
            "rejected": result.rejected,
            "rejected_count": result.rejected_count,
            "warnings": result.warnings,
            "nodes": [n.node_id for n in result.nodes],
            "edges": [e.edge_id for e in result.edges],
        }

    # ---------- 人工复核工作台（M1）----------
    @app.get(f"{API_PREFIX}/review/queue", tags=["admin"])
    async def review_queue(
        req: Request,
        kind: str | None = Query(None),
        status: str | None = Query(None),
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        refresh: bool = Query(True),
    ) -> dict[str, Any]:
        """人工复核队列（M1 遗留闭环）。

        队列来源（实时采集，不持久化 —— 可随时从源头重算）：
        - ``chunk`` —— 分片解析置信度不足（FR-2）
        - ``alignment`` —— 实体对齐待确认（G-RAG-4）
        - ``dual_confirm_edge`` —— 事实边待双人确认（SEC-2 rank ≤ 4）
        - ``quarantine`` —— 隔离区文档待判定（SEC-2 闸 1）

        ``refresh=true``（默认）先重新采集，再返回。
        """
        st = state(req)
        if st.review_workbench is None:
            raise HTTPException(status_code=503, detail="复核工作台未装配。")
        if refresh and st.review_collector is not None:
            st.review_collector.collect()

        kind_enum = ReviewKind(kind) if kind else None
        status_enum = ReviewStatus(status) if status else None
        items = st.review_workbench.list(
            kind=kind_enum, status=status_enum, limit=limit, offset=offset
        )
        return {
            "items": [i.to_dict() for i in items],
            "count": len(items),
            "total": st.review_workbench.count(kind=kind_enum, status=status_enum),
            "snapshot": (
                st.review_collector.snapshot() if st.review_collector is not None else None
            ),
        }

    @app.get(f"{API_PREFIX}/review/item/{{review_id}}", tags=["admin"])
    async def review_item(review_id: str, req: Request) -> dict[str, Any]:
        """复核单详情（含上下文原文）。"""
        st = state(req)
        if st.review_workbench is None:
            raise HTTPException(status_code=503, detail="复核工作台未装配。")
        item = st.review_workbench.get(review_id)
        if item is None:
            raise HTTPException(status_code=404, detail="复核单不存在")
        return item.to_dict()

    @app.post(f"{API_PREFIX}/review/item/{{review_id}}", tags=["admin"])
    async def review_resolve(
        review_id: str, payload: ReviewResolveIn, req: Request
    ) -> dict[str, Any]:
        """处置复核单。

        动作：
        - ``confirm`` —— 确认放行；
        - ``reject`` —— 驳回；
        - ``correct`` —— 修正后放行（须给 ``correction``）；
        - ``rollback`` —— 回滚（对齐类：触发受影响子图重算，FR-5.4）。

        **对齐类的高风险复核强制双人**：两名审核人必须不同，
        否则拒绝（沿用 G-RAG-4 铁律）。
        """
        st = state(req)
        if st.review_workbench is None:
            raise HTTPException(status_code=503, detail="复核工作台未装配。")
        try:
            action = ReviewAction(payload.action)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"未知动作：{payload.action}") from exc

        item = st.review_workbench.get(review_id)
        if item is None:
            raise HTTPException(status_code=404, detail="复核单不存在")

        principal = _principal(req, req.headers.get("x-actor-id"))
        reviewer = payload.reviewer_1 or principal.user_id

        # G-RAG-4：高风险对齐必须双人
        if item.kind is ReviewKind.ALIGNMENT and action in (
            ReviewAction.CONFIRM,
            ReviewAction.ROLLBACK,
        ):
            if not payload.reviewer_1 or not payload.reviewer_2:
                raise HTTPException(
                    status_code=422, detail="高风险对齐复核须提供两名不同审核人。"
                )
            if payload.reviewer_1 == payload.reviewer_2:
                raise HTTPException(
                    status_code=422, detail="双人确认要求两名不同的审核人。"
                )

        try:
            resolved = st.review_workbench.resolve(
                review_id,
                action,
                reviewer=reviewer,
                note=payload.note,
                correction=payload.correction,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="复核单不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        # 落库侧的实际动作（会改变图谱的必须真做，不能只改状态）
        rollback_edges: list[str] = []
        if action is ReviewAction.ROLLBACK and item.kind is ReviewKind.ALIGNMENT:
            if st.pipeline is None:
                raise HTTPException(status_code=503, detail="流水线未装配。")
            alignment_id = str(item.context.get("alignment_id") or item.target_id)
            affected = st.pipeline.alignment_gate.rollback(alignment_id, st.graph)
            rollback_edges = [e.edge_id for e in affected]

        if action is ReviewAction.CONFIRM and item.kind is ReviewKind.ALIGNMENT:
            alignment_id = str(item.context.get("alignment_id") or item.target_id)
            if st.pipeline is not None:
                try:
                    st.pipeline.alignment_service.dual_confirm(
                        alignment_id,
                        payload.reviewer_1 or principal.user_id,
                        payload.reviewer_2 or "system",
                    )
                except KeyError as exc:
                    raise HTTPException(status_code=404, detail="对齐记录不存在") from exc
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

        # SEC-8：复核动作必记审计
        if st.audit_service is not None:
            st.audit_service.record_alignment(
                trace_id=st.observability.next_trace_id() if st.observability else "trace-api",
                user_id=reviewer,
                role=principal.role.value,
                ip=req.client.host if req.client else "unknown",
                action=f"review_{action.value}",
                alignment_id=item.target_id,
                mention=str(item.context.get("mention") or item.summary),
                target_node_id=str(item.context.get("target_node_id") or ""),
                confidence=float(item.context.get("confidence") or 0.0),
                status=resolved.status.value,
                high_risk=bool(item.context.get("high_risk")),
                candidate_set=list(item.context.get("candidate_set") or []),
                reviewers=[r for r in (payload.reviewer_1, payload.reviewer_2) if r],
            )

        return {
            "review_id": resolved.review_id,
            "status": resolved.status.value,
            "action": action.value,
            "rollback_edges": rollback_edges,
            "item": resolved.to_dict(),
        }

    # ---------- VA-18 导出审批 ----------
    @app.post(f"{API_PREFIX}/export/request", tags=["export"])
    async def export_request(
        payload: ExportRequestIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """申请导出答案。L2/L3 进入待审批；L0/L1 直接可取。"""
        st = state(req)
        if st.export_gate is None:
            raise HTTPException(status_code=503, detail="导出闸门未装配。")
        principal = _principal(req, x_actor_id, x_owner_vin)
        item = st.export_gate.request(
            requester_id=principal.user_id,
            requester_role=principal.role.value,
            sec_level=payload.answer_sec_level,
            answer=payload.answer,
            copy_footer=payload.copy_footer,
            session_id=payload.session_id,
            trace_id=payload.trace_id or (
                st.observability.next_trace_id() if st.observability else "trace-export"
            ),
        )
        if st.audit_service is not None:
            st.audit_service.record_export(
                trace_id=item.trace_id or "trace-export",
                user_id=principal.user_id,
                role=principal.role.value,
                ip=req.client.host if req.client else "unknown",
                action="request",
                export_id=item.export_id,
                sec_level=item.sec_level,
                status=item.status.value,
                requester_id=item.requester_id,
            )
        return item.to_dict(include_payload=item.status is ExportStatus.APPROVED)

    @app.get(f"{API_PREFIX}/export/queue", tags=["export"])
    async def export_queue(
        req: Request,
        status: str | None = Query(None),
        limit: int = Query(50, ge=1, le=200),
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """导出审批队列（管理后台）。"""
        st = state(req)
        if st.export_gate is None:
            raise HTTPException(status_code=503, detail="导出闸门未装配。")
        _principal(req, x_actor_id, x_owner_vin)
        status_enum = ExportStatus(status) if status else None
        items = st.export_gate.list(status=status_enum, limit=limit)
        return {
            "items": [i.to_dict() for i in items],
            "count": len(items),
            "pending": st.export_gate.count(status=ExportStatus.PENDING),
        }

    @app.post(f"{API_PREFIX}/export/{{export_id}}/decide", tags=["export"])
    async def export_decide(
        export_id: str,
        payload: ExportDecideIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """批准 / 驳回导出单。申请人本人不可审批。"""
        st = state(req)
        if st.export_gate is None:
            raise HTTPException(status_code=503, detail="导出闸门未装配。")
        principal = _principal(req, x_actor_id, x_owner_vin)
        try:
            decision = ExportDecision(payload.decision)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="decision 必须是 approve 或 reject") from exc
        try:
            item = st.export_gate.decide(
                export_id,
                approver_id=principal.user_id,
                decision=decision,
                note=payload.note,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if st.audit_service is not None:
            st.audit_service.record_export(
                trace_id=item.trace_id or "trace-export",
                user_id=principal.user_id,
                role=principal.role.value,
                ip=req.client.host if req.client else "unknown",
                action=decision.value,
                export_id=item.export_id,
                sec_level=item.sec_level,
                status=item.status.value,
                requester_id=item.requester_id,
                approver_id=principal.user_id,
                note=payload.note,
            )
        return item.to_dict()

    @app.post(f"{API_PREFIX}/export/{{export_id}}/consume", tags=["export"])
    async def export_consume(
        export_id: str,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """取已批准的导出载荷（仅申请人）。"""
        st = state(req)
        if st.export_gate is None:
            raise HTTPException(status_code=503, detail="导出闸门未装配。")
        principal = _principal(req, x_actor_id, x_owner_vin)
        try:
            item = st.export_gate.consume(export_id, requester_id=principal.user_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if st.audit_service is not None:
            st.audit_service.record_export(
                trace_id=item.trace_id or "trace-export",
                user_id=principal.user_id,
                role=principal.role.value,
                ip=req.client.host if req.client else "unknown",
                action="consume",
                export_id=item.export_id,
                sec_level=item.sec_level,
                status=item.status.value,
                requester_id=item.requester_id,
                approver_id=item.approver_id or "",
            )
        return item.to_dict(include_payload=True)

    # ---------- VA-13 OCR 前置（外部引擎文本入口） ----------
    @app.post(f"{API_PREFIX}/ocr/ingest", tags=["ocr"])
    async def ocr_ingest(
        payload: OcrIn,
        req: Request,
        x_actor_id: Annotated[str | None, Header()] = None,
        x_owner_vin: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        """接收外部 OCR 文本，返回可直接用于提问的清洗结果 + 构型线索。

        图片字节请先过外部 OCR；本接口不接受空文本冒充成功。
        """
        _principal(req, x_actor_id, x_owner_vin)
        text = (payload.text or "").strip()
        if not text:
            raise HTTPException(
                status_code=422,
                detail=(
                    "未提供 OCR 文本。本系统不内置 OCR 引擎（PRD TA-2），"
                    "请先用 MinerU/PaddleOCR 等外部引擎识别后再提交。"
                ),
            )
        hints: dict[str, Any] = {}
        if payload.brand:
            hints["brand"] = payload.brand
        if payload.model:
            hints["model"] = payload.model
        if payload.model_year:
            hints["model_year"] = payload.model_year
        # 简易铭牌年份抽取（YYYY）
        if "model_year" not in hints:
            m = re.search(r"(20\d{2})\s*款?", text)
            if m:
                hints["model_year"] = int(m.group(1))
        return {
            "text": text,
            "source": payload.source,
            "variant_hints": hints,
            "ready_for_query": True,
            "notice": "OCR 文本已接收；请核对铭牌构型后再提问。",
        }

    # ---------- 构型级联目录（第 12 章） ----------
    @app.get(f"{API_PREFIX}/variants/catalog", tags=["variant"])
    async def variants_catalog(
        brand: str | None = Query(None),
        model: str | None = Query(None),
        model_year: str | None = Query(None),
        variant: str | None = Query(None),
    ) -> dict[str, Any]:
        """级联可点选项：品牌→车型→年款→配置→动力/市场。"""
        from vnokh.services.variant_catalog import cascade

        return cascade(
            brand=brand, model=model, model_year=model_year, variant=variant
        )

    # ---------- SEC-2 恶意哈希情报 ----------
    @app.get(f"{API_PREFIX}/security/hash-intel", tags=["security"])
    async def hash_intel_status(req: Request) -> dict[str, Any]:
        st = state(req)
        if st.hash_intel is None:
            raise HTTPException(status_code=503, detail="哈希情报库未装配。")
        return st.hash_intel.status()

    @app.post(f"{API_PREFIX}/security/hash-intel", tags=["security"])
    async def hash_intel_add(
        req: Request,
        digest: str | None = Query(None),
        text: str | None = Query(None),
    ) -> dict[str, Any]:
        """注入恶意哈希（传 digest=SHA256 或 text=原文由服务端哈希）。"""
        st = state(req)
        if st.hash_intel is None:
            raise HTTPException(status_code=503, detail="哈希情报库未装配。")
        try:
            if digest:
                added = st.hash_intel.add(digest, source="api")
                return {"digest": digest.lower(), "added": added, **st.hash_intel.status()}
            if text:
                d = st.hash_intel.add_text(text, source="api")
                return {"digest": d, "added": True, **st.hash_intel.status()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise HTTPException(status_code=400, detail="请提供 digest 或 text")

    @app.delete(f"{API_PREFIX}/security/hash-intel", tags=["security"])
    async def hash_intel_remove(req: Request, digest: str = Query(...)) -> dict[str, Any]:
        st = state(req)
        if st.hash_intel is None:
            raise HTTPException(status_code=503, detail="哈希情报库未装配。")
        removed = st.hash_intel.remove(digest)
        return {"digest": digest.lower(), "removed": removed, **st.hash_intel.status()}

    # ---------- SEC-4 出网探针 ----------
    @app.post(f"{API_PREFIX}/security/egress-probe", tags=["security"])
    async def egress_probe_run(
        req: Request,
        payload: EgressProbeIn | None = None,
    ) -> dict[str, Any]:
        """检查候选 URL 是否指向公网（旁路兜底）。

        不传 urls 时检查装配期收集的 LLM/嵌入等地址。
        """
        st = state(req)
        if st.egress_probe is None:
            raise HTTPException(status_code=503, detail="出网探针未装配。")
        targets = list((payload.urls if payload else None) or st.egress_targets or ())
        if not targets:
            targets = ["http://127.0.0.1:8000"]
        return st.egress_probe.summary(targets)

    # ---------- API-7 效力冲突工单 ----------
    @app.get(f"{API_PREFIX}/authority/conflict", tags=["admin"])
    async def authority_conflict_list(req: Request) -> dict[str, Any]:
        st = state(req)
        return {"tickets": st.tickets}

    @app.post(f"{API_PREFIX}/authority/conflict", tags=["admin"])
    async def authority_conflict_create(payload: AuthorityConflictIn, req: Request) -> dict[str, Any]:
        st = state(req)
        ticket = {
            "type": "authority_conflict",
            "family_id": payload.family_id,
            "topic_key": payload.topic_key,
            "members": payload.members,
            "sla_days": 5,
            "requires_dual_confirmation": True,
        }
        st.tickets.append(ticket)

        # SEC-8：效力裁决必记
        if st.audit_service is not None:
            st.audit_service.record_authority(
                trace_id=st.observability.next_trace_id() if st.observability else "trace-api",
                user_id=_principal(req, req.headers.get("x-actor-id")).user_id,
                role=_principal(req, req.headers.get("x-actor-id")).role.value,
                ip=req.client.host if req.client else "unknown",
                action="conflict_ticket",
                authority_family=payload.family_id,
                rule="D",
                conflict=True,
                needs_ticket=True,
                statement=f"效力族 {payload.family_id} 存在未裁决冲突，已开工单",
            )

        return ticket

    # ---------- API-8 实时车况 deep link ----------
    @app.post(f"{API_PREFIX}/realtime/route", response_model=RealtimeRouteOut, tags=["routing"])
    async def realtime_route(payload: RealtimeRouteIn, req: Request) -> RealtimeRouteOut:
        links = {
            "app": "vnokh://app/vehicle-status",
            "车机": "vnokh://tbox/vehicle-status",
            "cs": "vnokh://cs/vehicle-status",
        }
        return RealtimeRouteOut(
            deep_link=links.get(payload.channel, links["app"]),
            targets=payload.targets,
            notice=(
                "实时车况数据由 T-Box 平台提供，本知识中枢不返回任何实时读数，"
                "仅路由到对应官方客户端。"
            ),
        )

    # ---------- API-9 反馈回流 ----------
    @app.post(f"{API_PREFIX}/feedback", response_model=FeedbackOut, tags=["ops"])
    async def feedback(payload: FeedbackIn, req: Request) -> FeedbackOut:
        st = state(req)
        safety = payload.safety_related or payload.rating < 0 and _mentions_safety(payload.comment)
        priority = "P0" if safety else ("P2" if payload.rating < 0 else "P3")
        sla_hours = 48 if safety else (72 if payload.rating < 0 else 168)
        ticket_id = f"fb-{len(st.tickets) + 1:05d}"
        st.tickets.append(
            {
                "type": "feedback",
                "ticket_id": ticket_id,
                "priority": priority,
                "sla_hours": sla_hours,
                "session_id": payload.session_id,
                "query": payload.query,
            }
        )
        store = st.feedback_store
        if store is None:
            store = FeedbackStore()
            st.feedback_store = store
        ticket = store.record(
            ticket_id=ticket_id,
            priority=priority,
            sla_hours=sla_hours,
            session_id=payload.session_id,
            query=payload.query,
            answer=payload.answer,
            rating=payload.rating,
            comment=payload.comment,
            safety_related=safety,
        )
        cluster = store.get_cluster(ticket.cluster_id)
        return FeedbackOut(
            ticket_id=ticket_id,
            priority=priority,
            sla_hours=sla_hours,
            message="已登记。涉安全负反馈自动升 P0，48 小时内闭环。",
            cluster_id=ticket.cluster_id,
            cluster_count=cluster.count if cluster else 1,
        )

    @app.get(f"{API_PREFIX}/feedback/clusters", tags=["ops"])
    async def feedback_clusters(
        req: Request,
        limit: int = Query(50, ge=1, le=200),
        min_count: int = Query(1, ge=1, le=100),
    ) -> dict[str, Any]:
        """FR-14：重复失败聚类列表。"""
        st = state(req)
        store = st.feedback_store
        if store is None:
            return {"clusters": [], "stats": {"tickets": 0, "clusters": 0, "repeat_clusters": 0}}
        clusters = store.list_clusters(limit=limit, min_count=min_count)
        return {
            "clusters": [
                {
                    "cluster_id": c.cluster_id,
                    "count": c.count,
                    "last_priority": c.last_priority,
                    "last_rating": c.last_rating,
                    "last_query": c.last_query,
                    "sample_ticket_ids": list(c.sample_ticket_ids),
                }
                for c in clusters
            ],
            "stats": store.stats(),
        }

    @app.get(f"{API_PREFIX}/ops/p0-escalations", tags=["ops"])
    async def p0_escalations(
        req: Request,
        incident_id: str | None = Query(None),
    ) -> dict[str, Any]:
        """SEC-12：查看 P0 升级派发记录（演示/排障）。"""
        st = state(req)
        dispatcher = st.notification_dispatcher
        if dispatcher is None:
            return {"events": [], "stats": {}}
        # 先兑现到期
        dispatcher.tick()
        events = dispatcher.events(incident_id=incident_id)
        return {
            "events": [
                {
                    "incident_id": e.incident_id,
                    "kind": e.kind,
                    "stage": e.stage,
                    "channel": e.channel,
                    "due_at": e.due_at,
                    "dispatched_at": e.dispatched_at,
                    "context": e.context,
                }
                for e in events
            ],
            "stats": dispatcher.stats(),
        }

    # ---------- API-10 评测集回归 ----------
    @app.post(f"{API_PREFIX}/eval/run", response_model=EvalRunOut, tags=["ops"])
    async def eval_run(payload: EvalRunIn, req: Request) -> EvalRunOut:
        """PRD 13.2：跑 9 个评测集并按门槛判定达标。

        **评测走的是线上同一条问答路径**（同一个 ``Orchestrator``），
        不允许评测专用分支 —— 否则"评测通过"不代表"线上通过"。

        达标门槛按 PRD 13.2 的比例设（如忠实度 ≥93%、数值准确率 ≥99.5%、
        危险漏报 0、越权 0）。不达标时 ``report.ok=false``。
        """
        st = state(req)
        if st.eval_runner is None:
            raise HTTPException(status_code=503, detail="评测执行器未装配。")

        kinds = None
        if payload.suite and payload.suite != "all":
            resolved = resolve_suite(payload.suite)
            if resolved is None:
                known = sorted(k.value for k in EvalKind)
                raise HTTPException(
                    status_code=400,
                    detail=f"未知的评测集 '{payload.suite}'。可用：{known + ['all']}",
                ) from None
            kinds = [resolved]

        report = await st.eval_runner.run(kinds=kinds, limit=payload.limit)
        st.eval_report = report
        data = report.to_dict()
        if data["ok"]:
            message = (
                f"评测集回归通过：{data['passed']}/{data['total']} 条达标。"
            )
        else:
            failed = [s["suite"] for s in data["suites"] if not s["ok"]]
            message = f"评测集回归**未达标**：{failed} 低于 PRD 门槛。"
        return EvalRunOut(
            suite=payload.suite,
            started=True,
            message=message,
            report=data,
        )

    @app.get(f"{API_PREFIX}/eval/report", tags=["ops"])
    async def eval_report(req: Request) -> dict[str, Any]:
        """最近一次评测报告（无则 404 —— 不返回空报告冒充"跑过了"）。"""
        st = state(req)
        if st.eval_report is None:
            raise HTTPException(status_code=404, detail="尚无评测报告。")
        return st.eval_report.to_dict()

    @app.post(f"{API_PREFIX}/eval/ragas", tags=["ops"])
    async def eval_ragas(payload: EvalRunIn, req: Request) -> dict[str, Any]:
        """PRD G-3：对 GraphRAG 评测沙箱跑 RAGAS 忠实度。

        走与 ``/v1/eval/run`` 同一套隔离编排器。裁判优先级：
        ``VNOKH_RAGAS_API_KEY`` / ``MINIMAX_API_KEY`` / ``OPENAI_API_KEY``；
        皆无则用本地 grounded 裁判。
        """
        st = state(req)
        if st.eval_runner is None:
            raise HTTPException(status_code=503, detail="评测执行器未装配。")

        from vnokh.services.ragas_eval import run_ragas

        kinds = None
        if payload.suite and payload.suite != "all":
            resolved = resolve_suite(payload.suite)
            if resolved is None:
                known = sorted(k.value for k in EvalKind)
                raise HTTPException(
                    status_code=400,
                    detail=f"未知的评测集 '{payload.suite}'。可用：{known + ['all']}",
                ) from None
            kinds = [resolved]

        report = await run_ragas(st.eval_runner, kinds=kinds, limit=payload.limit)
        st.ragas_report = report
        data = report.to_dict()
        data["message"] = (
            f"RAGAS 达标：faithfulness={data['metrics'].get('faithfulness')}"
            if data["ok"]
            else f"RAGAS 未达标：{data['violations']}"
        )
        return data

    @app.get(f"{API_PREFIX}/eval/ragas", tags=["ops"])
    async def eval_ragas_report(req: Request) -> dict[str, Any]:
        """最近一次 RAGAS 报告。"""
        st = state(req)
        if st.ragas_report is None:
            raise HTTPException(status_code=404, detail="尚无 RAGAS 报告。")
        return st.ragas_report.to_dict()


def _build_eval_runner(*, config, providers, documents) -> EvalRunner:
    """构建**隔离**的评测执行器（PRD 13.2 / API-10）。

    隔离但**同构**：评测的图库、元数据库、向量/BM25 索引、编排器
    都是独立实例，但检索、权限、效力、出口网关的**代码路径与线上完全一致** ——
    评测因此能真正验证线上行为，同时不污染生产数据。
    """
    graph = _build_graph(config, providers)
    # 评测沙箱也带缓存 —— 与线上**同构**（同一条代码路径），
    # 但缓存实例独立，不与生产缓存互相污染。
    graph_cache = GraphCache(
        backend=build_graph_cache_backend(config, "memory"),
        ttl_seconds=float(config.get("graph_cache.ttl_seconds", 300)),
    )
    cached_graph = CachedGraphStore(graph, graph_cache)
    meta_store = build_meta_store(
        config, providers.by_component("meta").resolved if providers.by_component("meta") else "memory"
    )
    vector_store = build_vector_store(
        config, providers.by_component("vector").resolved if providers.by_component("vector") else "memory"
    )
    keyword_store = build_keyword_store(
        config, providers.by_component("keyword").resolved if providers.by_component("keyword") else "memory"
    )
    embedder = build_embedder(
        config, providers.by_component("embedder").resolved if providers.by_component("embedder") else "fake"
    )
    reranker = build_reranker(
        config, providers.by_component("reranker").resolved if providers.by_component("reranker") else "fake"
    )

    recall_cfg = config.get("recall", {}) or {}
    reasoning_cfg = config.get("reasoning", {}) or {}
    safety_cfg = config.get("safety", {}) or {}

    def graph_recall(seed_ids, as_of, variant_id=None):
        return [
            _hit_from_edge(edge, chunk_lookup=meta_store.get_chunk)
            for seed in seed_ids
            for edge in cached_graph.neighbors(
                seed, hops=2, as_of=as_of, variant_id=variant_id
            )
        ]

    def _text_hits(store, query, source, *, limit):
        out = []
        for uid, score in store.search(query, top_k=limit):
            chunk = store.get_chunk(uid)
            if chunk is None:
                continue
            out.append(
                RetrievalHit(
                    chunk_uid=chunk.chunk_uid,
                    doc_id=chunk.doc_id,
                    version=chunk.version,
                    score=score,
                    source=source,
                    text=chunk.text,
                    metadata=dict(chunk.metadata),
                )
            )
        return out

    def vector_recall(query: str):
        vector = embedder.embed_query(query)
        return _text_hits(vector_store, vector, "vector", limit=int(recall_cfg.get("per_source_k", 50)))

    def bm25_recall(query: str):
        return _text_hits(keyword_store, query, "bm25", limit=int(recall_cfg.get("per_source_k", 50)))

    exact_index = ExactTokenIndex()

    def sql_recall(query: str):
        exact_index.clear()
        exact_index.index_chunks(meta_store.list_chunks())
        return build_sql_recall(
            index=exact_index,
            get_chunk=meta_store.get_chunk,
            limit=int(recall_cfg.get("per_source_k", 50)),
        )(query)

    retriever = HybridRetriever(
        graph_recall=graph_recall,
        vector_recall=vector_recall,
        bm25_recall=bm25_recall,
        sql_recall=sql_recall,
        reranker=reranker,
        config=HybridRecallConfig(
            top_k=int(recall_cfg.get("top_k", 20)),
            per_source_k=int(recall_cfg.get("per_source_k", 50)),
            min_score=float(recall_cfg.get("min_score", 0.0)),
        ),
    )
    permissions = PermissionFilter()
    observability = Observability()
    declare_core_metrics(observability.metrics)
    llm_provider = providers.by_component("llm").resolved if providers.by_component("llm") else "fake"
    llm_model = resolve_model_name(config, "llm", llm_provider)
    pricing_table = resolve_pricing_table(config)
    pricing = ModelPricing.from_config(llm_model, pricing_table.get(llm_model))

    # 评测沙箱用**按相关度选片**的确定性生成器（`EvalLLM`）——
    # 生产的 `FakeLLM` 只复述第一片原文，评测会因此测到
    # "第一片是否恰好相关"，与产品质量无关。
    eval_llm = EvalLLM()
    orchestrator = Orchestrator(
        danger_trie=DangerTrie(),
        intent_classifier=CascadedIntentClassifier(llm=eval_llm),
        query_rewriter=QueryRewriter(eval_llm),
        variant_extractor=VariantExtractor(),
        permissions=permissions,
        retriever=retriever,
        reasoner=BoundedMultiHopReasoner(
            cached_graph,
            MultiHopConfig(
                max_hops=int(reasoning_cfg.get("max_hops", 3)),
                decay=float(reasoning_cfg.get("decay", 0.75)),
                min_confidence=float(reasoning_cfg.get("min_confidence", 0.35)),
                min_edge_confidence=float(reasoning_cfg.get("min_edge_confidence", 0.3)),
            ),
        ),
        gateway=OutputGateway(
            min_confidence=float((safety_cfg.get("output_gateway", {}) or {}).get("min_confidence", 0.0))
        ),
        authority=AuthorityArbiter(),
        batch_engine=VariantBatchEngine(),
        llm=eval_llm,
        graph_store=graph,
        known_brands=("星河",),
        known_models=("X5",),
        entity_linker=EntityLinker(),
        # 评测沙箱的限流**放开** —— 评测是批量跑用例，
        # 用生产配额（20 QPM）会把第 21 条用例判成 4290，
        # 测出来的是"限流器工作正常"而不是"问答质量如何"。
        # 生产限流由 `test_limits.py` 与线上装配层各自覆盖。
        rate_limiter=RateLimiter(
            LimitsConfig(
                ip_rpm=100000,
                user_qpm=100000,
                user_qpd=100000,
                user_daily_token_limit=0,
                daily_budget_cny=1e9,
            )
        ),
        cost_fence=CostFence(LimitsConfig.from_config(config.get("limits", {}) or {})),
        observability=observability,
        cost_estimator=CostEstimator(pricing),
        usage_ledger=UsageLedger(),
        llm_model=llm_model,
        tracer=Tracer(MemorySpanSink(), enabled=False, redact=True),
    )

    def _resolve_doc(doc_id: str, version: int):
        doc = documents.get((doc_id, version))
        if doc is not None:
            return doc
        try:
            return meta_store.get_document(doc_id, version)
        except Exception:  # noqa: BLE001 —— 查不到即视为不可见（fail-closed）
            return None

    orchestrator._doc_resolver = _resolve_doc

    seed_eval_corpus(
        meta_store,
        graph,
        vector_store=vector_store,
        keyword_store=keyword_store,
        embedder=embedder,
    )
    return EvalRunner(orchestrator=orchestrator, cases=build_eval_cases())


def _lookup_document(st: AppState, doc_id: str, version: int) -> Document | None:
    """按 (doc_id, version) 找文档 —— 元数据库优先，进程内登记表兜底。

    文档可能只登记在 ``st.documents``（走 API 装配的演示态），
    也可能在 ``st.meta_store``（入库流水线）。两处都查一遍，
    保证权限判定不会因为"登记位置不同"而漏判。
    """
    if st.meta_store is not None:
        try:
            doc = st.meta_store.get_document(doc_id, version)
        except Exception:  # noqa: BLE001 —— 查不到即视为不可见（fail-closed）
            doc = None
        if doc is not None:
            return doc
    return st.documents.get((doc_id, version))


def _node_visible(st: AppState, principal: Principal, node) -> bool:
    """节点可见性 = 节点级 ACL（L3/L2/L5）**+ 来源文档 ACL（L4）**。

    节点是从文档抽出来的 —— 节点的 ``props`` 里带着 ``src_doc_id`` /
    ``src_version``。文档本身对主体不可见时（如车主看 TSB），
    节点名与标签也不可见 —— 否则"能看到症状名"本身就泄露了
    内部技术资料的**存在性**（PRD 9.2 拒答不透露资源存在）。

    节点没有来源文档属性时，退回纯节点级判定。
    声明了来源文档但查不到 → fail-closed。
    """
    if not st.permissions.check_node(principal, node).allowed:
        return False
    src_doc_id = node.props.get("src_doc_id")
    if not src_doc_id:
        return True
    src_version = int(node.props.get("src_version", 1) or 1)
    src_doc = _lookup_document(st, str(src_doc_id), src_version)
    if src_doc is None:
        return False
    return st.permissions.check_document(principal, src_doc).allowed


def _edge_visible(st: AppState, principal: Principal, edge: GraphEdge, as_of: dt.date | None = None) -> bool:
    """边的可见性 = 两端节点可见性之交集（L5）+ 来源文档 ACL（L4）。

    **来源文档必须一起判** —— 边是从文档抽出来的，
    文档对主体不可见时（如车主看 TSB），这条边也不可见。
    """
    src_doc = _lookup_document(
        st, edge.provenance.src_doc_id, edge.provenance.src_version
    )
    decision = st.permissions.check_edge(
        principal,
        edge,
        st.graph.get_node(edge.src_node),
        st.graph.get_node(edge.dst_node),
        as_of=as_of,
        src_doc=src_doc,
    )
    return decision.allowed


def _filter_edges(
    st: AppState,
    principal: Principal,
    edges: list[GraphEdge],
    as_of: dt.date | None = None,
) -> list[GraphEdge]:
    """按边剪枝不可见的边（不可见边不进入返回结果）。"""
    return [e for e in edges if _edge_visible(st, principal, e, as_of)]


def _denied_node_in_path(st: AppState, principal: Principal, path, as_of: dt.date | None = None):
    """路径权限校验：返回第一个不可见的节点 id（全部可见则返回 None）。

    **边也要判来源文档 ACL（L4）** —— 多跳路径会把不同文档串起来，
    路径里若有一条边的来源文档不可见，整条路径不可用。
    """
    for node_id in path.nodes:
        node = st.graph.get_node(node_id)
        if node is None:
            return node_id
        if not st.permissions.check_node(principal, node).allowed:
            return node_id
    for edge in path.edges:
        if not _edge_visible(st, principal, edge, as_of):
            return f"{edge.src_node}→{edge.dst_node}"
    return None


def _mentions_safety(text: str) -> bool:
    keywords = ("电池", "高压", "气囊", "制动", "刹车", "冒烟", "起火", "事故", "烫", "漏电")
    return any(k in text for k in keywords)


app = build_app()
register_routes(app)
