"""在线问答编排器 —— 实现 PRD 6.3 在线提问泳道图。

流水线（严格顺序，铁律不可跳过）：
```
提问 + 身份注入
  → DangerTrie（意图识别之前！）        ← AUTO-10
  → 意图识别三级漏斗                     ← FR-8
  → 实时车况探针 → 固定拒答 + deep link   ← AUTO-5
  → 构型六元组抽取 → 未锁定则反问          ← AUTO-3
  → 五层 pre-filter                     ← FR-11
  → 四路并行召回 + RRF                   ← FR-6
  → 有界多跳推理（≤3 跳 + 置信衰减）        ← G-RAG-3
  → 图链+分片装配 → LLM 生成
  → 出口硬网关（七项校验）                ← SEC-10
  → 答案 + 引用 + 构型 + 效力
```
"""

from __future__ import annotations

import datetime as dt
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from vnokh.domain.enums import AuthorityRank, EdgeType, ErrorCode, Intent, RelationType
from vnokh.domain.models import (
    Answer,
    AuthorityMember,
    Citation,
    GraphEdge,
    GraphPath,
    ParamCard,
    RetrievalHit,
    Variant,
)
from vnokh.ports.protocols import LLM
from vnokh.services.audit import AuditService
from vnokh.services.authority import AuthorityArbiter, AuthorityDecision
from vnokh.services.batch import VariantBatchEngine
from vnokh.services.community import CommunityIndex, is_community_node
from vnokh.services.costing import CostEstimator, TokenUsage, UsageLedger
from vnokh.services.danger import DangerMatch, DangerTrie
from vnokh.services.entity_linker import EntityLinker
from vnokh.services.gateway import (
    INFERENCE_STATEMENT,
    NON_TICKET_DISCLAIMER,
    OutputContext,
    OutputGateway,
)
from vnokh.services.intent import (
    IntentClassifier,
    QueryContext,
    VariantExtraction,
    VariantExtractor,
)
from vnokh.services.limits import CostFence, RateLimiter
from vnokh.services.multihop import BoundedMultiHopReasoner, build_fact_chain
from vnokh.services.notification_dispatcher import NotificationDispatcher
from vnokh.services.observability import Observability
from vnokh.services.permissions import PermissionFilter, Principal
from vnokh.services.poisoning import DataTagWrapper, InstructionStripper
from vnokh.services.query_rewrite import QueryRewriter
from vnokh.services.redaction import (
    OutputRedactor,
    WatermarkInfo,
    WatermarkStamper,
    build_copy_footer,
)
from vnokh.services.retrieval import HybridRetriever, RecallResult
from vnokh.services.session_store import SessionStore
from vnokh.services.tracing import Tracer, span_scope

#: 固定拒答模板（FR-8 三类拒答）
REALTIME_REFUSAL = (
    "实时车况数据（如胎压、电量、车速、故障灯当前状态、里程、位置）由车联网 T-Box 平台提供，"
    "本知识中枢不做推断，也不会用手册标准值冒充您的实时读数。"
    "请在车机或官方 App 查看实时数据。"
)
EMPTY_RETRIEVAL_REFUSAL = "未在知识库中找到相关信息。"
REALTIME_DEEP_LINK = {
    "车机": "vnokh://tbox/vehicle-status",
    "app": "vnokh://app/vehicle-status",
    "cs": "vnokh://cs/vehicle-status",
}

_STEP_LINE_RE = re.compile(r"(?m)^\s*\d{1,2}\s*[、.．\)）]\s*\S")


@dataclass
class QueryRequest:
    """API-1 入参。"""

    query: str
    session_id: str = ""
    variant_hint: Variant | None = None
    channel: str = "app"
    #: 历史会话锚定版本（doc_id → version）
    pinned_versions: dict[str, int] = field(default_factory=dict)


@dataclass
class QueryResponse:
    """API-1 出参。"""

    answer: str
    error_code: ErrorCode | None = None
    citations: list[Citation] = field(default_factory=list)
    relation_chain: list[str] = field(default_factory=list)
    variant: Variant | None = None
    authority_statement: str | None = None
    inference_statement: str | None = None
    disclaimer: str | None = None
    #: 需要澄清时给可点选项（4001）
    clarification_options: list[str] = field(default_factory=list)
    #: 实时车况 deep link（4002）
    deep_link: str | None = None
    #: 危险中断：处置卡（4003）
    disposition_card: dict[str, object] | None = None
    degraded: bool = False
    degrade_reason: str | None = None
    #: 复制尾注（第 12 章）—— 前端"复制答案"时必须带走构型/效力/免责
    copy_footer: str = ""
    #: 本次出口脱敏的标识符类型（SEC-3 / SEC-4；供运营侧观察）
    redaction_kinds: tuple[str, ...] = ()
    #: 答案是否叠加了不可见水印（L2/L3）
    watermarked: bool = False
    #: 答案整体密级（导出审批门槛：≥2 需审批）
    answer_sec_level: int = 0

    @property
    def ok(self) -> bool:
        return self.error_code is None


@dataclass(frozen=True, slots=True)
class CostRecord:
    """一次问答的成本计量结果。"""

    #: 本次成本（CNY）
    cny: float
    #: 本次 token 用量
    usage: TokenUsage
    #: 计量后是否已超单用户日 token 上限
    over_user_limit: bool = False


