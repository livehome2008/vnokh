"""共享测试夹具。"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.adapters.graph_store import InMemoryGraphStore
from vnokh.domain.enums import (
    AuthorityRank,
    DocType,
    EdgeType,
    ExtractionMethod,
    NodeType,
    RelationType,
    SecLevel,
)
from vnokh.domain.models import (
    Chunk,
    Document,
    GraphEdge,
    GraphNode,
    ParamCard,
    Provenance,
    Variant,
)


@pytest.fixture(autouse=True)
def _isolated_audit_db(tmp_path_factory, monkeypatch) -> None:
    """把审计库指向临时目录（SEC-8 持久化后端）。

    否则测试会把审计写进仓库里的 ``data/audit.db`` —— 污染工作区，
    且不同测试之间互相污染（计数断言会飘）。
    """
    db = tmp_path_factory.mktemp("audit") / "audit.db"
    monkeypatch.setenv("VNOKH_AUDIT_DB_PATH", str(db))


@pytest.fixture
def as_of() -> dt.date:
    return dt.date(2026, 12, 1)


@pytest.fixture
def variant() -> Variant:
    return Variant(
        brand="星河",
        model="X5",
        model_year=2022,
        variant="旗舰",
        powertrain="纯电",
        market="中国",
    )


@pytest.fixture
def other_variant() -> Variant:
    return Variant(
        brand="星河",
        model="X5",
        model_year=2023,
        variant="旗舰",
        powertrain="纯电",
        market="中国",
    )


def make_provenance(
    doc_id: str = "doc-repair-001",
    version: int = 1,
    chunk_uid: str = "chunk-0001",
    confidence: float = 0.95,
) -> Provenance:
    return Provenance(
        src_doc_id=doc_id,
        src_version=version,
        chunk_uid=chunk_uid,
        extraction_method=ExtractionMethod.LLM,
        confidence=confidence,
    )


def make_edge(
    edge_id: str,
    src: str,
    dst: str,
    relation: RelationType = RelationType.CAUSED_BY,
    edge_type: EdgeType = EdgeType.FACT,
    *,
    valid_from: dt.date = dt.date(2020, 1, 1),
    valid_to: dt.date | None = None,
    confidence: float = 0.95,
    prov_confidence: float = 0.95,
    doc_id: str = "doc-repair-001",
) -> GraphEdge:
    return GraphEdge(
        edge_id=edge_id,
        src_node=src,
        dst_node=dst,
        relation=relation,
        edge_type=edge_type,
        provenance=make_provenance(doc_id=doc_id, confidence=prov_confidence),
        valid_from=valid_from,
        valid_to=valid_to,
        confidence=confidence,
    )


@pytest.fixture
def graph_store() -> InMemoryGraphStore:
    """构型 → 部件 → 症状 → DTC → 根因 → 工序 的样例子图。"""
    store = InMemoryGraphStore()
    nodes = [
        GraphNode(node_id="v-x5-2022", node_type=NodeType.VARIANT, name="X5 2022旗舰",
                  props={"variant_id": "v-x5-2022"}),
        GraphNode(node_id="p-pdu", node_type=NodeType.PART, name="高压配电盒 PDU"),
        GraphNode(node_id="s-insulation", node_type=NodeType.SYMPTOM, name="加速无力"),
        GraphNode(node_id="d-p0afa", node_type=NodeType.DTC, name="P0AFA"),
        GraphNode(node_id="c-isolation", node_type=NodeType.CAUSE, name="高压系统绝缘阻值低"),
        GraphNode(node_id="pr-replace-pdu", node_type=NodeType.PROCEDURE, name="更换高压配电盒"),
    ]
    store.upsert_nodes(nodes)
    store.upsert_edges([
        make_edge("e-1", "v-x5-2022", "p-pdu", RelationType.HAS_SYSTEM),
        make_edge("e-2", "s-insulation", "d-p0afa", RelationType.MANIFESTS_AS),
        make_edge("e-3", "d-p0afa", "c-isolation", RelationType.CAUSED_BY),
        make_edge("e-4", "c-isolation", "pr-replace-pdu", RelationType.RESOLVED_BY),
    ])
    return store


@pytest.fixture
def sample_document() -> Document:
    return Document(
        doc_id="doc-repair-001",
        version=1,
        title="X5 2022 款维修手册 · 高压系统",
        doc_type=DocType.REPAIR,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
        authority_family="fam-procedure-pdu",
        sec_level=SecLevel.L1_INTERNAL,
        brands=["星河"],
        models=["X5"],
        model_years=[2022],
        parse_confidence=0.97,
    )


@pytest.fixture
def sample_chunk() -> Chunk:
    return Chunk(
        chunk_uid="chunk-0001",
        doc_id="doc-repair-001",
        version=1,
        strategy="table",
        text="高压配电盒紧固扭矩为 25 N·m，冷却液加注量 2.5 L。",
        ordinal=0,
    )


@pytest.fixture
def param_card() -> ParamCard:
    return ParamCard(
        param_id="param-torque-pdu",
        name="高压配电盒紧固扭矩",
        value="25",
        unit="N·m",
        variant_id="v-x5-2022",
        batch_from=dt.date(2021, 1, 1),
        batch_to=dt.date(2022, 12, 31),
        source_chunk="chunk-0001",
        source_doc_id="doc-repair-001",
    )
