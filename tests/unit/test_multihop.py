"""G-RAG-3 有界多跳推理引擎单元测试。"""

from __future__ import annotations

import datetime as dt

from tests.conftest import make_edge
from vnokh.adapters.graph_store import InMemoryGraphStore
from vnokh.domain.enums import EdgeType, NodeType, RelationType
from vnokh.domain.models import GraphNode
from vnokh.services.multihop import (
    BoundedMultiHopReasoner,
    MultiHopConfig,
    build_fact_chain,
)


def _chain_store(length: int) -> InMemoryGraphStore:
    """构造一条 length 边的链：n0 -e1- n1 -e2- n2 ... """
    store = InMemoryGraphStore()
    store.upsert_nodes(
        [GraphNode(node_id=f"n{i}", node_type=NodeType.CAUSE, name=f"n{i}") for i in range(length + 1)]
    )
    store.upsert_edges(
        [make_edge(f"e{i}", f"n{i}", f"n{i + 1}", RelationType.CAUSED_BY) for i in range(length)]
    )
    return store


# ---------- 跳数上限（G-RAG-3） ----------
def test_max_hops_is_enforced() -> None:
    store = _chain_store(6)
    reasoner = BoundedMultiHopReasoner(store, MultiHopConfig(max_hops=3))
    paths = reasoner.expand(["n0"])
    assert paths
    assert max(p.hops for p in paths) <= 3


def test_max_hops_configurable_but_capped_by_config() -> None:
    store = _chain_store(6)
    reasoner = BoundedMultiHopReasoner(store, MultiHopConfig(max_hops=3))
    # 请求 5 跳，但配置上限为 3
    paths = reasoner.expand(["n0"], hops=5)
    assert max(p.hops for p in paths) <= 3


def test_zero_hops_returns_nothing() -> None:
    store = _chain_store(3)
    reasoner = BoundedMultiHopReasoner(store, MultiHopConfig(max_hops=0))
    assert reasoner.expand(["n0"]) == []


# ---------- 置信度衰减（G-RAG-3） ----------
def test_confidence_decays_per_hop() -> None:
    store = _chain_store(4)
    reasoner = BoundedMultiHopReasoner(store, MultiHopConfig(decay=0.5, min_confidence=0.0))
    paths = {p.hops: p for p in reasoner.expand(["n0"])}
    assert paths[1].final_confidence > paths[2].final_confidence > paths[3].final_confidence


def test_low_confidence_paths_are_dropped() -> None:
    store = InMemoryGraphStore()
    store.upsert_nodes([GraphNode(node_id="a", node_type="Cause", name="a"),
                         GraphNode(node_id="b", node_type="Cause", name="b")])
    store.upsert_edges([make_edge("e", "a", "b", RelationType.CAUSED_BY, confidence=0.1)])
    reasoner = BoundedMultiHopReasoner(store, MultiHopConfig(min_confidence=0.5))
    assert reasoner.expand(["a"]) == []


def test_paths_below_min_confidence_are_filtered() -> None:
    store = _chain_store(5)
    reasoner = BoundedMultiHopReasoner(store, MultiHopConfig(decay=0.5, min_confidence=0.2))
    for path in reasoner.expand(["n0"]):
        assert path.final_confidence >= 0.2


# ---------- 边分型（G-RAG-1） ----------
def test_inferred_edges_are_marked_in_path() -> None:
    store = InMemoryGraphStore()
    store.upsert_nodes([GraphNode(node_id="a", node_type="Cause", name="a"),
                         GraphNode(node_id="b", node_type="Cause", name="b")])
    store.upsert_edges([
        make_edge("e-inferred", "a", "b", RelationType.INFERRED_LINK, edge_type=EdgeType.INFERRED),
    ])
    reasoner = BoundedMultiHopReasoner(store)
    paths = reasoner.expand(["a"])
    assert paths
    assert paths[0].contains_inferred is True
    assert paths[0].is_fact_path is False
    assert reasoner.classify_path(paths[0]) == "inferred"


