"""M1 图谱构建流水线单元测试（状态机 + 四库同步 + 增量构建 + 边时效）。"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.adapters.fake_models import FakeEmbedder
from vnokh.adapters.graph_store import InMemoryGraphStore
from vnokh.adapters.memory_stores import (
    InMemoryKeywordStore,
    InMemoryMetaStore,
    InMemoryVectorStore,
)
from vnokh.domain.enums import AuthorityRank, DocumentStatus, EdgeType
from vnokh.domain.models import DocType, Document, SecLevel
from vnokh.services.pipeline import (
    ALLOWED_TRANSITIONS,
    GraphBuilder,
    PipelineError,
    StoreSyncPipeline,
    check_transition,
)

REPAIR_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

表 1-1 紧固扭矩
序号 | 部位 | 扭矩
1 | 上盖 | 45 N·m
2 | 下盖 | 30 N·m

故障码 P0300 表示失火。
故障现象：发动机抖动
"""


def _doc(status: DocumentStatus = DocumentStatus.DRAFTING, version: int = 1) -> Document:
    return Document(
        doc_id="D1",
        version=version,
        title="维修手册",
        doc_type=DocType.REPAIR,
        status=status,
        sec_level=SecLevel.L0_PUBLIC,
        # 默认厂家维修手册（rank 5）—— 手册陈述可作事实依据
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
    )


# ============================ 状态机 ============================
def test_transition_drafting_to_quarantined_allowed() -> None:
    check_transition(DocumentStatus.DRAFTING, DocumentStatus.QUARANTINED)


def test_transition_parsing_to_extracted_allowed() -> None:
    check_transition(DocumentStatus.PARSING, DocumentStatus.EXTRACTED)


def test_illegal_transition_raises() -> None:
    """非法状态迁移必须报错 —— 不能跳过复核直接 active。"""
    with pytest.raises(PipelineError):
        check_transition(DocumentStatus.DRAFTING, DocumentStatus.ACTIVE)


def test_illegal_transition_message_is_actionable() -> None:
    with pytest.raises(PipelineError) as exc:
        check_transition(DocumentStatus.EXTRACTED, DocumentStatus.ACTIVE)
    msg = str(exc.value)
    assert "drafting" in msg or "extracted" in msg
    assert "允许" in msg


def test_terminal_state_has_no_outgoing_transitions() -> None:
    assert ALLOWED_TRANSITIONS[DocumentStatus.ARCHIVED] == frozenset()
    with pytest.raises(PipelineError):
        check_transition(DocumentStatus.ARCHIVED, DocumentStatus.ACTIVE)


def test_review_to_quarantined_allowed() -> None:
    """复核不通过 → 退回隔离区（投毒拦截，SEC-2）。"""
    check_transition(DocumentStatus.REVIEW, DocumentStatus.QUARANTINED)


# ============================ 图构建 ============================
def test_build_produces_nodes() -> None:
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert result.nodes
    assert any(n.node_type.value == "DTC" for n in result.nodes)


def test_build_produces_edges() -> None:
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert result.edges


def test_build_binds_provenance_to_every_edge() -> None:
    """G-RAG-2：每条边都有 provenance。"""
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert all(e.provenance is not None for e in result.edges)
    assert all(e.provenance.src_doc_id == "D1" for e in result.edges)


def test_fact_edges_are_fully_anchored() -> None:
    """G-RAG-2 硬要求：事实边锚定率 100%。"""
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert result.anchoring_rate == 1.0
    assert result.provenance_complete


def test_edges_have_unique_ids() -> None:
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    ids = [e.edge_id for e in result.edges]
    assert len(ids) == len(set(ids))


def test_edge_endpoints_exist_as_nodes() -> None:
    """边的两端必须是已建节点 —— 不得凭空造端点。"""
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    node_ids = {n.node_id for n in result.nodes}
    for e in result.edges:
        assert e.src_node in node_ids
        assert e.dst_node in node_ids


def test_node_carries_source_document() -> None:
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert all(n.props.get("src_doc_id") == "D1" for n in result.nodes)


def test_table_chunk_is_not_fragmented() -> None:
    """R-19：表格参数不被切碎。"""
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    texts = [c.text for c in result.chunks]
    assert any("45 N·m" in t and "30 N·m" in t for t in texts)


def test_build_emits_review_warning_for_table() -> None:
    result = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert result.warnings


def test_build_is_deterministic() -> None:
    """同一输入 → 同一产出（可测、可复现）。"""
    a = GraphBuilder().build(_doc(), REPAIR_TEXT)
    b = GraphBuilder().build(_doc(), REPAIR_TEXT)
    assert [n.node_id for n in a.nodes] == [n.node_id for n in b.nodes]
    assert len(a.edges) == len(b.edges)


def test_empty_document_produces_no_edges() -> None:
    result = GraphBuilder().build(_doc(), "完全无关的内容。")
    assert result.edges == []


# ============================ 四库同步 ============================
def _pipeline() -> StoreSyncPipeline:
    return StoreSyncPipeline(
        meta_store=InMemoryMetaStore(),
        graph_store=InMemoryGraphStore(),
        vector_store=InMemoryVectorStore(dim=1024),
        keyword_store=InMemoryKeywordStore(),
        embedder=FakeEmbedder(dim=1024),
    )


