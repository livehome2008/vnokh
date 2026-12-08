"""领域模型单元测试（Schema 不变量）。"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from tests.conftest import make_edge
from vnokh.domain.enums import AuthorityRank, EdgeType, NodeType, RelationType, SecLevel
from vnokh.domain.models import (
    Chunk,
    Document,
    GraphEdge,
    GraphNode,
    ParamCard,
    Provenance,
    Variant,
    VinRange,
)


# ---------- 构型六元组（AUTO-3） ----------
def test_variant_id_is_stable_and_complete() -> None:
    v = Variant(brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国")
    assert v.variant_id == "星河-X5-2022-旗舰-纯电-中国"
    assert len(v.sextuple) == 6


def test_variant_requires_all_six_fields() -> None:
    with pytest.raises(ValidationError):
        Variant(brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电")  # type: ignore[call-arg]


def test_variant_rejects_invalid_year() -> None:
    with pytest.raises(ValidationError):
        Variant(brand="星河", model="X5", model_year=1800, variant="旗舰", powertrain="纯电", market="中国")


# ---------- provenance 强制（G-RAG-2） ----------
def test_provenance_requires_non_empty_doc_id() -> None:
    with pytest.raises(ValidationError):
        Provenance(src_doc_id="", src_version=1, chunk_uid="c1", extraction_method="llm", confidence=0.9)


def test_provenance_confidence_range() -> None:
    with pytest.raises(ValidationError):
        Provenance(src_doc_id="d", src_version=1, chunk_uid="c", extraction_method="llm", confidence=1.5)


def test_edge_requires_provenance() -> None:
    with pytest.raises(ValidationError):
        GraphEdge(
            edge_id="e1",
            src_node="a",
            dst_node="b",
            relation=RelationType.CAUSED_BY,
            edge_type=EdgeType.FACT,
            valid_from=dt.date(2020, 1, 1),
        )


# ---------- 边时效（G-RAG-5） ----------
def test_edge_rejects_inverted_validity_window() -> None:
    with pytest.raises(ValidationError):
        make_edge(
            "e1", "a", "b",
            valid_from=dt.date(2022, 1, 1),
            valid_to=dt.date(2021, 1, 1),
        )


def test_edge_is_valid_at() -> None:
    edge = make_edge("e1", "a", "b", valid_from=dt.date(2020, 1, 1), valid_to=dt.date(2021, 12, 31))
    assert edge.is_valid_at(dt.date(2020, 6, 1)) is True
    assert edge.is_valid_at(dt.date(2022, 1, 1)) is False
    assert edge.is_valid_at(dt.date(2019, 1, 1)) is False


def test_edge_without_valid_to_is_always_valid() -> None:
    edge = make_edge("e1", "a", "b")
    assert edge.is_valid_at(dt.date(2050, 1, 1)) is True


# ---------- 边分型语义（G-RAG-1） ----------
def test_only_fact_edges_are_evidence() -> None:
    fact = make_edge("e1", "a", "b", edge_type=EdgeType.FACT)
    inferred = make_edge("e2", "a", "b", edge_type=EdgeType.INFERRED)
    temporal = make_edge("e3", "a", "b", edge_type=EdgeType.TEMPORAL)
    assert fact.is_fact is True
    assert inferred.is_fact is False
    assert temporal.is_fact is False
    assert EdgeType.FACT.usable_as_evidence is True
    assert EdgeType.INFERRED.usable_as_evidence is False


# ---------- VIN 区间（O-8） ----------
def test_vin_range_covers_date() -> None:
    vr = VinRange(production_from=dt.date(2022, 1, 1), production_to=dt.date(2022, 12, 31))
    assert vr.covers(dt.date(2022, 6, 1)) is True
    assert vr.covers(dt.date(2021, 12, 31)) is False
    assert vr.covers(dt.date(2023, 1, 1)) is False


def test_vin_range_without_bounds_covers_everything() -> None:
    assert VinRange().covers(dt.date(2022, 6, 1)) is True


# ---------- 密级与效力等级 ----------
def test_sec_level_ordering() -> None:
    assert int(SecLevel.L0_PUBLIC) < int(SecLevel.L3_SECRET)


def test_authority_rank_ordering() -> None:
    assert int(AuthorityRank.LAW) < int(AuthorityRank.EXPERIENCE)
    assert AuthorityRank.LAW.label == "法律"


# ---------- 文档 ----------
def test_document_defaults_to_drafting() -> None:
    doc = Document(doc_id="d1", title="t", doc_type="manual")
    assert doc.status.value == "drafting"


def test_document_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        Document(doc_id="d1", title="t", doc_type="manual", unknown_field="x")  # type: ignore[call-arg]


# ---------- 分片 ----------
def test_chunk_requires_strategy() -> None:
    with pytest.raises(ValidationError):
        Chunk(chunk_uid="c1", doc_id="d1", version=1, strategy="")  # type: ignore[arg-type]


# ---------- 参数卡（FR-16） ----------
def test_param_card_carries_batch_range() -> None:
    card = ParamCard(
        param_id="p1",
        name="扭矩",
        value="25",
        unit="N·m",
        variant_id="v1",
        batch_from=dt.date(2021, 1, 1),
        batch_to=dt.date(2022, 12, 31),
        source_chunk="c1",
        source_doc_id="d1",
    )
    assert card.batch_from == dt.date(2021, 1, 1)
    assert card.batch_to == dt.date(2022, 12, 31)


# ---------- 节点 ----------
def test_graph_node_display_name_prefers_label() -> None:
    node = GraphNode(node_id="n1", node_type=NodeType.PART, name="PDU", label="高压配电盒")
    assert node.display_name == "高压配电盒"


def test_graph_node_display_name_falls_back_to_name() -> None:
    node = GraphNode(node_id="n1", node_type=NodeType.PART, name="PDU")
    assert node.display_name == "PDU"
