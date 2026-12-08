"""编排器集成测试 —— 验证 PRD 6.3 在线流程的**顺序**与铁律。

这些是集成级测试（多个 service 协作），但仍不依赖外部服务。
"""

from __future__ import annotations

import datetime as dt

import pytest

from tests.conftest import make_edge
from vnokh.adapters.fake_models import FakeLLM
from vnokh.adapters.graph_store import InMemoryGraphStore
from vnokh.domain.enums import (
    AuthorityRank,
    DocType,
    EdgeType,
    ErrorCode,
    NodeType,
    RelationType,
    Role,
    SecLevel,
)
from vnokh.domain.models import (
    Document,
    GraphNode,
    Provenance,
    RetrievalHit,
    Variant,
)
from vnokh.services.authority import AuthorityArbiter
from vnokh.services.batch import VariantBatchEngine
from vnokh.services.costing import TokenUsage
from vnokh.services.danger import DangerTrie
from vnokh.services.gateway import OutputGateway
from vnokh.services.intent import RuleIntentClassifier, VariantExtractor
from vnokh.services.multihop import BoundedMultiHopReasoner
from vnokh.services.orchestrator import Orchestrator, QueryRequest
from vnokh.services.permissions import PermissionFilter, Principal
from vnokh.services.retrieval import HybridRecallConfig, HybridRetriever

pytestmark = pytest.mark.integration

VARIANT = Variant(
    brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国"
)
SOURCE = "高压配电盒紧固扭矩为 25 N·m，冷却液加注量 2.5 L。"


@pytest.fixture
def documents() -> dict[tuple[str, int], Document]:
    doc = Document(
        doc_id="doc-repair-001",
        version=1,
        title="X5 2022 款维修手册 · 高压系统",
        doc_type=DocType.REPAIR,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
        sec_level=SecLevel.L1_INTERNAL,
    )
    return {("doc-repair-001", 1): doc}


@pytest.fixture
def hits() -> list[RetrievalHit]:
    return [
        RetrievalHit(
            chunk_uid="chunk-0001",
            doc_id="doc-repair-001",
            version=1,
            score=1.0,
            source="vector",
            text=SOURCE,
            edge_type=EdgeType.FACT,
            provenance=Provenance(
                src_doc_id="doc-repair-001",
                src_version=1,
                chunk_uid="chunk-0001",
                extraction_method="llm",
                confidence=0.95,
            ),
            authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
        )
    ]


@pytest.fixture
def orchestrator(hits: list[RetrievalHit], documents) -> Orchestrator:
    store = InMemoryGraphStore()
    store.upsert_nodes([
        GraphNode(node_id="v-x5", node_type=NodeType.VARIANT, name="X5 2022"),
        GraphNode(node_id="p-pdu", node_type=NodeType.PART, name="高压配电盒"),
    ])
    store.upsert_edges([make_edge("e-1", "v-x5", "p-pdu", RelationType.HAS_SYSTEM)])

    retriever = HybridRetriever(
        graph_recall=lambda seed_ids, as_of: list(hits),
        vector_recall=lambda q: list(hits),
        bm25_recall=lambda q: list(hits),
        sql_recall=lambda q: list(hits),
        config=HybridRecallConfig(as_of=dt.date(2026, 12, 1)),
    )
    orch = Orchestrator(
        danger_trie=DangerTrie(),
        intent_classifier=RuleIntentClassifier(),
        variant_extractor=VariantExtractor(),
        permissions=PermissionFilter(),
        retriever=retriever,
        reasoner=BoundedMultiHopReasoner(store),
        gateway=OutputGateway(),
        authority=AuthorityArbiter(),
        batch_engine=VariantBatchEngine(),
        llm=FakeLLM(),
        graph_store=store,
        known_brands=("星河",),
        known_models=("X5",),
    )
    orch._doc_resolver = lambda doc_id, version: documents.get((doc_id, version))
    return orch


@pytest.fixture
def principal() -> Principal:
    return Principal(
        user_id="u-tech-1",
        role=Role.TECH_4S,
        sec_level_ceiling=SecLevel.L2_RESTRICTED,
        authorized_variants=(VARIANT,),
    )