def test_ingest_syncs_all_four_stores() -> None:
    """FR-3：四库同步。"""
    pipe = _pipeline()
    result = pipe.ingest(_doc(), REPAIR_TEXT)
    assert result.chunks
    assert pipe._meta.list_documents()
    assert pipe._graph.all_nodes()
    assert pipe._graph.all_edges()
    assert pipe._vector.count() > 0
    assert pipe._keyword.count() > 0


def test_ingest_stores_document_metadata() -> None:
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    stored = pipe._meta.get_document("D1", 1)
    assert stored is not None
    assert stored.doc_type == DocType.REPAIR


def test_ingest_advances_status_machine() -> None:
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    stored = pipe._meta.get_document("D1", 1)
    assert stored.status in (DocumentStatus.ALIGNED, DocumentStatus.REVIEW)


def test_ingest_rejects_illegal_start_state() -> None:
    """状态机前置检查 —— 不能从 active 重新入库。"""
    pipe = _pipeline()
    with pytest.raises(PipelineError):
        pipe.ingest(_doc(status=DocumentStatus.ACTIVE), REPAIR_TEXT)


def test_ingest_stores_chunks() -> None:
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    assert pipe._meta.list_chunks("D1", 1)


def test_keyword_store_is_searchable_after_ingest() -> None:
    """BM25 索引确实建起来了（此前有倒排索引 bug 的前科）。"""
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    assert pipe._keyword.search("P0300", top_k=5)


def test_vector_store_is_searchable_after_ingest() -> None:
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    vector = FakeEmbedder(dim=1024).embed_query("失火")
    assert pipe._vector.search(vector, top_k=5)


# ============================ 边时效（FR-5.6 / G-RAG-5）========================
def test_invalidate_edges_sets_valid_to() -> None:
    """改版 → 旧边置失效（不删除，时效可追溯）。"""
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    as_of = dt.date(2027, 1, 1)
    invalidated = pipe.invalidate_edges_for_doc("D1", as_of=as_of)
    assert invalidated
    for edge in pipe._graph.all_edges():
        if edge.edge_id in invalidated:
            assert edge.valid_to == as_of


def test_invalidate_is_idempotent() -> None:
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    as_of = dt.date(2027, 1, 1)
    first = pipe.invalidate_edges_for_doc("D1", as_of=as_of)
    second = pipe.invalidate_edges_for_doc("D1", as_of=as_of)
    assert first
    assert second == []


def test_invalidate_leaves_other_docs_untouched() -> None:
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    other = Document(
        doc_id="D2",
        version=1,
        title="其他",
        doc_type=DocType.REPAIR,
        status=DocumentStatus.DRAFTING,
    )
    pipe.ingest(other, "故障码 P0301 表示失火。")
    pipe.invalidate_edges_for_doc("D1", as_of=dt.date(2026, 12, 1))
    for edge in pipe._graph.all_edges():
        if edge.provenance.src_doc_id == "D2":
            assert edge.valid_to is None


def test_incremental_rebuild_creates_new_valid_from() -> None:
    """FR-5.7：增量重建 → 新边 valid_from = as_of。"""
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    as_of = dt.date(2027, 1, 1)
    result = pipe.incremental_rebuild(
        _doc(version=2), REPAIR_TEXT, as_of=as_of
    )
    assert result.edges
    assert all(e.valid_from == as_of for e in result.edges)


def test_incremental_rebuild_does_not_recompute_unaffected() -> None:
    """只重算受影响子图 —— 范围外的边不重建。"""
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    as_of = dt.date(2027, 1, 1)
    result = pipe.incremental_rebuild(
        _doc(version=2), REPAIR_TEXT, as_of=as_of, affected_node_ids=["Part:不存在的件"]
    )
    assert result.edges == []


def test_old_edges_remain_queryable_after_invalidation() -> None:
    """时效可追溯：失效边仍在库中，只是不再 active。"""
    pipe = _pipeline()
    pipe.ingest(_doc(), REPAIR_TEXT)
    pipe.invalidate_edges_for_doc("D1", as_of=dt.date(2026, 12, 1))
    assert pipe._graph.all_edges()


# ============================ 边分型贯通 ============================
def test_temporal_edges_exist_for_supersede() -> None:
    text = "件号 P-1108-01-A 取代 P-1108-01-B。"
    result = GraphBuilder().build(_doc(), text)
    assert any(e.edge_type is EdgeType.TEMPORAL for e in result.edges)


def test_inferred_edges_exist_for_causal() -> None:
    text = "故障现象：加速踏板无响应，由真空管路泄漏引起"
    result = GraphBuilder().build(_doc(), text)
    assert any(e.edge_type is EdgeType.INFERRED for e in result.edges)


def test_fact_edges_exist_for_explicit_statement() -> None:
    text = "故障码 P0300 表示失火。故障现象：发动机抖动"
    result = GraphBuilder().build(_doc(), text)
    assert any(e.edge_type is EdgeType.FACT for e in result.edges)