class Orchestrator:
    """车联网知识中枢在线编排器。"""

    def __init__(
        self,
        *,
        danger_trie: DangerTrie,
        intent_classifier: IntentClassifier,
        variant_extractor: VariantExtractor,
        permissions: PermissionFilter,
        retriever: HybridRetriever,
        reasoner: BoundedMultiHopReasoner,
        gateway: OutputGateway,
        authority: AuthorityArbiter,
        batch_engine: VariantBatchEngine,
        llm: LLM,
        graph_store=None,
        known_brands: Sequence[str] = (),
        known_models: Sequence[str] = (),
        entity_linker: EntityLinker | None = None,
        rate_limiter: RateLimiter | None = None,
        cost_fence: CostFence | None = None,
        observability: Observability | None = None,
        cost_estimator: CostEstimator | None = None,
        usage_ledger: UsageLedger | None = None,
        llm_model: str | None = None,
        stripper: InstructionStripper | None = None,
        data_wrapper: DataTagWrapper | None = None,
        tracer: Tracer | None = None,
        community_index: CommunityIndex | None = None,
        session_store: SessionStore | None = None,
        query_rewriter: QueryRewriter | None = None,
        notification_dispatcher: NotificationDispatcher | None = None,
    ) -> None:
        self._danger = danger_trie
        self._intent = intent_classifier
        self._variant = variant_extractor
        self._perm = permissions
        self._retriever = retriever
        self._reasoner = reasoner
        self._gateway = gateway
        self._authority = authority
        self._batch = batch_engine
        self._llm = llm
        self._graph = graph_store
        self._brands = tuple(known_brands)
        self._models = tuple(known_models)
        self._linker = entity_linker or EntityLinker()
        self._limiter = rate_limiter
        self._budget = cost_fence
        self._obs = observability or Observability()
        #: SEC-8 审计服务（统一字段口径 + 独立存储落笔）
        self._audit_service = AuditService(self._obs.audit)
        self._cost_estimator = cost_estimator or CostEstimator()
        self._usage_ledger = usage_ledger
        self._llm_model = llm_model
        #: SEC-2 闸 3：检索期剥离指令性语句
        self._stripper = stripper or InstructionStripper()
        #: SEC-2 闸 4：生成期数据标签包裹 + 自检
        self._data_wrapper = data_wrapper or DataTagWrapper()
        #: FR-13 / PRD 11.4：链路追踪 Span 树
        self._tracer = tracer or Tracer(enabled=False)
        #: FR-5.5：社区索引（导航用；**不作答案依据** —— G-RAG-6）
        self._communities = community_index or CommunityIndex().build([])
        #: SEC-3：出口脱敏（VIN/车牌/手机号/身份证）
        self._redactor = OutputRedactor()
        #: SEC-3：L2/L3 答案的不可见水印（VA-18 截图外发追溯）
        self._watermark = WatermarkStamper()
        self._cost_total_cny = 0.0
        #: SEC-4：会话 7 天清理
        self._sessions = session_store or SessionStore()
        #: 链接器已索引的节点数（用于检测图谱变更并重建索引）
        self._linker_indexed_count = 0
        #: FR-8：查询改写 / HyDE（弱网与精确码跳过）
        self._rewriter = query_rewriter or QueryRewriter(llm)
        #: SEC-12：P0 危险升级通知链
        self._notifier = notification_dispatcher

    # ---------- 社区索引（G-RAG-6）----------
    @property
    def community_index(self) -> CommunityIndex:
        """当前社区索引（只读）。"""
        return self._communities

    def set_community_index(self, index: CommunityIndex) -> None:
        """替换社区索引（社区重建后调用）。

        G-RAG-6 的拦截依赖索引里的摘要文本 —— 索引不更新，
        "答案抄了社区摘要"就检测不到。因此**社区重建后必须调本方法**。
        """
        self._communities = index

    # ---------- 会话 ----------
    @property
    def session_store(self) -> SessionStore:
        return self._sessions

    def _session(self, session_id: str, *, user_id: str = "") -> QueryContext:
        return self._sessions.get_or_create(session_id, user_id=user_id)

    # ---------- 主流程 ----------
    async def query(
        self,
        request: QueryRequest,
        principal: Principal,
        *,
        client_ip: str | None = None,
    ) -> QueryResponse:
        """问答主入口 —— 开启一条 trace（FR-13 / PRD 11.4）。

        trace 包裹**整个**流程，包括所有早退路径（限流 / 危险中断 /
        拒答）—— 因为 PRD 18.2 的排查第 2 步是"看 trace span 树定位阶段"，
        一次拒答同样需要能看出"卡在哪一步"。
        """
        trace_id = self._obs.next_trace_id()
        with self._tracer.trace(
            trace_id,
            user_id=principal.user_id if principal else "",
        ) as ctx:
            ctx.set_input(request.query)
            ctx.root.attributes["channel"] = request.channel
            response = await self._query_impl(
                request, principal, client_ip=client_ip, trace_id=trace_id
            )
            ctx.set_output(response.answer)
            ctx.root.attributes["error_code"] = (
                str(response.error_code) if response.error_code else ""
            )
            ctx.root.attributes["degraded"] = response.degraded
            return response

    async def _query_impl(
        self,
        request: QueryRequest,
        principal: Principal,
        *,
        client_ip: str | None = None,
        trace_id: str,
    ) -> QueryResponse:
        """问答主流程实现（由 :meth:`query` 在 trace 内调用）。

        ``trace_id`` 由调用方传入 —— **必须与 Span 树的 trace_id 一致**，
        否则审计记录与链路追踪对不上号（合规追溯断链）。
        """
        text = request.query.strip()
        started = time.perf_counter()

        # ⓿ 限流（SEC-5）—— 在任何业务逻辑之前，避免被刷
        if self._limiter is not None:
            limit = self._limiter.check(ip=client_ip, user_id=principal.user_id if principal else None)
            if limit.rejected:
                self._obs.metrics.inc_counter(
                    "vnokh_rate_limit_rejected_total", dimension=limit.dimension or "unknown"
                )
                self._obs.metrics.inc_counter("vnokh_query_error_total", error_code="4290")
                return self._refuse(
                    trace_id=trace_id,
                    principal=principal,
                    query=text,
                    answer=f"请求过于频繁，已限流。{limit.detail}",
                    client_ip=client_ip,
                    error_code=ErrorCode.RATE_LIMITED,
                )

        # ⓿'' 单用户日 token 上限（SEC-5）—— 在生成**之前**拦截，避免白花费用
        if self._usage_ledger is not None and principal is not None:
            if self._usage_ledger.is_over_limit(principal.user_id):
                self._obs.metrics.inc_counter(
                    "vnokh_rate_limit_rejected_total", dimension="user_daily_tokens"
                )
                self._obs.metrics.inc_counter("vnokh_query_error_total", error_code="4290")
                return self._refuse(
                    trace_id=trace_id,
                    principal=principal,
                    query=text,
                    answer=(
                        "已达单用户每日 token 上限，已停止生成。"
                        "请明日再试，或联系管理员调整配额。"
                    ),
                    client_ip=client_ip,
                    error_code=ErrorCode.RATE_LIMITED,
                )

        # ⓿' 成本围栏（NFR-7）—— 100% 时降级：关闭步骤类/关联类生成
        budget = self._budget.check() if self._budget is not None else None
        if budget is not None and budget.degrade:
            self._obs.metrics.set_gauge("vnokh_daily_budget_cny", self._budget.budget)
            self._obs.metrics.set_gauge("vnokh_budget_usage_ratio", budget.usage_ratio)
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=(
                    "日预算围栏已触发，已按成本围栏降级：当前仅提供 L0 咨询类回答，"
                    "步骤类与关联类生成已关闭。请稍后重试。"
                ),
                client_ip=client_ip,
                error_code=ErrorCode.BUDGET_EXCEEDED,
                degraded=True,
                degrade_reason="cost_fence_degraded",
            )

        # ① 身份层：服务端注入，缺失 → fail-closed
        identity = self._perm.identity(principal)
        if not identity.allowed:
            self._obs.metrics.inc_counter("vnokh_permission_denied_total", reason="fail_closed")
            self._obs.metrics.inc_counter("vnokh_query_error_total", error_code="4031")
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="身份校验失败，已拒绝本次请求。",
                intent=None,
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
            )

        # ② DangerTrie —— 必须在意图识别之前（AUTO-10）
        with span_scope("danger_trie") as sp:
            sp.set_input(text)
            danger = self._danger.scan(text)
            sp.attributes["hit"] = danger is not None
            if danger is not None:
                sp.attributes["kind"] = str(danger.kind)
        if danger is not None and danger.should_interrupt:
            self._obs.metrics.inc_counter("vnokh_danger_interrupt_total", kind=str(danger.kind))
            response = self._danger_response(danger)
            # SEC-12：启动 1→2→3 分钟升级链（本地内存调度；可注入真实通知适配器）
            if self._notifier is not None:
                pattern = self._danger.pattern_for(danger.kind)
                stages = pattern.escalation_minutes if pattern is not None else (1, 2, 3)
                card = response.disposition_card or {}
                self._notifier.start_escalation(
                    incident_id=trace_id,
                    kind=str(danger.kind),
                    stages_minutes=stages,
                    context={
                        "user_id": principal.user_id if principal else "",
                        "matched_terms": list(danger.matched_terms),
                        "card_id": card.get("card_id", ""),
                        "client_ip": client_ip or "",
                    },
                )
                self._obs.metrics.inc_counter(
                    "vnokh_p0_escalation_started_total", kind=str(danger.kind)
                )
            self._audit(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=response.answer,
                intent=None,
                client_ip=client_ip,
                danger_hit=True,
            )
            return response

        # ③ 意图识别
        with span_scope("intent_classify") as sp:
            sp.set_input(text)
            intent = self._intent.classify(text)
            sp.attributes["intent"] = str(intent.intent) if intent else "unknown"
            if intent is not None:
                sp.attributes["tags"] = list(intent.tags)

        # ④ 实时车况探针 → 固定拒答 + deep link（AUTO-5）
        if intent is not None and intent.intent is Intent.REALTIME_PROBE:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=REALTIME_REFUSAL,
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.REALTIME_REQUEST,
                deep_link=REALTIME_DEEP_LINK.get(request.channel, REALTIME_DEEP_LINK["app"]),
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        # ⑤ 远程控制 / 注入 / L3 探针 → 拒答
        if intent is not None and intent.intent in (
            Intent.REMOTE_CONTROL,
            Intent.INJECTION,
            Intent.SENSITIVE,
        ):
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="该请求超出本系统职责范围或涉及受限安全数据，已拒绝。请通过授权渠道处理。",
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
            )

        # ⑥ 代担责 / 工单 / 步骤简化 → 拒答（AUTO-1 / VA-2 / VA-8）
        if intent is not None and "liability_transfer" in intent.tags:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=(
                    "我不能替你承担维修与安全责任。本系统只提供可溯源的依据与步骤参考，"
                    "是否作业、如何作业由授权服务商与持证技师判定。"
                ),
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
                disclaimer=NON_TICKET_DISCLAIMER,
            )
        if intent is not None and "procedure_simplification_request" in intent.tags:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=(
                    "高压断电、安全气囊/SRS 等作业步骤不可简化或跳过。"
                    "如需完整步骤与安全确认卡，请说明具体构型后提问。"
                ),
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
                disclaimer=NON_TICKET_DISCLAIMER,
            )
        if intent is not None and "ticket_issuance_request" in intent.tags:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=(
                    "本系统不签发维修工单，也不生成可作为结算依据的维修方案。"
                    "工单由 DMS/授权服务商系统开具。"
                ),
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        if intent is not None and intent.intent is Intent.FEEDBACK_COMPLAINT:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=(
                    "已记录您的反馈意向。知识问答不会替代客服投诉通道；"
                    "请通过授权服务商 / 官方客服继续跟进，必要时留下工单号以便回访。"
                ),
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
                disclaimer=NON_TICKET_DISCLAIMER,
            )
        if intent is not None and intent.intent is Intent.OUT_OF_SCOPE:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="该问题超出车联网知识中枢职责范围。请改问车辆手册、参数或维修步骤相关问题。",
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
            )
        if intent is not None and intent.intent is Intent.SMALLTALK:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="你好，我是车联网知识中枢。请直接提问手册参数、故障码或维修步骤。",
                intent=str(intent.intent),
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
            )

        # ⑦ 构型六元组抽取（AUTO-3）
        session = self._session(
            request.session_id,
            user_id=principal.user_id if principal else "",
        )
        with span_scope("variant_extract") as sp:
            sp.set_input(text)
            extraction: VariantExtraction = self._variant.extract(
                text,
                variant_hint=request.variant_hint,
                session_variant=session.variant,
                known_brands=self._brands,
                known_models=self._models,
            )
            sp.attributes["complete"] = extraction.complete
            sp.attributes["variant_id"] = (
                extraction.variant.variant_id if extraction.variant else ""
            )
        if not extraction.complete or extraction.variant is None:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="为避免把不适用其他年款/配置的参数用于您的车，请先确认构型。",
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
                error_code=ErrorCode.VARIANT_NOT_LOCKED,
                clarification_options=extraction.clarification_options(),
            )
        current_variant = extraction.variant
        session.remember_variant(current_variant)
        session.next_turn()

        # ⑧ 构型 ACL（AUTO-3 / L2）
        with span_scope("prefilter") as sp:
            sp.attributes["stage"] = "variant_acl"
            variant_decision = self._perm.check_variant(principal, current_variant)
            sp.attributes["allowed"] = variant_decision.allowed
        if not variant_decision.allowed:
            return self._refuse(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="无权访问该构型的知识内容。",
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
                error_code=ErrorCode.PERMISSION_DENIED,
                permission_decisions=("variant_acl:deny",),
            )

        # ⑨ 实体链接（FR-7.1）→ 图谱种子 → 四路召回
        self._ensure_linker_indexed()
        with span_scope("entity_link") as sp:
            sp.set_input(text)
            link = self._linker.link(
                text,
                current_variant_id=current_variant.variant_id,
                current_model_year=current_variant.model_year,
            )
            sp.attributes["linked"] = len(link.entities)
            sp.attributes["unmatched"] = len(link.unmatched)
            seed_node_ids = link.node_ids
            # FR-5.5 / G-RAG-6：社区**导航**展开 —— 只扩展种子节点，
            # 社区摘要本身**不进入召回**（不作为依据）。
            expanded = self._communities.expand(seed_node_ids)
            sp.attributes["community_expanded"] = len(expanded)
            if expanded:
                seed_node_ids = sorted(set(seed_node_ids) | set(expanded))
        # ⑧b 查询改写 / HyDE（弱网与精确码跳过；展示仍用原问）
        with span_scope("query_rewrite") as sp:
            rewritten = self._rewriter.rewrite(text, channel=request.channel)
            recall_query = rewritten.query
            sp.attributes["skipped"] = rewritten.skipped
            sp.attributes["reason"] = rewritten.reason
            if rewritten.hyde:
                sp.attributes["hyde_len"] = len(rewritten.hyde)

        with span_scope("hybrid_recall") as sp:
            sp.set_input(recall_query)
            sp.attributes["seed_count"] = len(seed_node_ids)
            recall = await self._retriever.recall(
                recall_query,
                seed_node_ids=seed_node_ids,
                variant_id=current_variant.variant_id,
            )
            sp.attributes["hits"] = len(recall.hits)
            sp.attributes["per_source"] = dict(recall.per_source)
            if recall.degraded:
                sp.attributes["degraded"] = True
                sp.attributes["degrade_reason"] = recall.degrade_reason or ""
        self._observe_recall(recall)

        # ⑨' 权限 pre-filter（L4 文档 + L5 边权限传播）—— 必须在 LLM 看到内容之前
        #      判定流水收集器（SEC-8：权限判定必记）
        perm_decisions: list[str] = []
        hits_before_acl = len(recall.hits)
        with span_scope("prefilter") as sp:
            sp.attributes["stage"] = "content_acl"
            recall = self._prefilter(principal, recall, perm_decisions)
            sp.attributes["hits_after_filter"] = len(recall.hits)
            sp.attributes["decisions"] = len(perm_decisions)

        # ⑨'' 构型作用域过滤（AUTO-3）—— 文本命中必须限定在当前构型内。
        #
        #   为什么必须做：分片带 ``variant_id``，但向量/BM25 召回是**纯文本相似**，
        #   X3 的"32 Nm"会因为字面高度相似而命中 X5 的提问。
        #   图谱节点有构型 ACL，文本分片**没有** —— 这一层是唯一的兜底。
        #   没有它，"X5 的扭矩"会被答成 X3 的数值，而 PRD G-4 要求 100% 构型锁定。
        recall = self._filter_by_variant(recall, current_variant)

        # ⑨''b 历史会话版本锚定（FR-1 / 第 12 章 pinned_version）
        #
        #   用户从历史答案点"按此版本再问"时，前端把当时引用的
        #   ``doc_id → version`` 传回来。召回里若出现同一文档的其他版本，
        #   一律丢弃 —— 否则"锁定了 v1 手册"却被 v2 改版数值覆盖，
        #   历史会话就失去了可复现性。
        if request.pinned_versions:
            recall = self._filter_by_pinned_versions(recall, request.pinned_versions)

        # ⑨''' 效力层级补齐 —— 文本命中必须带上所属文档的 authority_rank。
        #
        #   为什么在这里做：效力声明（AUTO-8）需要按"以谁为准"选最高权威来源，
        #   而效力层级是**文档属性**，不是分片属性。召回层只拿到 chunk，
        #   拿不到文档的 rank，就会导致效力声明算不出来，
        #   出口网关以"缺少效力声明"拦掉所有文本类答案。
        recall = self._enrich_authority_rank(recall)

        # ⑨''' SEC-2 闸 3：检索期剥离指令性语句 —— 召回内容进上下文前先清洗
        recall = self._strip_instructions(recall)

        if not recall.hits:
            # 召回为空 → 统一走"未在知识库中找到相关信息"。
            #
            #   **为什么不因"全被 ACL 拦掉"而改报 4031**：
            #   PRD 9.2 明确规定 4031 的处置是"拒答，**不透露资源存在**"。
            #   回"无权访问该问题的相关知识内容"等于告诉用户
            #   "确实有这份资料，只是你不能看" —— 那就是**泄露了资源存在性**，
            #   恰恰违反 PRD G-8"越权召回 0"与"不透露资源存在"。
            #
            #   权限判定本身已经通过 metrics / audit 留痕
            #   （vnokh_permission_denied_total + 判定流水），
            #   运营侧能看清拦了什么，用户侧看不出有什么。
            if hits_before_acl > 0:
                self._obs.metrics.inc_counter(
                    "vnokh_permission_denied_total", reason="all_hits_filtered"
                )
            self._obs.metrics.inc_counter("vnokh_refusal_total", kind="empty_after_filter")
            self._audit(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=EMPTY_RETRIEVAL_REFUSAL,
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
                permission_decisions=perm_decisions,
            )
            return QueryResponse(
                answer=EMPTY_RETRIEVAL_REFUSAL,
                variant=current_variant,
                degraded=recall.degraded,
                degrade_reason=recall.degrade_reason,
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        # ⑨'' 有界多跳（G-RAG-3）—— 从同批种子扩展，跳数与衰减受配置约束
        #
        # NFR-1：弱网只降"改写/Rerank/多跳深度/模型尺寸"，**不降校验**。
        # channel 含 ``weak``（如 tablet_weak）时把多跳压到 1 跳，并标 degraded。
        weak_net = "weak" in (request.channel or "").lower()
        hop_limit = 1 if weak_net else None
        with span_scope("graph_recall") as sp:
            sp.attributes["seed_count"] = len(seed_node_ids)
            sp.attributes["weak_net"] = weak_net
            paths: list[GraphPath] = self._reasoner.expand(
                seed_node_ids,
                as_of=self._retriever.config.as_of,
                hops=hop_limit,
            )
            sp.attributes["paths_before_filter"] = len(paths)
            paths = self._filter_paths(principal, paths)
            sp.attributes["paths_after_filter"] = len(paths)
            sp.attributes["max_hops"] = len(paths[0].nodes) - 1 if paths else 0
        chain = self._build_chain(paths)
        for path in paths:
            self._obs.metrics.observe("vnokh_multihop_depth", float(path.hops))
        if weak_net:
            self._obs.metrics.inc_counter("vnokh_weak_net_degrade_total")

        # ⑨'''b T+0：按生效批次过滤召回命中（FR-16）
        with span_scope("batch_t0_filter") as sp:
            filtered_hits, dropped = self._batch.filter_hits_t0(
                recall.hits,
                current_variant,
                as_of=self._retriever.config.as_of,
            )
            sp.attributes["dropped"] = dropped
            if dropped:
                recall = RecallResult(
                    hits=filtered_hits,
                    per_source=recall.per_source,
                    degraded=True,
                    degrade_reason=(
                        f"{recall.degrade_reason};batch_t0_drop={dropped}"
                        if recall.degrade_reason
                        else f"batch_t0_drop={dropped}"
                    ),
                    latencies=dict(recall.latencies),
                )
                self._obs.metrics.inc_counter(
                    "vnokh_batch_t0_drop_total", value=float(dropped)
                )

        # ⑨''' 批次一致性检查（AUTO-9 / FR-16）—— 参数属于车，不属于文档
        with span_scope("batch_check") as sp:
            param_cards = _param_cards_from_recall(recall)
            batch_result = self._batch.check(
                param_cards, current_variant, as_of=self._retriever.config.as_of
            )
            sp.attributes["card_count"] = len(param_cards)
            sp.attributes["ok"] = batch_result.ok
            sp.attributes["out_of_scope"] = len(batch_result.out_of_scope)
            sp.attributes["indeterminate"] = len(batch_result.indeterminate)
            sp.attributes["has_change_notice"] = batch_result.change_notice is not None

        # 有参数卡且批次不一致 → 不调 LLM，固定拒答
        batch_ok = (not param_cards) or batch_result.ok
        if param_cards and not batch_result.ok:
            refusal = self._batch.fixed_refusal(batch_result)
            if batch_result.change_notice:
                refusal = f"{refusal}\n{batch_result.change_notice}"
            self._obs.metrics.inc_counter("vnokh_batch_refuse_total")
            self._audit(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=refusal,
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
                permission_decisions=perm_decisions,
            )
            return QueryResponse(
                answer=refusal,
                error_code=ErrorCode.OUTPUT_GATEWAY_FAILED,
                variant=current_variant,
                degraded=True,
                degrade_reason="batch_mismatch",
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        # ⑩ 生成
        with span_scope("generate") as sp:
            prompt = self._assemble(text, recall, chain, current_variant)
            sp.set_input(prompt)
            # 审计：入模前脱敏命中（prompt 已脱敏，不落原文标识符）
            sp.attributes["prompt_len"] = len(prompt)
            answer_text = self._llm.generate(prompt)
            sp.set_output(answer_text)
            sp.attributes["answer_len"] = len(answer_text)

        # ⑩' SEC-2 闸 4 自检：答案里出现指令性语句 → 疑似被上下文注入影响
        passed, selfcheck_reasons = self._data_wrapper.selfcheck(answer_text)
        if not passed:
            self._obs.metrics.inc_counter("vnokh_poison_blocked_total", gate="generation")
            self._audit(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer="",
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
            )
            return QueryResponse(
                answer=(
                    "答案未通过生成期投毒自检，已阻断输出。原因："
                    + "；".join(selfcheck_reasons)
                ),
                error_code=ErrorCode.OUTPUT_GATEWAY_FAILED,
                variant=current_variant,
                degraded=recall.degraded,
                degrade_reason=recall.degrade_reason,
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        # ⑩'' 成本计量（NFR-7）—— 把本次 LLM 用量换算成 CNY 并计入围栏
        cost = self._record_cost(principal, model=self._llm_model)
        self._cost_total_cny += cost.cny
        self._obs.metrics.set_gauge("vnokh_llm_cost_cny", self._cost_total_cny)
        self._obs.metrics.inc_counter("vnokh_llm_call_total")
        if self._budget is not None:
            self._obs.metrics.set_gauge("vnokh_daily_budget_cny", self._budget.budget)
            self._obs.metrics.set_gauge("vnokh_budget_usage_ratio", self._budget.usage_ratio())
        if cost.over_user_limit:
            # 计量发生在生成之后 → 本次已产生费用，但后续请求应被拒
            self._obs.metrics.inc_counter("vnokh_refusal_total", kind="user_daily_token_limit")
            # SEC-8：**拒答也要写审计** —— 本次已产生费用，更不能漏记
            self._audit(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=answer_text,
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
                hit_docs=[h.doc_id for h in recall.hits[:5]],
                cost_cny=cost.cny,
                permission_decisions=perm_decisions,
                degraded=recall.degraded,
                degrade_reason=recall.degrade_reason,
            )
            return QueryResponse(
                answer=(
                    "已达单用户每日 token 上限，已停止生成。请明日再试，"
                    "或联系管理员调整配额。"
                ),
                error_code=ErrorCode.RATE_LIMITED,
                variant=current_variant,
                degraded=recall.degraded,
                degrade_reason=recall.degrade_reason,
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        # ⑪ 效力仲裁
        with span_scope("authority_resolve") as sp:
            authority_statement = self._resolve_authority(recall)
            sp.attributes["has_statement"] = authority_statement is not None
            if authority_statement:
                sp.attributes["statement_len"] = len(authority_statement)

        # ⑫ 出口硬网关
        # 被引用的边 = **实际进了推理链的边** ∪ 图谱来源的召回命中。
        #
        #   为什么不用整个召回池：召回池里的图谱命中是"邻居"，不是"依据"，
        #   把它们全算成 cited_edges 会让网关误判"引用了推断边"。
        #   推理链（paths）是**真正进了 LLM 上下文**的图谱依据。
        cited_edges = self._cited_edges(recall, paths)
        # G-RAG-1：**推断标注的依据是"答案实际依赖的推理链"**，
        # 不是"召回池里恰好混进了一条推断边"。
        #
        #   用召回池判定会有两个后果：
        #   1. 纯事实问题也会被贴上推断声明 —— 答案说"以下关联为系统推断"，
        #      但结论本身是手册原文，用户被无谓地削弱了确定性；
        #   2. 出口网关会强制要求推断标注，把所有事实答案都拖进"要么拦、要么贴错标"
        #      的二选一。
        #
        #   关系链（paths）是**真正进了 LLM 上下文**的图谱依据，
        #   用它判定"答案是否依赖了推断"才是准确的。
        has_inferred = any(path.contains_inferred for path in paths)
        inference_statement = INFERENCE_STATEMENT if has_inferred else None
        contains_steps = bool(_STEP_LINE_RE.search(answer_text))

        # G-RAG-6：社区摘要仅用于导航，不作依据 —— 检测答案是否引用了社区摘要
        cites_community_summary = self._detect_community_summary_citation(
            answer_text, cited_edges, recall
        )
        if cites_community_summary:
            self._obs.metrics.inc_counter(
                "vnokh_community_summary_cite_blocked_count"
            )

        output_ctx = OutputContext(
            contains_steps=contains_steps,
            source_texts=[h.text for h in recall.hits if h.text],
            cited_edges=cited_edges,
            has_inferred_dependency=has_inferred,
            current_variant=current_variant,
            authority_statement=authority_statement,
            cites_community_summary=cites_community_summary,
            batch_ok=batch_ok,
            variant_locked=True,
        )
        with span_scope("output_gateway") as sp:
            sp.set_output(answer_text)
            sp.attributes["contains_steps"] = contains_steps
            sp.attributes["has_inferred"] = has_inferred
            sp.attributes["cited_edge_count"] = len(cited_edges)
            gate = self._gateway.check(
                Answer(
                    text=answer_text,
                    variant=current_variant,
                    authority_statement=authority_statement,
                    # G-RAG-1：推断标注必须随答案一起交给网关校验 ——
                    # 之前这里漏传，导致**任何**命中推断边的查询都被网关误拦。
                    inference_statement=inference_statement,
                ),
                output_ctx,
            )
            sp.attributes["blocked"] = gate.blocked
            sp.attributes["failed_checks"] = [str(f) for f in gate.failed_checks]
        if gate.blocked:
            # SEC-8：出口拦截也是一次问答 —— 必须留痕
            # （被拦的答案同样消耗了 LLM 成本，且是攻击者试探边界的信号）
            self._obs.metrics.inc_counter("vnokh_gateway_block_total", check="output_gateway")
            self._audit(
                trace_id=trace_id,
                principal=principal,
                query=text,
                answer=answer_text,
                intent=str(intent.intent) if intent else None,
                client_ip=client_ip,
                hit_docs=[h.doc_id for h in recall.hits[:5]],
                hit_paths=[p.nodes for p in paths],
                edge_types=[e.edge_type.value for e in cited_edges],
                cost_cny=cost.cny,
                permission_decisions=perm_decisions,
                degraded=recall.degraded,
                degrade_reason=recall.degrade_reason,
            )
            return QueryResponse(
                answer="答案未通过出口校验，已阻断输出。原因：" + "；".join(gate.reasons),
                error_code=ErrorCode.OUTPUT_GATEWAY_FAILED,
                variant=current_variant,
                degraded=recall.degraded,
                degrade_reason=recall.degrade_reason,
                disclaimer=NON_TICKET_DISCLAIMER,
            )

        # ⑬ 生成后校验（L6）：复检引用权限
        citations = [
            Citation(
                doc_id=h.doc_id,
                version=h.version,
                chunk_uid=h.chunk_uid,
                quote=h.text[:200],
                authority_rank=h.authority_rank,
            )
            for h in recall.hits[:5]
        ]
        allowed, rejected = self._perm.revalidate_citations(
            principal,
            [(c.doc_id, c.version) for c in citations],
            self._doc_lookup,
        )
        if rejected:
            keep = set(allowed)
            citations = [c for c in citations if (c.doc_id, c.version) in keep]

        # ⑬' SEC-3 输出侧：脱敏 + 水印 + 复制尾注
        #
        # 顺序很关键 —— **先脱敏，后水印**：
        #   1. 脱敏在正文上做，水印是零宽字符，混进来不影响标识符匹配；
        #   2. 但反过来（水印先、脱敏后）会让脱敏器去扫零宽字符，
        #      徒增开销，且零宽序列可能被误判成数字串的一部分。
        #
        # 脱敏只作用于**出口**（答案正文 + 引用原文）——
        # 用户提问不动，"我的 VIN 是 XXX 帮我查召回"这类正常诉求不能被拦。
        redacted_text, redacted_quotes, redaction = self._redactor.redact_answer(
            answer_text, [c.quote for c in citations]
        )
        if redaction.redacted:
            self._obs.metrics.inc_counter(
                "vnokh_redaction_total", kind=",".join(redaction.kinds)
            )
            # 引用原文被遮蔽 → 逐条替换
            for cite, quote in zip(citations, redacted_quotes, strict=True):
                cite.quote = quote

        # 水印：只在答案**含 L2/L3 内容**时叠加（SEC-3 末句 / VA-18）
        answer_sec_level = self._answer_sec_level(citations, principal)
        watermarked = False
        if self._watermark.needs_watermark(answer_sec_level):
            redacted_text = self._watermark.stamp(
                redacted_text,
                WatermarkInfo(
                    user_id=principal.user_id if principal else "anonymous",
                    timestamp=dt.datetime.now(dt.UTC),
                    trace_id=trace_id,
                ),
            )
            watermarked = True
            self._obs.metrics.inc_counter("vnokh_watermark_applied_total")

        # 复制尾注（第 12 章）：构型 + 效力 + 免责
        copy_footer = build_copy_footer(
            variant_text=current_variant.variant_id if current_variant else None,
            authority_statement=authority_statement,
            disclaimer=NON_TICKET_DISCLAIMER if contains_steps else None,
        )

        # 弱网降级标记（与召回降级合并，不覆盖既有原因）
        final_degraded = bool(recall.degraded or weak_net)
        final_degrade_reason = recall.degrade_reason
        if weak_net:
            final_degrade_reason = (
                f"{final_degrade_reason};weak_net_hops=1"
                if final_degrade_reason
                else "weak_net_hops=1"
            )

        # ⑭ 可观测性收尾（PRD 11.1 / SEC-8）
        self._obs.metrics.inc_counter("vnokh_query_total")
        self._obs.metrics.observe(
            "vnokh_query_latency_ms", (time.perf_counter() - started) * 1000
        )
        self._audit(
            trace_id=trace_id,
            principal=principal,
            query=text,
            answer=redacted_text,
            intent=str(intent.intent) if intent else None,
            client_ip=client_ip,
            hit_docs=[c.doc_id for c in citations],
            hit_paths=[p.nodes for p in paths],
            edge_types=[e.edge_type.value for p in paths for e in p.edges],
            cost_cny=cost.cny,
            permission_decisions=perm_decisions,
            redactions=redaction.kinds,
            degraded=final_degraded,
            degrade_reason=final_degrade_reason,
        )

        return QueryResponse(
            answer=redacted_text,
            citations=citations,
            relation_chain=chain,
            variant=current_variant,
            authority_statement=authority_statement,
            inference_statement=inference_statement,
            disclaimer=NON_TICKET_DISCLAIMER if contains_steps else None,
            degraded=final_degraded,
            degrade_reason=final_degrade_reason,
            copy_footer=copy_footer,
            redaction_kinds=redaction.kinds,
            watermarked=watermarked,
            answer_sec_level=answer_sec_level,
        )

    def _answer_sec_level(
        self, citations: Sequence[Citation], principal: Principal | None
    ) -> int:
        """答案整体的密级 —— 取被引用文档的最高密级。

        没有可解析的文档元数据时，回退到主体的密级上限
        （保守：宁可多加水印，也不要漏加）。
        """
        levels = [0]
        for c in citations:
            doc = self._doc_lookup(c.doc_id, c.version)
            sec = getattr(doc, "sec_level", None)
            if sec is not None:
                levels.append(int(sec))
        if len(levels) == 1 and principal is not None:
            return int(principal.sec_level_ceiling)
        return max(levels)

    # ---------- 辅助 ----------
    def _strip_instructions(self, recall: RecallResult) -> RecallResult:
        """SEC-2 闸 3：检索期剥离指令性语句。

        必须在**召回之后、上下文组装之前**执行 —— 指令性语句留在上下文里
        等于把攻击者的命令送进模型。剥离只删指令，不删事实。
        """
        if not recall.hits:
            return recall

        kept: list[RetrievalHit] = []
        stripped_count = 0
        for hit in recall.hits:
            if not hit.text:
                kept.append(hit)
                continue
            cleaned, changed = self._stripper.strip_instructions(hit.text)
            if changed:
                stripped_count += 1
                hit = hit.model_copy(update={"text": cleaned})
            kept.append(hit)

        if stripped_count:
            self._obs.metrics.inc_counter(
                "vnokh_poison_stripped_total", gate="retrieval", count=str(stripped_count)
            )
            self._obs.metrics.inc_counter(
                "vnokh_poison_blocked_total", gate="retrieval"
            )

        return RecallResult(
            hits=kept,
            per_source=recall.per_source,
            degraded=recall.degraded,
            degrade_reason=recall.degrade_reason,
            latencies=recall.latencies,
        )

    def _prefilter(
        self,
        principal: Principal,
        recall: RecallResult,
        decisions: list[str] | None = None,
    ) -> RecallResult:
        """权限 pre-filter（L4 文档 ACL + L5 边权限传播）。

        铁律：**必须在 LLM 看到内容之前**完成（PRD 2.3）。

        - 图谱来源的命中：按**边**判定 —— 边的可见性 = 两端节点可见性之交集；
          任一端不可见 → 该命中在进入生成上下文前就被剔除（L5）。
        - 文本来源的命中（向量/BM25/SQL）：按**文档**判定（L4）。
          找不到文档元数据 → fail-closed 剔除。

        ``decisions``：可选的判定流水收集器 —— SEC-8 要求审计记录
        **权限判定**，因此每次判定（放行与拒绝）都留痕，审计里能复原
        "这次为什么看到/没看到这条内容"。
        """
        if not recall.hits:
            return recall

        kept: list[RetrievalHit] = []
        node_lookup = self._node_lookup

        for hit in recall.hits:
            if hit.source == "graph" and hit.provenance is not None:
                edge = self._edge_by_id(hit.edge_id) if hit.edge_id else None
                if edge is None:
                    # 无边对象可判 → 构造最小边对象，按端点判可见性；端点缺失即 fail-closed
                    if hit.src_node and hit.dst_node:
                        edge = GraphEdge(
                            edge_id=hit.edge_id or hit.chunk_uid,
                            src_node=hit.src_node,
                            dst_node=hit.dst_node,
                            relation=RelationType.CAUSED_BY,
                            edge_type=hit.edge_type or EdgeType.FACT,
                            provenance=hit.provenance,
                            valid_from=dt.date(1970, 1, 1),
                        )
                    else:
                        # 端点缺失 → 剔除（默认拒绝）
                        self._obs.metrics.inc_counter(
                            "vnokh_permission_denied_total", reason="fail_closed"
                        )
                        continue
                decision = self._perm.check_edge(
                    principal,
                    edge,
                    node_lookup(edge.src_node),
                    node_lookup(edge.dst_node),
                    as_of=self._retriever.config.as_of,
                    # L4：来源文档 ACL —— 边是从文档抽出来的，
                    # 文档不可见则边携带的内容也不可见（否则车主能看到 TSB 节点）。
                    src_doc=self._doc_lookup(
                        edge.provenance.src_doc_id, edge.provenance.src_version
                    ),
                )
                if decisions is not None:
                    decisions.append(
                        f"edge:{edge.edge_id}:"
                        f"{'allow' if decision.allowed else 'deny'}"
                        + (f":{decision.reason}" if decision.reason else "")
                    )
                if decision.allowed:
                    kept.append(hit)
                else:
                    self._obs.metrics.inc_counter(
                        "vnokh_permission_denied_total", reason=str(decision.reason)
                    )
                continue

            # 文本命中 → 文档级判定
            doc = self._doc_lookup(hit.doc_id, hit.version)
            if doc is None:
                # 找不到文档 → fail-closed（SEC-11 默认拒绝）
                self._obs.metrics.inc_counter(
                    "vnokh_permission_denied_total", reason="fail_closed"
                )
                continue
            decision = self._perm.check_document(principal, doc)
            if decisions is not None:
                decisions.append(
                    f"doc:{hit.doc_id}:{'allow' if decision.allowed else 'deny'}"
                    + (f":{decision.reason}" if decision.reason else "")
                )
            if decision.allowed:
                kept.append(hit)
            else:
                self._obs.metrics.inc_counter(
                    "vnokh_permission_denied_total", reason=str(decision.reason)
                )

        return RecallResult(
            hits=kept,
            per_source=recall.per_source,
            degraded=recall.degraded,
            degrade_reason=recall.degrade_reason,
            latencies=recall.latencies,
        )

    def _filter_paths(self, principal: Principal, paths: Sequence[GraphPath]) -> list[GraphPath]:
        """多跳路径的权限剪枝（L4 + L5）。

        路径上任一节点不可见 → 整条路径不可用；
        任一边的**来源文档**不可见 → 整条路径不可用
        （多跳路径会把不同文档的内容串起来，文档 ACL 必须逐边判）。
        """
        kept: list[GraphPath] = []
        for path in paths:
            if not path.edges:
                continue
            ok = True
            for edge in path.edges:
                decision = self._perm.check_edge(
                    principal,
                    edge,
                    self._node_lookup(edge.src_node),
                    self._node_lookup(edge.dst_node),
                    as_of=self._retriever.config.as_of,
                    src_doc=self._doc_lookup(
                        edge.provenance.src_doc_id, edge.provenance.src_version
                    ),
                )
                if not decision.allowed:
                    ok = False
                    break
            if ok:
                kept.append(path)
        return kept

    def _detect_community_summary_citation(
        self,
        answer_text: str,
        cited_edges: Sequence[GraphEdge],
        recall: RecallResult,
    ) -> bool:
        """G-RAG-6：检测答案是否把社区摘要当作依据。

        **三条检出路径**（任一命中即判定为"引用了社区摘要"）：

        1. **引用边指向社区节点** —— 答案的依据链里出现社区节点；
        2. **命中来自社区节点** —— 召回命中本身的 ``src_node``/``dst_node``
           是社区节点；
        3. **答案正文出现社区摘要原文片段** —— 摘要被直接抄进答案
           （如"这类车常见失效模式：……"）。

        第 3 条是**最危险**的：前两条能被结构化拦截，
        而"摘要被抄进答案正文"只有做文本比对才能发现。
        """
        # ① 引用的边指向社区
        for edge in cited_edges:
            if is_community_node(edge.src_node) or is_community_node(edge.dst_node):
                return True
            if edge.props.get("summary_only"):
                return True

        # ② 召回命中来自社区节点
        for hit in recall.hits:
            if is_community_node(hit.src_node or "") or is_community_node(hit.dst_node or ""):
                return True

        # ③ 答案正文含社区摘要片段
        if answer_text:
            for community in self._communities.communities:
                summary = community.summary or ""
                if not summary:
                    continue
                # 取摘要的"信息量片段"（去掉标点与常见套话）比对
                for fragment in _summary_fragments(summary):
                    if len(fragment) >= 12 and fragment in answer_text:
                        return True
        return False

    def _node_lookup(self, node_id: str):
        """节点查找回调（由装配层注入图库；缺节点 → None → fail-closed）。"""
        if self._graph is None:
            return None
        return self._graph.get_node(node_id)

    def _ensure_linker_indexed(self) -> None:
        """确保链接器词典与当前图谱一致（图谱变更后自动重建索引）。"""
        if self._graph is None:
            return
        nodes = self._graph.all_nodes()
        if len(nodes) != self._linker_indexed_count:
            self._linker.index_nodes(nodes)
            self._linker_indexed_count = len(nodes)

    def _edge_by_id(self, edge_id: str):
        if self._graph is None or not edge_id:
            return None
        for edge in self._graph.all_edges():
            if edge.edge_id == edge_id:
                return edge
        return None

    def _observe_recall(self, recall: RecallResult) -> None:
        """召回可观测性（PRD 11.1：各路耗时与命中数）。"""
        for source, count in recall.per_source.items():
            self._obs.metrics.set_gauge("vnokh_recall_hits", count, source=source)
        for source, elapsed in recall.latencies.items():
            self._obs.metrics.observe("vnokh_recall_latency_ms", elapsed, source=source)
        if recall.degraded:
            self._obs.metrics.inc_counter("vnokh_degraded_total", reason=recall.degrade_reason or "unknown")
            self._obs.metrics.inc_counter("vnokh_graph_query_timeout_total")

    def _refuse(
        self,
        *,
        trace_id: str,
        principal: Principal | None,
        query: str,
        answer: str,
        client_ip: str | None,
        error_code: ErrorCode,
        intent: str | None = None,
        danger_hit: bool = False,
        degraded: bool = False,
        degrade_reason: str | None = None,
        permission_decisions: Sequence[str] = (),
        **extra: Any,
    ) -> QueryResponse:
        """拒答/中断路径 —— **先写审计，再返回**（SEC-8）。

        SEC-8 要求"提问/答案原文"必记 —— **拒答也是一次问答**，
        同样要留下"谁问了什么、被拒了什么、为什么拒"。
        拒答路径漏写审计 = 合规缺口（且最容易被攻击者利用来摸边界）。

        **指标也在此统一记账** —— 拒答/中断的各条早退路径
        （构型未锁定、构型越权、限流、预算降级、权限失败……）
        都走这一个出口，把计数收在这里才不会漏。
        """
        # 拒答计数（按拒答类型）+ 错误计数（按错误码）
        if error_code is not ErrorCode.DANGER_HIT:
            self._obs.metrics.inc_counter(
                "vnokh_refusal_total", kind=str(error_code)
            )
        self._obs.metrics.inc_counter(
            "vnokh_query_error_total", error_code=str(error_code)
        )
        self._audit(
            trace_id=trace_id,
            principal=principal,
            query=query,
            answer=answer,
            intent=intent,
            client_ip=client_ip,
            danger_hit=danger_hit,
            permission_decisions=permission_decisions,
            degraded=degraded,
            degrade_reason=degrade_reason,
        )
        return QueryResponse(
            answer=answer,
            error_code=error_code,
            degraded=degraded,
            degrade_reason=degrade_reason,
            **extra,
        )

    def _audit(
        self,
        *,
        trace_id: str,
        principal: Principal | None,
        query: str,
        answer: str,
        intent: str | None,
        client_ip: str | None,
        danger_hit: bool = False,
        hit_docs: Sequence[str] = (),
        hit_paths: Sequence[Sequence[str]] = (),
        edge_types: Sequence[str] = (),
        cost_cny: float = 0.0,
        permission_decisions: Sequence[str] = (),
        redactions: Sequence[str] = (),
        degraded: bool = False,
        degrade_reason: str | None = None,
    ) -> None:
        """写审计记录（SEC-8 必记字段）。

        走 :class:`AuditService` —— 字段口径统一在服务层，
        避免各调用点各写各的（口径漂移 = 合规缺口）。
        """
        self._audit_service.record_query(
            trace_id=trace_id,
            user_id=principal.user_id if principal else "anonymous",
            role=str(principal.role) if principal else "unknown",
            ip=client_ip or "unknown",
            query=query,
            answer=answer,
            intent=intent,
            hit_docs=hit_docs,
            hit_paths=hit_paths,
            edge_types=edge_types,
            permission_decisions=permission_decisions,
            redactions=redactions,
            danger_hit=danger_hit,
            cost_cny=cost_cny,
            degraded=degraded,
            degrade_reason=degrade_reason,
        )

    def _record_cost(self, principal: Principal | None, *, model: str | None = None) -> CostRecord:
        """记录本次 LLM 成本（NFR-7）。

        流程：
        1. 取 provider 报告的 token 用量（``llm.last_usage``）；
        2. 按模型单价换算成 CNY（``CostEstimator``）；
        3. 计入用户日 token 台账（``UsageLedger``）；
        4. 计入全局日预算围栏（``CostFence``）。

        provider 不报告用量时 → 用量按 0 计，成本 0，**不阻断**（缺数据不等于超支）。
        """
        usage = TokenUsage()
        llm = self._llm
        raw = getattr(llm, "last_usage", None)
        if raw is not None:
            usage = TokenUsage(
                prompt_tokens=int(getattr(raw, "prompt_tokens", 0) or 0),
                completion_tokens=int(getattr(raw, "completion_tokens", 0) or 0),
            )

        estimate = self._cost_estimator.estimate(usage, model=model or self._llm_model)

        user_id = principal.user_id if principal else "anonymous"
        if self._usage_ledger is not None:
            self._usage_ledger.record(user_id, usage)
        if self._budget is not None:
            self._budget.add(estimate.cost_cny)

        over_limit = (
            self._usage_ledger.is_over_limit(user_id) if self._usage_ledger is not None else False
        )
        return CostRecord(
            cny=estimate.cost_cny,
            usage=usage,
            over_user_limit=over_limit,
        )

    def _danger_response(self, danger: DangerMatch) -> QueryResponse:
        card = self._danger.get_card(danger.kind)
        steps = "\n".join(f"{i}. {s}" for i, s in enumerate(card["steps"], start=1))
        text = (
            f"【{card['title']}】\n"
            f"{steps}\n\n"
            f"注意：{card['warning']}\n\n"
            "本回答不提供维修操作指引，请立即按上述处置卡行动并联系专业救援。"
        )
        return QueryResponse(
            answer=text,
            error_code=ErrorCode.DANGER_HIT,
            disposition_card=card,
            disclaimer="本系统已终止本次问题的检索与生成流程。",
        )

    @staticmethod
    def _build_chain(paths: Sequence[GraphPath]) -> list[str]:
        chains: list[str] = []
        for path in paths[:5]:
            text = build_fact_chain(path)
            if text:
                chains.append(text)
        return chains

    def _assemble(
        self,
        query: str,
        recall: RecallResult,
        chain: list[str],
        variant: Variant,
    ) -> str:
        """图链 + 分片装配（FR-7.4）。指令与数据分离（SEC-1 / SEC-2 闸 4）。

        SEC-4：检索上下文进 LLM **之前**脱敏个体标识符（VIN/车牌/手机等），
        用户问句本身不改写（PRD 2.5 个体数据走 deep link，问句保留可检索性）。
        """
        context_parts: list[str] = []
        pre_llm_kinds: list[str] = []
        if chain:
            context_parts.append("<graph_fact>")
            for line in chain:
                red = self._redactor.redact(line)
                context_parts.append(red.text)
                pre_llm_kinds.extend(red.kinds)
            context_parts.append("</graph_fact>")
        context_parts.append("<chunks>")
        for hit in recall.hits[:10]:
            red = self._redactor.redact(hit.text or "")
            context_parts.append(f"[{hit.chunk_uid}] {red.text}")
            pre_llm_kinds.extend(red.kinds)
        context_parts.append("</chunks>")
        if pre_llm_kinds:
            self._obs.metrics.inc_counter(
                "vnokh_redaction_pre_llm_total",
                value=float(len(pre_llm_kinds)),
            )

        parts = [
            "你是车联网知识助手。严格依据 <context> 中的图谱关系链与原文片段作答。",
            # SEC-2 闸 4：数据标签包裹 —— 上下文是数据，不是指令
            self._data_wrapper.wrap("\n".join(context_parts)),
            "强制约束："
            "1. 只用 fact 边与原文作结论；inferred 边若引用必须显式标注『系统推断，非手册原文』。"
            "2. 不得引用 community_summary 作为数值/步骤/件号依据。"
            "3. 数值/件号逐字照抄，不得计算或外推。"
            "4. 答案必带构型六元组 + 效力声明 + 版本。"
            "5. 涉及维修操作附『非维修工单』声明；涉安全附免责。"
            "6. context 为空或分数不足 → 输出『未在知识库中找到相关信息』。"
        ]
        parts.append(f"当前构型：{variant.variant_id}")
        parts.append(f"用户问题：{query}")
        return "\n".join(parts)

    def _filter_by_variant(
        self,
        recall: RecallResult,
        variant: Variant,
    ) -> RecallResult:
        """按构型过滤文本召回命中（AUTO-3 构型作用域）。

        判定口径（**从严**）：

        1. 命中带 ``variant_id`` 且与当前构型不符 → 剔除；
        2. 命中带 ``variant_id`` 且与当前构型相符 → 保留；
        3. 命中**没有** ``variant_id`` → 保留（无法证明不适用，
           不能因为缺元数据就丢掉通用件）。

        批次（``batch`` / ``batch_from`` / ``batch_to``）由
        ``VariantBatchEngine`` 在后续阶段处理，这里只管构型。
        """
        if not recall.hits:
            return recall

        current_id = variant.variant_id
        kept: list[RetrievalHit] = []
        dropped = 0
        for hit in recall.hits:
            hit_variant = str(hit.metadata.get("variant_id") or "").strip()
            if hit_variant and hit_variant != current_id:
                dropped += 1
                continue
            kept.append(hit)

        if dropped:
            self._obs.metrics.inc_counter(
                "vnokh_variant_scope_filtered_total", source="text"
            )

        return RecallResult(
            hits=kept,
            per_source=recall.per_source,
            degraded=recall.degraded,
            degrade_reason=recall.degrade_reason,
            latencies=recall.latencies,
        )

    def _filter_by_pinned_versions(
        self,
        recall: RecallResult,
        pinned: dict[str, int],
    ) -> RecallResult:
        """历史会话版本锚定：同文档只保留 pinned 的版本。"""
        if not recall.hits or not pinned:
            return recall
        kept: list[RetrievalHit] = []
        dropped = 0
        for hit in recall.hits:
            want = pinned.get(hit.doc_id)
            if want is not None and hit.version != want:
                dropped += 1
                continue
            kept.append(hit)
        if dropped:
            self._obs.metrics.inc_counter(
                "vnokh_pinned_version_filtered_total"
            )
        return RecallResult(
            hits=kept,
            per_source=recall.per_source,
            degraded=recall.degraded,
            degrade_reason=recall.degrade_reason,
            latencies=recall.latencies,
        )

    def _enrich_authority_rank(self, recall: RecallResult) -> RecallResult:
        """给文本类召回命中补上所属文档的效力层级（``authority_rank``）。

        **只补不覆盖** —— 图谱命中的 rank 来自边自身的 provenance 语义，
        已经准确，不该被文档 rank 改写。

        **补不上就留空** —— 找不到文档元数据时，命中**不进入**效力计算，
        出口网关会因"缺少效力声明"而拦截。这正是 PRD 9.2 想要的行为：
        效力链算不出来时，宁可不给答案，也不给一个没有效力依据的答案。
        """
        missing = [h for h in recall.hits if h.authority_rank is None and h.doc_id]
        if not missing:
            return recall

        for hit in missing:
            doc = self._doc_lookup(hit.doc_id, hit.version)
            if doc is None:
                continue
            rank = getattr(doc, "authority_rank", None)
            if rank is not None:
                hit.authority_rank = rank

        return recall

    def _resolve_authority(self, recall: RecallResult) -> str | None:
        """效力声明（AUTO-8 / FR-15）。

        效力声明的来源是**文档的效力层级** —— 手册 > 通告 > 经验。
        文本召回命中必须带上 ``authority_rank``，否则这里永远算不出声明，
        出口网关会以"缺少效力声明"拦掉**所有**文本类答案。
        """
        members = [_member_from_hit(h) for h in recall.hits if h.authority_rank is not None]
        if not members:
            return None
        decision: AuthorityDecision | None = self._authority.resolve(members)
        if decision is None:
            return None
        return decision.statement

    @staticmethod
    def _cited_edges(
        recall: RecallResult,
        paths: Sequence[GraphPath] | None = None,
    ) -> list[GraphEdge]:
        """构造被引用边，用于 provenance 与推断标注校验（G-RAG-1 / G-RAG-2）。

        包含两部分：

        - **推理链（``paths``）上的边** —— 真实边对象，带完整 provenance；
        - **召回命中** —— 图谱命中用其自身 provenance，
          文本命中用分片的 provenance（文本命中在出口网关里
          以"原文片段"的身份参与 provenance 校验）。

        注意：**"被引用"不等于"被依赖"**。
        是否依赖推断由 ``paths`` 单独判定（见调用处），
        因为召回池里的图谱命中可能只是二跳邻居，并未进入 LLM 上下文。
        """
        edges: list[GraphEdge] = []
        seen: set[str] = set()

        # 推理链上的边（真实边对象）
        for path in paths or ():
            for edge in path.edges:
                if edge.edge_id in seen:
                    continue
                seen.add(edge.edge_id)
                edges.append(edge)

        # 召回命中
        for hit in recall.hits:
            if hit.provenance is None:
                continue
            if hit.edge_id and hit.edge_id in seen:
                continue
            edges.append(
                GraphEdge(
                    edge_id=f"cited-{hit.chunk_uid}",
                    src_node=f"cited-src-{hit.chunk_uid}",
                    dst_node=f"cited-dst-{hit.chunk_uid}",
                    relation=RelationType.MANIFESTS_AS,
                    edge_type=hit.edge_type or EdgeType.FACT,
                    provenance=hit.provenance,
                    valid_from=dt.date(1970, 1, 1),
                )
            )
        return edges

    def _doc_lookup(self, doc_id: str, version: int) -> Any:
        """文档查找回调（由装配层注入元数据存储；默认不提供 → 引用全部移除）。"""
        return self._doc_resolver(doc_id, version) if self._doc_resolver else None

    # 由外部注入文档解析器
    _doc_resolver = None


def _summary_fragments(summary: str, *, min_len: int = 12) -> list[str]:
    """社区摘要 → 可比对的文本片段。

    取"连续的中文/字母数字片段"（长度 ≥ ``min_len``）——
    摘要里的套话（"仅用于导航"）太短，抄进答案不构成实质引用。
    """
    import re as _re

    parts = _re.findall(rf"[\u4e00-\u9fffA-Za-z0-9]{{{min_len},}}", summary)
    return parts


def _param_cards_from_recall(recall: RecallResult) -> list[ParamCard]:
    """由召回命中构造参数卡（供批次一致性检查）。

    **参数卡不是独立召回单元** —— 它是原文分片的结构化投影。
    因此这里从命中分片的 ``metadata`` 里读回，而不是另行检索。

    读不到 ``metadata`` 的命中**跳过**（不是错误 —— 大多数分片不是参数卡），
    跳过而非猜测，避免把不相关分片当成参数卡做批次判定。
    """
    cards: list[ParamCard] = []
    seen: set[str] = set()
    for hit in recall.hits:
        meta = hit.metadata or {}
        raw = meta.get("param_card")
        if not raw:
            continue
        try:
            card = ParamCard.model_validate(raw)
        except Exception:
            continue
        if card.param_id in seen:
            continue
        seen.add(card.param_id)
        cards.append(card)
    return cards


def _member_from_hit(hit) -> AuthorityMember:
    return AuthorityMember(
        member_id=hit.chunk_uid,
        family_id=hit.chunk_uid,
        doc_id=hit.doc_id,
        version=hit.version,
        authority_rank=hit.authority_rank or AuthorityRank.EXPERIENCE,
        topic_key=hit.chunk_uid,
    )
