"""Neo4j 图库集成测试（需要真实容器）。

运行方式::

    docker compose up -d neo4j
    pytest -m integration tests/integration/test_neo4j_store.py

未启动容器时自动跳过。
"""

from __future__ import annotations

import datetime as dt
import os

import pytest

from tests.conftest import make_edge
from vnokh.domain.enums import EdgeType, NodeType, RelationType, SecLevel
from vnokh.domain.models import GraphNode

pytest.importorskip("neo4j", reason="未安装 neo4j 驱动")

from vnokh.adapters.neo4j_store import Neo4jGraphStore  # noqa: E402

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "vnokh_local_dev")


def _neo4j_available() -> bool:
    try:
        store = Neo4jGraphStore(NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD)
        ok = store.health()
        store.close()
        return ok
    except Exception:
        return False


pytestmark = pytest.mark.integration
skip_no_neo4j = pytest.mark.skipif(
    not _neo4j_available(), reason="Neo4j 容器未启动（docker compose up -d neo4j）"
)


@pytest.fixture
def store():
    s = Neo4jGraphStore(NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD)
    with s._driver.session(database="neo4j") as session:
        session.run("MATCH (n:Entity) WHERE n.node_id STARTS WITH 'it-' DETACH DELETE n")
    yield s
    with s._driver.session(database="neo4j") as session:
        session.run("MATCH (n:Entity) WHERE n.node_id STARTS WITH 'it-' DETACH DELETE n")
    s.close()


@skip_no_neo4j
def test_upsert_and_get_node(store: Neo4jGraphStore) -> None:
    store.upsert_nodes([
        GraphNode(
            node_id="it-n1",
            node_type=NodeType.PART,
            name="高压配电盒",
            props={"variant_id": "v1"},
            sec_level=SecLevel.L1_INTERNAL,
        )
    ])
    node = store.get_node("it-n1")
    assert node is not None
    assert node.name == "高压配电盒"
    assert node.props["variant_id"] == "v1"


@skip_no_neo4j
def test_upsert_edges_and_neighbors(store: Neo4jGraphStore) -> None:
    store.upsert_nodes([
        GraphNode(node_id="it-a", node_type=NodeType.VARIANT, name="X5"),
        GraphNode(node_id="it-b", node_type=NodeType.PART, name="PDU"),
    ])
    store.upsert_edges([make_edge("it-e1", "it-a", "it-b", RelationType.HAS_SYSTEM)])
    edges = store.neighbors("it-a", hops=1, edge_types=[EdgeType.FACT])
    assert len(edges) == 1
    assert edges[0].provenance.chunk_uid


@skip_no_neo4j
def test_find_path(store: Neo4jGraphStore) -> None:
    store.upsert_nodes([
        GraphNode(node_id="it-a", node_type=NodeType.VARIANT, name="X5"),
        GraphNode(node_id="it-b", node_type=NodeType.PART, name="PDU"),
        GraphNode(node_id="it-c", node_type=NodeType.DTC, name="P0AFA"),
    ])
    store.upsert_edges([
        make_edge("it-e1", "it-a", "it-b", RelationType.HAS_SYSTEM),
        make_edge("it-e2", "it-b", "it-c", RelationType.REQUIRES_PART),
    ])
    path = store.find_path("it-a", "it-c", max_hops=3)
    assert path is not None
    assert path.hops == 2
    assert path.nodes[0] == "it-a"
    assert path.nodes[-1] == "it-c"


@skip_no_neo4j
def test_expired_edges_are_filtered_by_as_of(store: Neo4jGraphStore) -> None:
    store.upsert_nodes([
        GraphNode(node_id="it-a", node_type=NodeType.VARIANT, name="X5"),
        GraphNode(node_id="it-b", node_type=NodeType.PART, name="PDU"),
    ])
    store.upsert_edges([
        make_edge(
            "it-e-old",
            "it-a",
            "it-b",
            RelationType.HAS_SYSTEM,
            valid_from=dt.date(2020, 1, 1),
            valid_to=dt.date(2021, 1, 1),
        )
    ])
    assert store.neighbors("it-a", hops=1, as_of=dt.date(2022, 1, 1)) == []
    assert store.neighbors("it-a", hops=1, as_of=dt.date(2020, 6, 1))


@skip_no_neo4j
def test_invalid_node_label_is_rejected(store: Neo4jGraphStore) -> None:
    bad = GraphNode.model_construct(
        node_id="it-bad",
        node_type="SecretKey",
        name="x",
        props={},
        alignment_status="auto_confirmed",
        sec_level=0,
    )
    with pytest.raises(ValueError, match="非法节点标签"):
        store.upsert_nodes([bad])