def test_fact_path_is_classified_as_fact() -> None:
    store = InMemoryGraphStore()
    store.upsert_nodes([GraphNode(node_id="a", node_type="Cause", name="a"),
                         GraphNode(node_id="b", node_type="Cause", name="b")])
    store.upsert_edges([make_edge("e", "a", "b", RelationType.CAUSED_BY, edge_type=EdgeType.FACT)])
    reasoner = BoundedMultiHopReasoner(store)
    paths = reasoner.expand(["a"])
    assert paths[0].is_fact_path is True
    assert reasoner.classify_path(paths[0]) == "fact"


def test_inferred_edges_can_be_excluded_entirely() -> None:
    store = InMemoryGraphStore()
    store.upsert_nodes([GraphNode(node_id="a", node_type="Cause", name="a"),
                         GraphNode(node_id="b", node_type="Cause", name="b")])
    store.upsert_edges([
        make_edge("e-inf", "a", "b", RelationType.INFERRED_LINK, edge_type=EdgeType.INFERRED),
    ])
    reasoner = BoundedMultiHopReasoner(
        store, MultiHopConfig(allowed_edge_types=(EdgeType.FACT, EdgeType.TEMPORAL))
    )
    assert reasoner.expand(["a"]) == []


# ---------- 时效过滤（G-RAG-5） ----------
def test_expired_edges_are_excluded_by_as_of() -> None:
    store = InMemoryGraphStore()
    store.upsert_nodes([GraphNode(node_id="a", node_type="Cause", name="a"),
                         GraphNode(node_id="b", node_type="Cause", name="b")])
    store.upsert_edges([
        make_edge("e-old", "a", "b", RelationType.CAUSED_BY,
                  valid_from=dt.date(2020, 1, 1), valid_to=dt.date(2021, 1, 1)),
    ])
    reasoner = BoundedMultiHopReasoner(store)
    assert reasoner.expand(["a"], as_of=dt.date(2022, 1, 1)) == []
    assert reasoner.expand(["a"], as_of=dt.date(2020, 6, 1))


# ---------- 定向寻路 ----------
def test_find_path_returns_shortest_path(graph_store: InMemoryGraphStore) -> None:
    reasoner = BoundedMultiHopReasoner(graph_store)
    path = reasoner.find_path("s-insulation", "pr-replace-pdu")
    assert path is not None
    assert path.hops == 3
    assert path.nodes[0] == "s-insulation"
    assert path.nodes[-1] == "pr-replace-pdu"


def test_find_path_respects_max_hops(graph_store: InMemoryGraphStore) -> None:
    reasoner = BoundedMultiHopReasoner(graph_store, MultiHopConfig(max_hops=2))
    assert reasoner.find_path("s-insulation", "pr-replace-pdu") is None


def test_find_path_to_same_node() -> None:
    store = _chain_store(1)
    reasoner = BoundedMultiHopReasoner(store)
    path = reasoner.find_path("n0", "n0")
    assert path is not None
    assert path.hops == 0


def test_find_path_unknown_node_returns_none(graph_store: InMemoryGraphStore) -> None:
    reasoner = BoundedMultiHopReasoner(graph_store)
    assert reasoner.find_path("nope", "pr-replace-pdu") is None


# ---------- 图→文线性化（FR-7.4） ----------
def test_build_fact_chain_linearizes_path(graph_store: InMemoryGraphStore) -> None:
    reasoner = BoundedMultiHopReasoner(graph_store)
    path = reasoner.find_path("s-insulation", "c-isolation")
    assert path is not None
    chain = build_fact_chain(path)
    assert "s-insulation" in chain
    assert "MANIFESTS_AS" in chain
    assert "d-p0afa" in chain


def test_build_fact_chain_empty_path() -> None:
    from vnokh.domain.models import GraphPath

    assert build_fact_chain(GraphPath(nodes=["a"], edges=[], hops=0, final_confidence=1.0)) == ""


# ---------- 环防护 ----------
def test_cycles_do_not_loop_forever() -> None:
    store = InMemoryGraphStore()
    store.upsert_nodes([GraphNode(node_id="a", node_type="Cause", name="a"),
                         GraphNode(node_id="b", node_type="Cause", name="b")])
    store.upsert_edges([
        make_edge("e1", "a", "b", RelationType.CAUSED_BY),
        make_edge("e2", "b", "a", RelationType.CAUSED_BY),
    ])
    reasoner = BoundedMultiHopReasoner(store)
    paths = reasoner.expand(["a"])
    assert len(paths) <= 5  # 有界，不无限展开
