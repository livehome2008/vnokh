"""G-RAG-3 有界多跳推理引擎。

三条硬约束：
1. ``max_hops`` 上限（默认 3，配置化）——禁止无界图遍历。
2. 每跳置信度衰减——低于阈值立即停止。
3. ``inferred`` 边仅用于召回扩展，不得作为结论依据（G-RAG-1）。

参考 PRD 6.10 图、多跳检索推理流程与 NFR-10。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from vnokh.domain.enums import EdgeType
from vnokh.domain.models import GraphEdge, GraphPath
from vnokh.ports.protocols import GraphStore

#: 默认最大跳数（G-RAG-3）
DEFAULT_MAX_HOPS = 3
#: 每跳置信度衰减因子
DEFAULT_DECAY = 0.75
#: 结论置信度阈值，低于则停止推理
DEFAULT_MIN_CONFIDENCE = 0.35


@dataclass(frozen=True, slots=True)
class MultiHopConfig:
    max_hops: int = DEFAULT_MAX_HOPS
    decay: float = DEFAULT_DECAY
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    #: 允许参与推理的边型；inferred 可用于扩展但会被标记
    allowed_edge_types: tuple[EdgeType, ...] = (
        EdgeType.FACT,
        EdgeType.TEMPORAL,
        EdgeType.INFERRED,
    )
    #: 边级最低置信度，低于则不参与推理
    min_edge_confidence: float = 0.3
    #: 单次推理的最大结果路径数
    max_paths: int = 20


class BoundedMultiHopReasoner:
    """有界 BFS + 置信度衰减的多跳推理器。"""

    def __init__(self, store: GraphStore, config: MultiHopConfig | None = None) -> None:
        self._store = store
        self._config = config or MultiHopConfig()

    @property
    def config(self) -> MultiHopConfig:
        return self._config

    def expand(
        self,
        node_ids: list[str],
        *,
        as_of: dt.date | None = None,
        hops: int | None = None,
    ) -> list[GraphPath]:
        """从种子节点做有界邻域扩展，返回候选路径。

        每条路径的 ``final_confidence`` 为逐跳衰减后的乘积。
        """
        max_hops = min(hops if hops is not None else self._config.max_hops, self._config.max_hops)
        if max_hops <= 0:
            return []

        results: list[GraphPath] = []
        for seed in node_ids:
            results.extend(self._expand_from(seed, max_hops, as_of))

        results.sort(key=lambda p: (-p.final_confidence, p.hops))
        return results[: self._config.max_paths]

    def _expand_from(self, seed: str, max_hops: int, as_of: dt.date | None) -> list[GraphPath]:
        paths: list[GraphPath] = []
        # (当前节点, 路径边, 累积置信度, 访问过的节点集合)
        frontier: list[tuple[str, list[GraphEdge], float, frozenset[str]]] = [
            (seed, [], 1.0, frozenset({seed}))
        ]

        for _hop in range(max_hops):
            next_frontier: list[tuple[str, list[GraphEdge], float, frozenset[str]]] = []
            for node, edges, conf, visited in frontier:
                for edge in self._usable_edges(node, as_of):
                    target = edge.dst_node if edge.src_node == node else edge.src_node
                    if target in visited:
                        continue
                    edge_conf = min(edge.confidence, edge.provenance.confidence)
                    if edge_conf < self._config.min_edge_confidence:
                        continue
                    new_conf = conf * self._config.decay * edge_conf
                    new_edges = [*edges, edge]
                    new_visited = visited | {target}
                    paths.append(
                        GraphPath(
                            nodes=[seed, *[self._other_end(e, node) for e in new_edges]],
                            edges=new_edges,
                            hops=len(new_edges),
                            final_confidence=round(new_conf, 6),
                        )
                    )
                    next_frontier.append((target, new_edges, new_conf, new_visited))
            frontier = next_frontier
            if not frontier:
                break

        return [p for p in paths if p.final_confidence >= self._config.min_confidence]

    def _usable_edges(self, node_id: str, as_of: dt.date | None) -> list[GraphEdge]:
        edges = self._store.incident_edges(node_id)
        allowed = self._config.allowed_edge_types
        result: list[GraphEdge] = []
        for edge in edges:
            if edge.edge_type not in allowed:
                continue
            if as_of is not None and not edge.is_valid_at(as_of):
                continue
            result.append(edge)
        return result

    @staticmethod
    def _other_end(edge: GraphEdge, node_id: str) -> str:
        return edge.dst_node if edge.src_node == node_id else edge.src_node

    def find_path(
        self,
        src: str,
        dst: str,
        *,
        max_hops: int | None = None,
        as_of: dt.date | None = None,
    ) -> GraphPath | None:
        """定向寻路（API-3）。超跳数或置信不足时返回带 ``truncated`` 的路径。"""
        limit = min(max_hops if max_hops is not None else self._config.max_hops, self._config.max_hops)
        if limit <= 0:
            return None
        return self._store.find_path(
            src,
            dst,
            max_hops=limit,
            as_of=as_of,
            allowed_edge_types=self._config.allowed_edge_types,
        )

    def classify_path(self, path: GraphPath) -> str:
        """路径分类（PRD 6.10）：fact 路径 → 可作结论；inferred 路径 → 标注推断。"""
        if path.contains_inferred:
            return "inferred"
        return "fact"


def build_fact_chain(path: GraphPath) -> str:
    """把事实路径线性化为"关系链"文本（FR-7.4 图→文装配）。

    **推断边必须显式标注**（G-RAG-1）—— 关系链会原样进入 LLM 上下文，
    如果链上有一条 inferred 边却看不出来，LLM 就会把它当手册原文引用，
    最终答案也就不再带推断声明 —— 出口网关也就无从校验。

    标注方式：在推断边的关系名上打 ``(推断)`` 标记，如
    ``p-1 -[INFERRED_LINK(推断)]-> v-1``。
    """
    if not path.edges:
        return ""
    parts: list[str] = [path.nodes[0]]
    for edge in path.edges:
        previous = parts[-1]
        marker = "(推断)" if edge.edge_type is EdgeType.INFERRED else ""
        relation = f"{edge.relation.value}{marker}"
        if edge.src_node == previous:
            parts.extend([f"-[{relation}]->", edge.dst_node])
        else:
            parts.extend([f"<-[{relation}]-", edge.src_node])
    return " ".join(parts)
