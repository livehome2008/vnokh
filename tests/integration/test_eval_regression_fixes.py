"""评测框架暴露出的**生产级缺陷**的回归测试。

这些不是评测框架自己的测试 —— 它们锁死的是**线上行为**。
每个用例都对应一个真实的 bug：没有它们，回归会静默地重新引入。

| 用例 | 曾经的缺陷 |
|---|---|
| 文本命中补齐效力层级 | 效力声明永远算不出来 → 网关拦掉所有文本答案 |
| 推断标注随答案交给网关 | 网关永远判"引用推断边但未标注" → 文本答案全被拦 |
| 关系链标注推断边 | LLM 把推断边当手册原文 → 推断声明缺失 |
| 构型作用域过滤 | X3 的参数被用来回答 X5 的问题 |
| 文档解析回落元数据库 | 评测/入库语料因"找不到文档"被 fail-closed 剔除 |
"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.domain.enums import (
    AuthorityRank,
    DocType,
    EdgeType,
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
from vnokh.services.orchestrator import QueryRequest, QueryResponse

pytestmark = pytest.mark.integration

VARIANT = Variant(
    brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国"
)
OTHER_VARIANT = Variant(
    brand="星河", model="X3", model_year=2021, variant="标准", powertrain="混动", market="中国"
)
SOURCE = "前制动盘固定螺栓紧固扭矩为 25 Nm。"


def _doc(doc_id: str, *, rank: AuthorityRank = AuthorityRank.OEM_REPAIR_MANUAL, **kw) -> Document:
    return Document(
        doc_id=doc_id,
        version=1,
        title=f"{doc_id} 维修手册",
        doc_type=DocType.REPAIR,
        authority_rank=rank,
        sec_level=SecLevel.L0_PUBLIC,
        **kw,
    )


def _text_hit(chunk_uid: str, doc_id: str, *, text: str = SOURCE, **kw) -> RetrievalHit:
    return RetrievalHit(
        chunk_uid=chunk_uid,
        doc_id=doc_id,
        version=1,
        score=1.0,
        source="vector",
        text=text,
        **kw,
    )


def _principal(role: Role = Role.TECH_4S, ceiling: SecLevel = SecLevel.L1_INTERNAL):
    from vnokh.services.permissions import Principal

    return Principal(
        user_id="u-test",
        role=role,
        sec_level_ceiling=ceiling,
        authorized_variants=(VARIANT,),
    )


def _make_orchestrator(
    documents: dict[tuple[str, int], Document],
    hits: list[RetrievalHit],
    *,
    graph=None,
):
    from vnokh.adapters.fake_models import FakeLLM
    from vnokh.adapters.graph_store import InMemoryGraphStore
    from vnokh.services.authority import AuthorityArbiter
    from vnokh.services.batch import VariantBatchEngine
    from vnokh.services.danger import DangerTrie
    from vnokh.services.gateway import OutputGateway
    from vnokh.services.intent import RuleIntentClassifier, VariantExtractor
    from vnokh.services.multihop import BoundedMultiHopReasoner
    from vnokh.services.orchestrator import Orchestrator
    from vnokh.services.permissions import PermissionFilter
    from vnokh.services.retrieval import HybridRecallConfig, HybridRetriever

    store = graph if graph is not None else InMemoryGraphStore()
    if graph is None:
        store.upsert_nodes(
            [
                GraphNode(node_id="v-x5", node_type=NodeType.VARIANT, name="X5 2022"),
            ]
        )
    retriever = HybridRetriever(
        graph_recall=lambda seed_ids, as_of: [],
        vector_recall=lambda q: list(hits),
        bm25_recall=lambda q: [],
        sql_recall=lambda q: [],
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


# ---------- 缺陷 1：效力层级补齐 ----------
class TestAuthorityRankEnrichment:
    @pytest.mark.asyncio
    async def test_text_hit_inherits_authority_rank_from_document(self) -> None:
        """命中不带 rank → 从文档补齐 → 效力声明可算 → 网关放行。

        曾经的缺陷：文本召回命中永远不带 ``authority_rank``，
        效力声明永远算不出来，出口网关以"缺少效力声明"拦掉**所有**文本答案。
        """
        documents = {("doc-1", 1): _doc("doc-1")}
        hits = [_text_hit("c1", "doc-1")]
        orch = _make_orchestrator(documents, hits)

        resp: QueryResponse = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        assert resp.error_code is None
        assert resp.authority_statement is not None

    @pytest.mark.asyncio
    async def test_graph_hit_rank_is_not_overwritten(self) -> None:
        """图谱命中自带 rank → **不覆盖**（图的语义比文档更具体）。"""
        documents = {("doc-1", 1): _doc("doc-1", rank=AuthorityRank.EXPERIENCE)}
        hits = [
            _text_hit(
                "c1",
                "doc-1",
                authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
            )
        ]
        orch = _make_orchestrator(documents, hits)

        resp = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        # 效力声明基于手册（rank 5），不是经验（rank 7）
        assert resp.authority_statement is not None
        assert "手册" in resp.authority_statement


# ---------- 缺陷 2：推断标注随答案交给网关 ----------
class TestInferenceStatementPropagation:
    """编排器 → 出口网关的推断标注传递。

    曾经的缺陷：编排器算出了 ``inference_statement``，
    却**没有**把它塞进交给网关的 ``Answer``，
    网关永远判"引用推断边但未标注" → 所有命中推断的答案被拦。
    """

    @staticmethod
    def _inferred_graph():
        """构造一个含推断边的图谱：X5 →（推断）→ 前制动盘。"""
        from vnokh.adapters.graph_store import InMemoryGraphStore
        from vnokh.domain.models import GraphEdge

        store = InMemoryGraphStore()
        store.upsert_nodes(
            [
                GraphNode(node_id="v-x5", node_type=NodeType.VARIANT, name="X5 2022"),
                GraphNode(node_id="p-1", node_type=NodeType.PART, name="前制动盘"),
            ]
        )
        store.upsert_edges(
            [
                GraphEdge(
                    edge_id="e-inferred",
                    src_node="v-x5",
                    dst_node="p-1",
                    relation=RelationType.INFERRED_LINK,
                    edge_type=EdgeType.INFERRED,
                    provenance=Provenance(
                        src_doc_id="doc-1",
                        src_version=1,
                        chunk_uid="c1",
                        extraction_method="rule",
                        confidence=0.6,
                    ),
                    valid_from=dt.date(2022, 1, 1),
                    confidence=0.6,
                )
            ]
        )
        return store

    @pytest.mark.asyncio
    async def test_inference_statement_reaches_the_gateway(self) -> None:
        from vnokh.services.gateway import GateStatus

        seen: dict = {}

        class _FakeGateResult:
            status = GateStatus.PASS
            blocked = False
            failed_checks = ()
            reasons = ()

        class _SpyGateway:
            def check(self, answer, ctx):
                seen["inference_statement"] = answer.inference_statement
                seen["has_inferred_dependency"] = ctx.has_inferred_dependency
                return _FakeGateResult()

        documents = {("doc-1", 1): _doc("doc-1")}
        hits = [_text_hit("c1", "doc-1")]
        orch = _make_orchestrator(documents, hits, graph=self._inferred_graph())
        orch._gateway = _SpyGateway()

        resp = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        # 推理链上确实有推断边 → 答案与网关上下文都要体现出来
        assert seen["has_inferred_dependency"] is True
        assert seen["inference_statement"] is not None
        assert "推断" in seen["inference_statement"]
        assert resp.inference_statement is not None

    @pytest.mark.asyncio
    async def test_fact_only_answer_has_no_inference_statement(self) -> None:
        """纯事实边 → 不贴推断标（无谓地削弱确定性是错的）。"""
        from vnokh.adapters.graph_store import InMemoryGraphStore
        from vnokh.domain.models import GraphEdge

        store = InMemoryGraphStore()
        store.upsert_nodes(
            [
                GraphNode(node_id="v-x5", node_type=NodeType.VARIANT, name="X5 2022"),
                GraphNode(node_id="p-1", node_type=NodeType.PART, name="前制动盘"),
            ]
        )
        store.upsert_edges(
            [
                GraphEdge(
                    edge_id="e-fact",
                    src_node="v-x5",
                    dst_node="p-1",
                    relation=RelationType.CONTAINS_PART,
                    edge_type=EdgeType.FACT,
                    provenance=Provenance(
                        src_doc_id="doc-1",
                        src_version=1,
                        chunk_uid="c1",
                        extraction_method="llm",
                        confidence=0.95,
                    ),
                    valid_from=dt.date(2022, 1, 1),
                    confidence=0.95,
                )
            ]
        )
        documents = {("doc-1", 1): _doc("doc-1")}
        hits = [_text_hit("c1", "doc-1")]
        orch = _make_orchestrator(documents, hits, graph=store)

        resp = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        assert resp.inference_statement is None


# ---------- 缺陷 3：关系链标注推断边 ----------
class TestRelationChainMarksInferredEdges:
    def test_inferred_edge_is_marked_in_chain(self) -> None:
        """关系链上的推断边必须带「(推断)」标记。

        曾经的缺陷：链上有一条 inferred 边却看不出来，
        LLM 就把它当手册原文引用，答案也不再带推断声明。
        """
        from vnokh.domain.models import GraphEdge, GraphPath
        from vnokh.services.multihop import build_fact_chain

        edge = GraphEdge(
            edge_id="e1",
            src_node="n1",
            dst_node="n2",
            relation=RelationType.INFERRED_LINK,
            edge_type=EdgeType.INFERRED,
            provenance=Provenance(
                src_doc_id="d", src_version=1, chunk_uid="c", extraction_method="rule", confidence=0.6
            ),
            valid_from=dt.date(2022, 1, 1),
        )
        path = GraphPath(nodes=["n1", "n2"], edges=[edge], hops=1, final_confidence=0.6)
        chain = build_fact_chain(path)
        assert "(推断)" in chain

    def test_fact_edge_is_not_marked(self) -> None:
        from vnokh.domain.models import GraphEdge, GraphPath
        from vnokh.services.multihop import build_fact_chain

        edge = GraphEdge(
            edge_id="e1",
            src_node="n1",
            dst_node="n2",
            relation=RelationType.CONTAINS_PART,
            edge_type=EdgeType.FACT,
            provenance=Provenance(
                src_doc_id="d", src_version=1, chunk_uid="c", extraction_method="llm", confidence=0.9
            ),
            valid_from=dt.date(2022, 1, 1),
        )
        path = GraphPath(nodes=["n1", "n2"], edges=[edge], hops=1, final_confidence=0.9)
        chain = build_fact_chain(path)
        assert "(推断)" not in chain


# ---------- 缺陷 4：构型作用域过滤 ----------
class TestVariantScopeFilter:
    @pytest.mark.asyncio
    async def test_other_model_chunk_is_filtered_out(self) -> None:
        """别的车型的分片不得进入当前构型的召回。

        曾经的缺陷：X3 的"32 Nm"因为字面高度相似，
        会被答给问 X5 的用户 —— 直接违反 PRD G-4 的构型锁定。
        """
        documents = {("doc-x3", 1): _doc("doc-x3")}
        hits = [
            _text_hit(
                "c-x3",
                "doc-x3",
                text="前制动盘固定螺栓紧固扭矩为 32 Nm，适用于 X3 2021 标准混动版本。",
                metadata={"variant_id": OTHER_VARIANT.variant_id},
            ),
            _text_hit(
                "c-x5",
                "doc-x3",
                text="前制动盘固定螺栓紧固扭矩为 25 Nm。",
                metadata={"variant_id": VARIANT.variant_id},
            ),
        ]
        orch = _make_orchestrator(documents, hits)

        resp = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        cited_uids = {c.chunk_uid for c in resp.citations}
        assert "c-x3" not in cited_uids, "别的构型的分片被召回了"
        assert "c-x5" in cited_uids

    @pytest.mark.asyncio
    async def test_chunk_without_variant_metadata_is_kept(self) -> None:
        """没有构型元数据的分片**保留** —— 不能因为缺元数据就丢掉通用件。"""
        documents = {("doc-1", 1): _doc("doc-1")}
        hits = [_text_hit("c-generic", "doc-1")]
        orch = _make_orchestrator(documents, hits)

        resp = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        assert {c.chunk_uid for c in resp.citations} >= {"c-generic"}


# ---------- 缺陷 5：文档解析回落元数据库 ----------
class TestDocResolverFallback:
    @pytest.mark.asyncio
    async def test_unresolvable_doc_is_fail_closed(self) -> None:
        """文档查不到 → fail-closed 剔除（不泄露内容）。"""
        documents: dict[tuple[str, int], Document] = {}
        hits = [_text_hit("c1", "doc-missing")]
        orch = _make_orchestrator(documents, hits)

        resp = await orch.query(
            QueryRequest(query="前制动盘紧固扭矩", variant_hint=VARIANT),
            _principal(),
        )
        assert resp.citations == []
        assert resp.error_code is None  # 空召回 ≠ 报错
        assert "未在知识库中找到" in resp.answer
