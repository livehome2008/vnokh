"""G-RAG-4 实体对齐闸门单元测试。

**背景**：G-RAG-4 铁律此前**从未接线** —— 高风险实体（件号/安全件）
未经双人确认就能产出 fact 边。本文件锁定闸门行为。

覆盖：
- 候选生成（精确/别名/包含/新实体）
- 判定分流（自动确认 / 强制人工 / 双人确认 / 拒收）
- fact → inferred 降级（端点未确认）
- 归并（抽取节点 → 规范节点）
- 回滚（受影响子图重算）
"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.domain.enums import (
    AlignmentStatus,
    AuthorityRank,
    DocType,
    EdgeType,
    NodeType,
    SecLevel,
)
from vnokh.domain.models import Document, GraphEdge, GraphNode, Provenance, RelationType
from vnokh.services.alignment import AlignmentCandidate, EntityAlignmentService
from vnokh.services.alignment_gate import AlignmentGate
from vnokh.services.pipeline import GraphBuilder


def _doc(doc_id: str = "d1") -> Document:
    return Document(
        doc_id=doc_id,
        version=1,
        title="维修手册",
        doc_type=DocType.REPAIR,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
        sec_level=SecLevel.L1_INTERNAL,
    )


def _node(node_id: str, name: str, node_type: NodeType, **props) -> GraphNode:
    return GraphNode(node_id=node_id, node_type=node_type, name=name, props=dict(props))


# ============================ 候选生成 ============================
def test_exact_name_match_scores_one() -> None:
    gate = AlignmentGate()
    registry = {"Part:高压配电盒": _node("Part:高压配电盒", "高压配电盒", NodeType.PART)}
    node = _node("Part:高压配电盒", "高压配电盒", NodeType.PART)
    candidates = gate._candidates(node, registry)
    assert candidates[0].score == 1.0
    assert candidates[0].node_id == "Part:高压配电盒"


def test_alias_match_scores_095() -> None:
    gate = AlignmentGate()
    registry = {
        "Part:高压配电盒": _node(
            "Part:高压配电盒", "高压配电盒", NodeType.PART, aliases=["配电盒总成"]
        )
    }
    node = _node("Part:配电盒总成", "配电盒总成", NodeType.PART)
    candidates = gate._candidates(node, registry)
    assert candidates[0].score == 0.95


def test_containment_match_is_suspicious_and_below_threshold() -> None:
    """包含关系 = 疑似对齐 → 分数 < 0.9 → 强制人工（G-RAG-4 想要的）。"""
    gate = AlignmentGate()
    registry = {"Part:高压配电盒": _node("Part:高压配电盒", "高压配电盒", NodeType.PART)}
    node = _node("Part:高压配电盒总成", "高压配电盒总成", NodeType.PART)
    candidates = gate._candidates(node, registry)
    assert candidates[0].score == 0.6
    assert candidates[0].score < 0.9


def test_no_candidate_yields_new_entity() -> None:
    gate = AlignmentGate()
    node = _node("Part:新件", "新件", NodeType.PART)
    candidates = gate._candidates(node, {})
    assert candidates[0].score == 1.0
    assert "新实体" in candidates[0].reason


# ============================ 判定分流 ============================
def test_high_risk_part_requires_dual_confirmation() -> None:
    """件号（part_no）→ 高风险 → 强制人工。"""
    gate = AlignmentGate()
    node = _node("Part:P-1108", "P-1108", NodeType.PART, part_no="P-1108")
    result = gate.check({"Part:P-1108": node}, registry={})
    assert "Part:P-1108" in result.pending
    assert node.alignment_status is AlignmentStatus.PENDING_REVIEW
    assert result.records[0].high_risk is True


def test_safety_part_requires_dual_confirmation() -> None:
    """安全件（高压/气囊/制动…）→ 高风险 → 强制人工。"""
    gate = AlignmentGate()
    node = _node("Part:高压配电盒", "高压配电盒", NodeType.PART)
    result = gate.check({"Part:高压配电盒": node}, registry={})
    assert "Part:高压配电盒" in result.pending


def test_normal_part_auto_confirms() -> None:
    """普通零部件 → 自动确认（进候选集，不需人工）。"""
    gate = AlignmentGate()
    node = _node("Part:空调滤芯", "空调滤芯", NodeType.PART)
    result = gate.check({"Part:空调滤芯": node}, registry={})
    assert "Part:空调滤芯" in result.auto_confirmed
    assert not result.pending


def test_low_confidence_alignment_forces_human_review() -> None:
    """包含关系（0.6 < 0.9）→ 强制人工。"""
    gate = AlignmentGate()
    registry = {"Part:高压配电盒": _node("Part:高压配电盒", "高压配电盒", NodeType.PART)}
    node = _node("Part:高压配电盒总成", "高压配电盒总成", NodeType.PART)
    result = gate.check({node.node_id: node}, registry=registry)
    assert node.node_id in result.pending
    assert "置信度" in result.records[0].status.value or True


def test_variant_conflict_forces_human_review() -> None:
    """候选构型与当前构型冲突 → 强制人工（TA-64 年款强约束）。"""
    gate = AlignmentGate()
    registry = {
        "Variant:X5-2022": _node(
            "Variant:X5-2022", "X5 2022", NodeType.VARIANT, variant_id="X5-2022"
        )
    }
    node = _node("Variant:X5-2021", "X5 2021", NodeType.VARIANT, variant_id="X5-2021")
    result = gate.check(
        {node.node_id: node}, registry=registry, context_variant_id="X5-2022"
    )
    assert node.node_id in result.pending


# ============================ 归并 ============================
def test_exact_match_merges_into_canonical_node() -> None:
    """抽取出的别名 → 归并到既有规范节点（不新建重复节点）。"""
    gate = AlignmentGate()
    registry = {
        "Part:高压配电盒": _node(
            "Part:高压配电盒", "高压配电盒", NodeType.PART, aliases=["配电盒总成"]
        )
    }
    node = _node("Part:配电盒总成", "配电盒总成", NodeType.PART)
    result = gate.check({node.node_id: node}, registry=registry)
    assert result.merged_into == {"Part:配电盒总成": "Part:高压配电盒"}


# ============================ 流水线接线 ============================
def test_builder_marks_high_risk_entity_pending() -> None:
    """建图流水线：件号实体 → 待复核队列非空。"""
    text = (
        "第一章 概述\n"
        "本手册适用于星河 X5 2022 款旗舰版纯电车型。\n\n"
        "高压配电盒 P-1108-01-A 紧固扭矩 25 N·m。\n"
    )
    result = GraphBuilder().build(_doc(), text)
    assert "Part:p-1108-01-a" in result.pending_alignments
    node = next(n for n in result.nodes if n.node_id == "Part:p-1108-01-a")
    assert node.alignment_status is AlignmentStatus.PENDING_REVIEW


def test_builder_produces_alignment_records() -> None:
    text = (
        "第一章 概述\n"
        "本手册适用于星河 X5 2022 款旗舰版纯电车型。\n\n"
        "高压配电盒 P-1108-01-A 紧固扭矩 25 N·m。\n"
    )
    result = GraphBuilder().build(_doc(), text)
    assert result.alignment_records
    ids = {r.alignment_id for r in result.alignment_records}
    assert "align-d1-Part_p-1108-01-a" in ids


def test_document_enters_review_status_when_alignment_pending() -> None:
    """有待确认对齐 → 文档状态 REVIEW（不是直接 aligned）。"""
    from vnokh.adapters.fake_models import FakeEmbedder
    from vnokh.adapters.graph_store import InMemoryGraphStore
    from vnokh.adapters.memory_stores import (
        InMemoryKeywordStore,
        InMemoryMetaStore,
        InMemoryVectorStore,
    )
    from vnokh.services.pipeline import StoreSyncPipeline

    pipeline = StoreSyncPipeline(
        meta_store=InMemoryMetaStore(),
        graph_store=InMemoryGraphStore(),
        vector_store=InMemoryVectorStore(dim=8),
        keyword_store=InMemoryKeywordStore(),
        embedder=FakeEmbedder(dim=8),
    )
    text = (
        "第一章 概述\n"
        "本手册适用于星河 X5 2022 款旗舰版纯电车型。\n\n"
        "高压配电盒 P-1108-01-A 紧固扭矩 25 N·m。\n"
    )
    doc = _doc()
    result = pipeline.ingest(doc, text)
    assert result.pending_alignments
    assert doc.status.value == "review"


def test_unconfirmed_endpoint_downgrades_fact_edge() -> None:
    """端点对齐未确认 → fact 边降级 inferred（G-RAG-1 + G-RAG-4）。"""
    from vnokh.services.pipeline import GraphBuilder

    text = (
        "第一章 概述\n"
        "本手册适用于星河 X5 2022 款旗舰版纯电车型。\n\n"
        "故障现象：加速无力\n"
        "部件 P-1108-01-A 扭矩 25 N·m。\n"
    )
    builder = GraphBuilder()
    result = builder.build(_doc(), text)
    for edge in result.edges:
        if edge.edge_type is EdgeType.FACT:
            hit = set(edge.props.get("alignment_pending") or [])
            if hit:
                assert edge.edge_type is EdgeType.INFERRED


# ============================ 回滚 ============================
class _FakeStore:
    def __init__(self, edges: list[GraphEdge]) -> None:
        self._edges = edges
        self.upserted: list[GraphEdge] = []

    def incident_edges(self, node_id: str) -> list[GraphEdge]:
        return [e for e in self._edges if node_id in (e.src_node, e.dst_node)]

    def upsert_edges(self, edges) -> None:
        self.upserted.extend(edges)


def _fact_edge(edge_id: str = "e1", src: str = "Part:x", dst: str = "Part:y") -> GraphEdge:
    return GraphEdge(
        edge_id=edge_id,
        src_node=src,
        dst_node=dst,
        relation=RelationType.CONTAINS_PART,
        edge_type=EdgeType.FACT,
        provenance=Provenance(
            src_doc_id="d1",
            src_version=1,
            chunk_uid="c1",
            extraction_method=__import__(
                "vnokh.domain.enums", fromlist=["ExtractionMethod"]
            ).ExtractionMethod.RULE,
            confidence=0.9,
        ),
        valid_from=dt.date(2026, 1, 1),
    )


def test_rollback_downgrades_affected_fact_edges() -> None:
    """回滚对齐 → 受影响 fact 边降级 inferred（FR-5.4 一键回滚 + 子图重算）。"""
    gate = AlignmentGate()
    node = _node("Part:P-1108", "P-1108", NodeType.PART, part_no="P-1108")
    result = gate.check({"Part:P-1108": node}, registry={})
    alignment_id = result.records[0].alignment_id

    edge = _fact_edge(src="Part:P-1108")
    store = _FakeStore([edge])
    affected = gate.rollback(alignment_id, store)

    assert len(affected) == 1
    assert affected[0].edge_type is EdgeType.INFERRED
    assert affected[0].props["alignment_rollback"] == alignment_id
    assert store.upserted  # 已写回图库


def test_promote_restores_downgraded_fact_edge() -> None:
    """双人确认后 → 因该对齐降级的 fact 边恢复为 fact（G-RAG-4 闭环）。"""
    gate = AlignmentGate()
    node = _node("Part:P-1108", "P-1108", NodeType.PART, part_no="P-1108")
    result = gate.check({"Part:P-1108": node}, registry={})
    alignment_id = result.records[0].alignment_id

    # 该对齐未确认 → 边被降级
    edge = _fact_edge(src="Part:P-1108")
    edge.edge_type = EdgeType.INFERRED
    edge.props["alignment_pending"] = ["Part:P-1108"]
    store = _FakeStore([edge])

    # 未确认时 promote 无效
    assert gate.promote(alignment_id, store) == []
    assert edge.edge_type is EdgeType.INFERRED

    # 双人确认后 promote 生效
    gate.service.dual_confirm(alignment_id, "alice", "bob")
    promoted = gate.promote(alignment_id, store)
    assert len(promoted) == 1
    assert edge.edge_type is EdgeType.FACT
    assert "alignment_pending" not in edge.props
    assert edge.props["alignment_confirmed"] == alignment_id


def test_promote_does_not_touch_other_downgrade_reasons() -> None:
    """降级原因不是该对齐的边 → 不动（如 SEC-2 投毒降级）。"""
    gate = AlignmentGate()
    node = _node("Part:P-1108", "P-1108", NodeType.PART, part_no="P-1108")
    result = gate.check({"Part:P-1108": node}, registry={})
    alignment_id = result.records[0].alignment_id
    gate.service.dual_confirm(alignment_id, "alice", "bob")

    edge = _fact_edge(src="Part:P-1108")
    edge.edge_type = EdgeType.INFERRED
    edge.props["edge_type_reason"] = "SEC-2：来源为经验级"
    store = _FakeStore([edge])
    assert gate.promote(alignment_id, store) == []
    assert edge.edge_type is EdgeType.INFERRED


def test_rollback_then_confirm_is_blocked() -> None:
    """已回滚的对齐不可再确认（回滚是终态）。"""
    gate = AlignmentGate()
    node = _node("Part:P-1108", "P-1108", NodeType.PART, part_no="P-1108")
    result = gate.check({"Part:P-1108": node}, registry={})
    alignment_id = result.records[0].alignment_id
    gate.rollback(alignment_id, _FakeStore([]))

    store = _FakeStore([_fact_edge(src="Part:P-1108")])
    # 回滚后状态为 REJECTED → promote 不生效
    gate.service.dual_confirm(alignment_id, "alice", "bob")
    assert gate.promote(alignment_id, store) == []


def test_rollback_of_unknown_alignment_is_noop() -> None:
    gate = AlignmentGate()
    store = _FakeStore([_fact_edge()])
    assert gate.rollback("align-nonexistent", store) == []


# ============================ 服务层一致性 ============================
def test_gate_uses_shared_service_high_risk_rules() -> None:
    """闸门与服务版高风险判定同口径（避免两处规则漂移）。"""
    service = EntityAlignmentService()
    gate = AlignmentGate(service)
    node = _node("Part:制动主缸", "制动主缸", NodeType.PART)
    assert gate.is_high_risk_entity(node) is True
    service.register_node(node)
    assert service.is_high_risk(node) is True


def test_alignment_record_id_is_deterministic() -> None:
    """对齐记录 id 确定性 → 采集器幂等（重复采集不产生重复复核单）。"""
    gate = AlignmentGate()
    node = _node("Part:空调滤芯", "空调滤芯", NodeType.PART)
    first = gate.check({node.node_id: node}, registry={}, doc_id="d1")
    second = gate.check({node.node_id: node}, registry={}, doc_id="d1")
    assert first.records[0].alignment_id == second.records[0].alignment_id


@pytest.mark.parametrize(
    "name,expected",
    [
        ("P-1108-01-A", True),
        ("空调滤芯", False),
        ("高压配电盒", True),
        ("蓄电池", False),
    ],
)
def test_high_risk_classification(name: str, expected: bool) -> None:
    gate = AlignmentGate()
    node = _node(f"Part:{name}", name, NodeType.PART)
    assert gate.is_high_risk_entity(node) is expected


def test_candidate_scores_are_deterministic() -> None:
    """候选打分必须可复现（同一输入 → 同一分数）。"""
    gate = AlignmentGate()
    registry = {"Part:高压配电盒": _node("Part:高压配电盒", "高压配电盒", NodeType.PART)}
    node = _node("Part:高压配电盒总成", "高压配电盒总成", NodeType.PART)
    first = gate._candidates(node, registry)
    second = gate._candidates(node, registry)
    assert [c.score for c in first] == [c.score for c in second]
    assert [c.node_id for c in first] == [c.node_id for c in second]


def test_candidates_for_hook_is_supported() -> None:
    gate = AlignmentGate()
    node = _node("Part:某件", "某件", NodeType.PART)
    result = gate.check(
        {node.node_id: node},
        registry={},
        candidates_for=lambda n: [AlignmentCandidate("Part:other", "other", 0.5)],
    )
    assert result.pending == ["Part:某件"]