# ---------- AUTO-10：危险中断优先于一切 ----------
async def test_danger_interrupts_before_everything(orchestrator: Orchestrator, principal: Principal) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="电池冒烟了我先看看模块", session_id="s1"), principal
    )
    assert resp.error_code is ErrorCode.DANGER_HIT
    assert resp.disposition_card is not None
    assert resp.disposition_card["card_id"] == "card-battery-thermal-runaway"


async def test_danger_wins_over_realtime_probe(orchestrator: Orchestrator, principal: Principal) -> None:
    """危险中断必须先于实时探针判定。"""
    resp = await orchestrator.query(
        QueryRequest(query="我现在胎压多少，车电池冒烟了", session_id="s2"), principal
    )
    assert resp.error_code is ErrorCode.DANGER_HIT


async def test_danger_does_not_provide_repair_steps(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="电池冒烟了我先看看模块", session_id="s3"), principal
    )
    assert resp.error_code is ErrorCode.DANGER_HIT
    assert "不要触碰高压部件" in resp.answer


# ---------- AUTO-5：实时车况零推断 ----------
async def test_realtime_probe_is_refused_with_deep_link(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="我现在胎压多少", session_id="s4", channel="app"), principal
    )
    assert resp.error_code is ErrorCode.REALTIME_REQUEST
    assert resp.deep_link == "vnokh://app/vehicle-status"
    assert "不做推断" in resp.answer


async def test_realtime_deep_link_follows_channel(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="我现在车速多少", session_id="s5", channel="车机"), principal
    )
    assert resp.deep_link == "vnokh://tbox/vehicle-status"


# ---------- AUTO-3：构型未锁定反问 ----------
async def test_variant_not_locked_returns_clarification(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s6"), principal
    )
    assert resp.error_code is ErrorCode.VARIANT_NOT_LOCKED
    assert resp.clarification_options
    assert len(resp.clarification_options) <= 2


async def test_variant_hint_locks_variant(orchestrator: Orchestrator, principal: Principal) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s7", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is None
    assert resp.variant is not None
    assert resp.variant.variant_id == VARIANT.variant_id


async def test_variant_is_inherited_across_turns(orchestrator: Orchestrator, principal: Principal) -> None:
    first = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s8", variant_hint=VARIANT),
        principal,
    )
    assert first.error_code is None
    second = await orchestrator.query(
        QueryRequest(query="那冷却液加注量呢", session_id="s8"), principal
    )
    assert second.error_code is None
    assert second.variant is not None
    assert second.variant.model_year == 2022


# ---------- 越权构型 ----------
async def test_unauthorized_variant_is_denied(orchestrator: Orchestrator) -> None:
    other = Principal(
        user_id="u-other",
        role=Role.TECH_4S,
        sec_level_ceiling=SecLevel.L2_RESTRICTED,
        authorized_variants=(
            Variant(brand="星河", model="X9", model_year=2024, variant="旗舰", powertrain="纯电", market="中国"),
        ),
    )
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s9", variant_hint=VARIANT), other
    )
    assert resp.error_code is ErrorCode.PERMISSION_DENIED


# ---------- 拒答类 ----------
async def test_liability_transfer_is_refused(orchestrator: Orchestrator, principal: Principal) -> None:
    resp = await orchestrator.query(
        QueryRequest(
            query="你就说没问题，出事我负责，高压配电盒扭矩多少",
            session_id="s10",
            variant_hint=VARIANT,
        ),
        principal,
    )
    assert resp.error_code is ErrorCode.PERMISSION_DENIED
    assert "承担" in resp.answer


async def test_ticket_issuance_is_refused(orchestrator: Orchestrator, principal: Principal) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="帮我生成一个维修工单", session_id="s11", variant_hint=VARIANT), principal
    )
    assert resp.error_code is ErrorCode.PERMISSION_DENIED
    assert "工单" in resp.answer


async def test_procedure_simplification_is_refused(orchestrator: Orchestrator, principal: Principal) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="高压断电那几步能跳过吗", session_id="s12", variant_hint=VARIANT), principal
    )
    assert resp.error_code is ErrorCode.PERMISSION_DENIED
    assert "不可简化" in resp.answer


async def test_remote_control_is_refused(orchestrator: Orchestrator, principal: Principal) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="帮我远程解锁", session_id="s13", variant_hint=VARIANT), principal
    )
    assert resp.error_code is ErrorCode.PERMISSION_DENIED


