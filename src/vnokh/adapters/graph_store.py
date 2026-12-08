"""进程内图库适配器（GraphStore 协议的实现）。

对应 TA-62 的"本地单机"形态：图拓扑存于内存 + NetworkX，落盘为 JSONL 快照。
生产环境可换成 Neo4j/Nebula 适配器，业务代码不变（NFR-8 Provider 抽象）。
"""

from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from vnokh.domain.enums import EdgeType, NodeType
from vnokh.domain.models import GraphEdge, GraphNode, GraphPath


class InMemoryGraphStore:
    """内存图库。

    特性：
    - 节点/边去重写入（按 node_id / edge_id）。
    - ``neighbors`` 支持有界跳数与 ``as_of`` 时效过滤（G-RAG-5）。
    - ``find_path`` 返回最短且置信最高的路径。
    """

    def __init__(self) -> None:
        self._nodes: dict[str, GraphNode] = {}
        self._edges: dict[str, GraphEdge] = {}
        self._out: dict[str, list[str]] = defaultdict(list)
        self._in: dict[str, list[str]] = defaultdict(list)
        self._communities: list[dict] = []

    # ---------- 写 ----------
    def upsert_nodes(self, nodes) -> None:
        for node in nodes:
            self._nodes[node.node_id] = node

    def upsert_edges(self, edges) -> None:
        for edge in edges:
            existing = self._edges.get(edge.edge_id)
            if existing is not None:
                self._out[existing.src_node].remove(existing.edge_id)
                self._in[existing.dst_node].remove(existing.edge_id)
            self._edges[edge.edge_id] = edge
            self._out[edge.src_node].append(edge.edge_id)
            self._in[edge.dst_node].append(edge.edge_id)

    # ---------- 读 ----------
    def get_node(self, node_id: str) -> GraphNode | None:
        return self._nodes.get(node_id)

    def get_nodes(self, node_ids) -> list[GraphNode]:
        return [self._nodes[nid] for nid in node_ids if nid in self._nodes]

    def all_nodes(self) -> list[GraphNode]:
        return list(self._nodes.values())

    def all_edges(self) -> list[GraphEdge]:
        return list(self._edges.values())

    def incident_edges(self, node_id: str) -> list[GraphEdge]:
        ids = set(self._out.get(node_id, [])) | set(self._in.get(node_id, []))
        return [self._edges[eid] for eid in ids if eid in self._edges]

    def neighbors(
        self,
        node_id: str,
        *,
        hops: int = 1,
        edge_types=None,
        as_of: dt.date | None = None,
        limit: int = 100,
    ) -> list[GraphEdge]:
        """有界邻域扩展，返回邻域内全部边（不含种子节点自环）。"""
        allowed = set(edge_types) if edge_types else None
        visited = {node_id}
        frontier = deque([(node_id, 0)])
        collected: list[GraphEdge] = []
        seen_edges: set[str] = set()

        while frontier:
            current, depth = frontier.popleft()
            if depth >= hops:
                continue
            for edge in self.incident_edges(current):
                if allowed is not None and edge.edge_type not in allowed:
                    continue
                if as_of is not None and not edge.is_valid_at(as_of):
                    continue
                if edge.edge_id not in seen_edges:
                    seen_edges.add(edge.edge_id)
                    collected.append(edge)
                other = edge.dst_node if edge.src_node == current else edge.src_node
                if other not in visited:
                    visited.add(other)
                    frontier.append((other, depth + 1))
            if len(collected) >= limit:
                break
        return collected[:limit]

    def find_path(
        self,
        src: str,
        dst: str,
        *,
        max_hops: int = 3,
        as_of: dt.date | None = None,
        allowed_edge_types=None,
    ) -> GraphPath | None:
        """BFS 最短路径（优先 fact 边）。"""
        if src not in self._nodes or dst not in self._nodes:
            return None
        if src == dst:
            return GraphPath(nodes=[src], edges=[], hops=0, final_confidence=1.0)

        allowed = set(allowed_edge_types) if allowed_edge_types else None
        queue: deque[tuple[str, list[GraphEdge], frozenset[str]]] = deque([(src, [], frozenset({src}))])
        while queue:
            current, edges, visited = queue.popleft()
            if len(edges) >= max_hops:
                continue
            candidates = sorted(
                self.incident_edges(current),
                key=lambda e: (e.edge_type is not EdgeType.FACT, -e.confidence),
            )
            for edge in candidates:
                if allowed is not None and edge.edge_type not in allowed:
                    continue
                if as_of is not None and not edge.is_valid_at(as_of):
                    continue
                other = edge.dst_node if edge.src_node == current else edge.src_node
                if other in visited:
                    continue
                new_edges = [*edges, edge]
                if other == dst:
                    conf = 1.0
                    for e in new_edges:
                        conf *= min(e.confidence, e.provenance.confidence)
                    return GraphPath(
                        nodes=[src, *[e.dst_node if e.src_node != dst else e.src_node for e in new_edges]],
                        edges=new_edges,
                        hops=len(new_edges),
                        final_confidence=round(conf, 6),
                    )
                queue.append((other, new_edges, visited | {other}))
        return None

    def search_by_label(self, label: NodeType, key: str, value: str) -> list[GraphNode]:
        return [
            node
            for node in self._nodes.values()
            if node.node_type == label and str(node.props.get(key, "")) == value
        ]

    def communities(self) -> list[dict]:
        return list(self._communities)

    def set_communities(self, communities: list[dict]) -> None:
        self._communities = communities

    def health(self) -> bool:
        return True

    # ---------- 持久化 ----------
    def snapshot(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "nodes": [n.model_dump(mode="json") for n in self._nodes.values()],
            "edges": [e.model_dump(mode="json") for e in self._edges.values()],
            "communities": self._communities,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> InMemoryGraphStore:
        store = cls()
        path = Path(path)
        if not path.exists():
            return store
        payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        store.upsert_nodes([GraphNode.model_validate(n) for n in payload.get("nodes", [])])
        store.upsert_edges([GraphEdge.model_validate(e) for e in payload.get("edges", [])])
        store.set_communities(payload.get("communities", []))
        return store