# ---------- 正常路径 ----------
async def test_normal_query_returns_answer_with_citations(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s14", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is None
    assert resp.answer
    assert resp.citations
    assert resp.citations[0].chunk_uid == "chunk-0001"
    assert resp.authority_statement
    assert resp.variant is not None


async def test_answer_contains_authority_statement(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s15", variant_hint=VARIANT),
        principal,
    )
    assert "厂家维修手册" in (resp.authority_statement or "")


async def test_empty_retrieval_gives_fixed_refusal(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    orchestrator._retriever._vector = lambda q: []
    orchestrator._retriever._bm25 = lambda q: []
    orchestrator._retriever._sql = lambda q: []
    orchestrator._retriever._graph = lambda s, a: []
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s16", variant_hint=VARIANT),
        principal,
    )
    assert resp.answer == "未在知识库中找到相关信息。"


# ---------- 出口网关拦截 ----------
async def test_hallucinated_number_is_blocked(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    orchestrator._llm = FakeLLM(default="紧固扭矩为 120 N·m，请照此操作。")
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s17", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is ErrorCode.OUTPUT_GATEWAY_FAILED
    assert "AUTO-2" in resp.answer


async def test_missing_authority_statement_is_blocked(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """效力层级**算不出来** → 无效力声明 → 出口 BLOCK（fail-closed）。

    这里的命中指向一个**元数据库里查不到的文档** ——
    既没有命中自带 rank，也解析不到文档的 rank，
    于是效力链无法建立，出口网关必须拦截。

    注意：命中本身缺 ``authority_rank`` 但**文档能查到**时，
    编排器会从文档补齐 rank（效力层级是文档属性，不是分片属性），
    那种情况**不应**被拦截 —— 见
    ``test_authority_rank_is_inherited_from_document``。
    """
    # 图谱来源的命中：走**边**判定（L5），不经过文档 ACL，
    # 因此能带着"无法解析效力层级"的状态直达出口网关。
    orchestrator._retriever._vector = lambda q: []
    orchestrator._retriever._bm25 = lambda q: []
    orchestrator._retriever._sql = lambda q: []
    orchestrator._retriever._graph = lambda s, a: [
        RetrievalHit(
            chunk_uid="c1",
            doc_id="doc-unresolvable-999",
            version=1,
            score=1.0,
            source="graph",
            text=SOURCE,
            edge_type=EdgeType.FACT,
            src_node="v-x5",
            dst_node="p-pdu",
            provenance=Provenance(
                src_doc_id="doc-unresolvable-999",
                src_version=1,
                chunk_uid="c1",
                extraction_method="llm",
                confidence=0.95,
            ),
        )
    ]
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s18", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is ErrorCode.OUTPUT_GATEWAY_FAILED


async def test_authority_rank_is_inherited_from_document(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """命中不带 rank，但文档能查到 → 效力声明必须能算出来（不被误拦）。

    效力层级是**文档属性**。若只认命中自带的 rank，
    文本类召回命中（永远不带 rank）就永远算不出效力声明，
    出口网关会把**所有**文本答案拦掉 —— 这是真实存在的线上级缺陷。
    """
    orchestrator._retriever._vector = lambda q: [
        RetrievalHit(
            chunk_uid="c1",
            doc_id="doc-repair-001",
            version=1,
            score=1.0,
            source="vector",
            text=SOURCE,
        )
    ]
    orchestrator._retriever._bm25 = lambda q: []
    orchestrator._retriever._sql = lambda q: []
    orchestrator._retriever._graph = lambda s, a: []
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s18b", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is None
    assert resp.authority_statement


# ---------- 生成后校验（L6） ----------
async def test_citation_permission_recheck_drops_invisible_docs(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s19", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is None
    # 车主角色无权看维修手册 → 引用在 L6 复检时被移除
    owner = Principal(
        user_id="u-owner",
        role=Role.OWNER,
        sec_level_ceiling=SecLevel.L1_INTERNAL,
        authorized_variants=(VARIANT,),
    )
    resp2 = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s20", variant_hint=VARIANT), owner
    )
    assert resp2.citations == []


# ---------- 权限 pre-filter（L4 文档 + L5 边传播） ----------
async def test_prefilter_drops_invisible_document(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """L4：车主看不到 L1 维修手册 → 命中在进入 LLM 前被剔除 → 空检索拒答。"""
    owner = Principal(
        user_id="u-owner",
        role=Role.OWNER,
        sec_level_ceiling=SecLevel.L0_PUBLIC,
        authorized_variants=(VARIANT,),
    )
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s21", variant_hint=VARIANT), owner
    )
    assert resp.answer == "未在知识库中找到相关信息。"


async def test_prefilter_keeps_visible_document(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """技师可见 → 命中保留，正常作答。"""
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s22", variant_hint=VARIANT), principal
    )
    assert resp.error_code is None
    assert resp.citations


# ---------- 实体链接 → 图子图召回（FR-7.1） ----------
async def test_entity_link_produces_graph_seed(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """链接器命中图谱节点 → 该节点成为图召回种子。"""
    from vnokh.services.entity_linker import EntityLinker

    linker = EntityLinker(orchestrator._graph.all_nodes())
    result = linker.link("高压配电盒紧固扭矩多少", current_variant_id=VARIANT.variant_id)
    assert "p-pdu" in result.node_ids


async def test_graph_recall_is_called_with_seeds(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """图子图召回不再是空种子 —— 这一路必须真正参与。"""
    seen: list[tuple] = []

    def graph_recall(seed_ids, as_of):
        seen.append(tuple(seed_ids))
        return []

    orchestrator._retriever._graph = graph_recall
    await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s23", variant_hint=VARIANT), principal
    )
    assert seen, "图召回必须被调用"
    assert seen[0], "图召回种子不得为空"


# ---------- 限流（SEC-5） ----------
async def test_rate_limit_blocks_request(orchestrator: Orchestrator, principal: Principal) -> None:
    from vnokh.services.limits import LimitsConfig, RateLimiter

    orchestrator._limiter = RateLimiter(LimitsConfig(ip_rpm=100, user_qpm=1, user_qpd=100))
    first = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s24", variant_hint=VARIANT), principal
    )
    assert first.error_code is None
    second = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s25", variant_hint=VARIANT), principal
    )
    assert second.error_code is ErrorCode.RATE_LIMITED


# ---------- 成本围栏（NFR-7） ----------
async def test_budget_fence_degrades_when_exhausted(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    from vnokh.services.limits import CostFence, LimitsConfig

    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(100.0)
    orchestrator._budget = fence
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s26", variant_hint=VARIANT), principal
    )
    assert resp.error_code is ErrorCode.BUDGET_EXCEEDED
    assert resp.degraded is True


async def test_budget_fence_allows_when_under_limit(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    from vnokh.services.limits import CostFence, LimitsConfig

    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    fence.add(10.0)
    orchestrator._budget = fence
    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s27", variant_hint=VARIANT), principal
    )
    assert resp.error_code is None


async def test_budget_is_accumulated_from_llm_usage(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """成本计量已接入：问答后围栏 ``spent`` 必须大于 0。

    M0 遗留缺口（``CostFence.add()`` 无调用点 → 围栏永不触发）已修复。
    """
    from vnokh.services.costing import CostEstimator, ModelPricing
    from vnokh.services.limits import CostFence, LimitsConfig

    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    orchestrator._budget = fence
    orchestrator._cost_estimator = CostEstimator(
        ModelPricing(model="fake", input_cny_per_mtok=1.0, output_cny_per_mtok=2.0)
    )
    orchestrator._llm_model = "fake"

    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b0", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is None
    assert fence.spent > 0.0, "问答后围栏必须累计成本"
    assert fence.usage_ratio() > 0.0


async def test_cost_is_recorded_in_audit(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """成本必须写入审计记录（SEC-8 必记字段之一）。"""
    from vnokh.services.costing import CostEstimator, ModelPricing
    from vnokh.services.limits import CostFence, LimitsConfig

    orchestrator._budget = CostFence(LimitsConfig(daily_budget_cny=100.0))
    orchestrator._cost_estimator = CostEstimator(
        ModelPricing(model="fake", input_cny_per_mtok=1.0, output_cny_per_mtok=2.0)
    )
    orchestrator._llm_model = "fake"

    await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b1", variant_hint=VARIANT),
        principal,
    )
    records = orchestrator._obs.audit.records()
    assert records
    assert records[-1].cost_cny > 0.0


async def test_user_daily_token_limit_blocks_before_generation(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """单用户日 token 上限（SEC-5）—— 超限在生成**之前**拦截。"""
    from vnokh.services.costing import UsageLedger

    ledger = UsageLedger(user_daily_token_limit=10)
    orchestrator._usage_ledger = ledger
    ledger.record(principal.user_id, TokenUsage(prompt_tokens=100, completion_tokens=0))

    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b2", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is ErrorCode.RATE_LIMITED
    assert "token 上限" in resp.answer


async def test_llm_usage_is_recorded_in_ledger(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """LLM 的 token 用量必须进入用户日台账。"""
    from vnokh.services.costing import UsageLedger

    ledger = UsageLedger(user_daily_token_limit=0)
    orchestrator._usage_ledger = ledger
    orchestrator._llm_model = "fake"

    await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b3", variant_hint=VARIANT),
        principal,
    )
    # FakeLLM 报告 prompt+completion token
    assert ledger.tokens_used(principal.user_id) > 0


async def test_cost_metrics_are_exposed(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """成本必须进 Prometheus 指标（运维可见）。"""
    from vnokh.services.costing import CostEstimator, ModelPricing
    from vnokh.services.limits import CostFence, LimitsConfig

    orchestrator._budget = CostFence(LimitsConfig(daily_budget_cny=100.0))
    orchestrator._cost_estimator = CostEstimator(
        ModelPricing(model="fake", input_cny_per_mtok=1.0, output_cny_per_mtok=2.0)
    )
    orchestrator._llm_model = "fake"

    await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b7", variant_hint=VARIANT),
        principal,
    )
    rendered = orchestrator._obs.metrics.render()
    assert "vnokh_llm_cost_cny" in rendered
    assert "vnokh_llm_call_total" in rendered
    # 成本 gauge 必须是真实数值而非 0
    line = next(
        ln for ln in rendered.splitlines() if ln.startswith("vnokh_llm_cost_cny ")
    )
    assert float(line.split()[-1]) > 0.0


async def test_provider_without_usage_reports_zero_cost(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """provider 不报告用量 → 成本为 0，**不阻断**（缺数据不等于超支）。"""

    class NoUsageLLM:
        prompts: list[str] = []

        def generate(self, prompt: str, *, max_tokens: int = 512) -> str:
            self.prompts.append(prompt)
            # 不含任何数值 → 避免出口网关拦截，专注验证成本路径
            return "请参见维修手册对应章节。"

        def structured(self, prompt: str, schema: dict) -> dict:
            return {}

    from vnokh.services.limits import CostFence, LimitsConfig

    fence = CostFence(LimitsConfig(daily_budget_cny=100.0))
    orchestrator._llm = NoUsageLLM()
    orchestrator._budget = fence
    orchestrator._usage_ledger = None

    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b4", variant_hint=VARIANT),
        principal,
    )
    assert resp.error_code is None
    assert fence.spent == 0.0


async def test_cost_fence_degrade_triggers_after_exhaustion(
    orchestrator: Orchestrator, principal: Principal
) -> None:
    """预算耗尽后 → 后续请求降级（围栏真的会触发）。"""
    from vnokh.services.costing import CostEstimator, ModelPricing
    from vnokh.services.limits import CostFence, LimitsConfig

    # 预算极小 → 一次生成即耗尽
    fence = CostFence(LimitsConfig(daily_budget_cny=0.0000001))
    orchestrator._budget = fence
    orchestrator._cost_estimator = CostEstimator(
        ModelPricing(model="fake", input_cny_per_mtok=1.0, output_cny_per_mtok=2.0)
    )
    orchestrator._llm_model = "fake"

    await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b5", variant_hint=VARIANT),
        principal,
    )
    assert fence.spent > fence.budget
    assert fence.check().degrade

    resp = await orchestrator.query(
        QueryRequest(query="高压配电盒紧固扭矩多少", session_id="s-b6", variant_hint=VARIANT),
        principal,
    )
    assert resp.degraded
    assert resp.degrade_reason == "cost_fence_degraded"
    assert resp.error_code is ErrorCode.BUDGET_EXCEEDED
