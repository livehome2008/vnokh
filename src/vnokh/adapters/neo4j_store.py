"""Neo4j 图库适配器（TA-62）。

与 ``InMemoryGraphStore`` 实现同一 ``GraphStore`` 协议，业务代码无感知切换。
Cypher 查询走**模板化**参数绑定，绝不拼接（SEC-6 SQL/Cypher 铁律）。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from typing import Any

from vnokh.domain.enums import EdgeType, NodeType, RelationType
from vnokh.domain.models import GraphEdge, GraphNode, GraphPath, Provenance

#: 边属性白名单 —— 只有这些属性可以写入图库
EDGE_PROPERTY_WHITELIST: frozenset[str] = frozenset(
    {
        "edge_id",
        "edge_type",
        "relation",
        "src_doc_id",
        "src_version",
        "chunk_uid",
        "extraction_method",
        "confidence",
        "valid_from",
        "valid_to",
        "edge_confidence",
        "src_node",
        "dst_node",
    }
)

#: 节点标签白名单（SEC-6 DENY_NODE_LABELS 的正面清单）
NODE_LABEL_WHITELIST: frozenset[str] = frozenset(n.value for n in NodeType)

#: 禁止写入图库的敏感节点标签（SEC-6 / SEC-9）
DENY_NODE_LABELS: frozenset[str] = frozenset(
    {"SecretKey", "BmsStrategy", "UnreleasedRecall", "VinOwner"}
)


class Neo4jGraphStore:
    """Neo4j Community 图库适配器。"""

    def __init__(self, uri: str, user: str, password: str, database: str = "neo4j") -> None:
        from neo4j import GraphDatabase  # 延迟导入：本地内存形态无需该依赖

        self._driver = GraphDatabase.driver(uri, auth=(user, password))
        self._database = database

    # ---------- 写 ----------
    def upsert_nodes(self, nodes: Iterable[GraphNode]) -> None:
        rows = []
        for node in nodes:
            raw_type = node.node_type
            label = raw_type.value if isinstance(raw_type, NodeType) else str(raw_type)
            if label not in NODE_LABEL_WHITELIST:
                raise ValueError(f"非法节点标签：{label}")
            rows.append(
                {
                    "node_id": node.node_id,
                    "label": label,
                    "node_type": label,
                    "name": node.name,
                    "label_text": node.label,
                    "props": node.props,
                    "sec_level": int(node.sec_level),
                    "alignment_status": node.alignment_status.value,
                }
            )
        if not rows:
            return
        with self._driver.session(database=self._database) as session:
            session.run(
                """
                UNWIND $rows AS row
                MERGE (n:Entity {node_id: row.node_id})
                SET n += row.props,
                    n.name = row.name,
                    n.node_type = row.node_type,
                    n.label_text = row.label_text,
                    n.sec_level = row.sec_level,
                    n.alignment_status = row.alignment_status
                WITH n, row
                CALL apoc.create.addLabels(n, [row.label]) YIELD node
                RETURN count(node)
                """,
                rows=rows,
            )

    def upsert_edges(self, edges: Iterable[GraphEdge]) -> None:
        rows = []
        for edge in edges:
            props = edge.provenance.model_dump(mode="json")
            props.update(
                {
                    "edge_id": edge.edge_id,
                    "edge_type": edge.edge_type.value,
                    "relation": edge.relation.value,
                    "edge_confidence": edge.confidence,
                    "valid_from": edge.valid_from.isoformat(),
                    "valid_to": edge.valid_to.isoformat() if edge.valid_to else None,
                }
            )
            filtered = {k: v for k, v in props.items() if k in EDGE_PROPERTY_WHITELIST}
            # 端点 id 一并写入关系属性（Neo4j 关系本身不携带端点）
            filtered["src_node"] = edge.src_node
            filtered["dst_node"] = edge.dst_node
            rows.append(
                {
                    "edge_id": edge.edge_id,
                    "src": edge.src_node,
                    "dst": edge.dst_node,
                    "props": filtered,
                }
            )
        if not rows:
            return
        with self._driver.session(database=self._database) as session:
            session.run(
                """
                UNWIND $rows AS row
                MATCH (a:Entity {node_id: row.src}), (b:Entity {node_id: row.dst})
                MERGE (a)-[r:REL {edge_id: row.edge_id}]->(b)
                SET r += row.props
                RETURN count(r)
                """,
                rows=rows,
            )

    # ---------- 读 ----------
    def get_node(self, node_id: str) -> GraphNode | None:
        with self._driver.session(database=self._database) as session:
            record = session.run(
                "MATCH (n:Entity {node_id: $node_id}) RETURN properties(n) AS props LIMIT 1",
                node_id=node_id,
            ).single()
        return self._to_node(record["props"]) if record else None

    def get_nodes(self, node_ids: Iterable[str]) -> list[GraphNode]:
        ids = list(node_ids)
        if not ids:
            return []
        with self._driver.session(database=self._database) as session:
            records = session.run(
                "MATCH (n:Entity) WHERE n.node_id IN $ids RETURN properties(n) AS props", ids=ids
            ).data()
        return [self._to_node(r["props"]) for r in records]

    def all_nodes(self) -> list[GraphNode]:
        with self._driver.session(database=self._database) as session:
            records = session.run("MATCH (n:Entity) RETURN properties(n) AS props").data()
        return [self._to_node(r["props"]) for r in records]

    def all_edges(self) -> list[GraphEdge]:
        with self._driver.session(database=self._database) as session:
            records = session.run("MATCH ()-[r:REL]->() RETURN properties(r) AS props").data()
        return [e for e in (self._to_edge(r["props"]) for r in records) if e is not None]

    def incident_edges(self, node_id: str) -> list[GraphEdge]:
        with self._driver.session(database=self._database) as session:
            records = session.run(
                """
                MATCH (n:Entity {node_id: $node_id})-[r:REL]-()
                RETURN properties(r) AS props
                """,
                node_id=node_id,
            ).data()
        return [e for e in (self._to_edge(r["props"]) for r in records) if e is not None]

    def neighbors(
        self,
        node_id: str,
        *,
        hops: int = 1,
        edge_types: Sequence[EdgeType] | None = None,
        as_of: dt.date | None = None,
        limit: int = 100,
    ) -> list[GraphEdge]:
        allowed = [e.value for e in edge_types] if edge_types else None
        # Neo4j 不允许变量长度在 MATCH 模式中使用参数；hops 已被上层校验为 1..3，
        # 这里做白名单校验后内联（不引入注入面）。
        hop_span = self._safe_hop_span(hops)
        with self._driver.session(database=self._database) as session:
            records = session.run(
                f"""
                MATCH path = (n:Entity {{node_id: $node_id}})-[r:REL*1..{hop_span}]-()
                WHERE ALL(rel IN relationships(path)
                      WHERE ($edge_types IS NULL OR rel.edge_type IN $edge_types)
                        AND ($as_of IS NULL OR
                             (rel.valid_from <= $as_of AND (rel.valid_to IS NULL OR rel.valid_to >= $as_of))))
                UNWIND relationships(path) AS rel
                WITH DISTINCT rel
                RETURN properties(rel) AS props LIMIT $limit
                """,
                node_id=node_id,
                edge_types=allowed,
                as_of=as_of.isoformat() if as_of else None,
                limit=limit,
            ).data()
        return [e for e in (self._to_edge(r["props"]) for r in records) if e is not None]

    def find_path(
        self,
        src: str,
        dst: str,
        *,
        max_hops: int = 3,
        as_of: dt.date | None = None,
        allowed_edge_types: Sequence[EdgeType] | None = None,
    ) -> GraphPath | None:
        allowed = [e.value for e in allowed_edge_types] if allowed_edge_types else None
        hop_span = self._safe_hop_span(max_hops)
        with self._driver.session(database=self._database) as session:
            record = session.run(
                f"""
                MATCH p = shortestPath(
                  (a:Entity {{node_id: $src}})-[r:REL*..{hop_span}]-(b:Entity {{node_id: $dst}})
                )
                WHERE ALL(rel IN relationships(p)
                      WHERE ($edge_types IS NULL OR rel.edge_type IN $edge_types)
                        AND ($as_of IS NULL OR
                             (rel.valid_from <= $as_of AND (rel.valid_to IS NULL OR rel.valid_to >= $as_of))))
                RETURN p LIMIT 1
                """,
                src=src,
                dst=dst,
                edge_types=allowed,
                as_of=as_of.isoformat() if as_of else None,
            ).single()
        if record is None:
            return None
        path = record["p"]
        edges = []
        for rel in path.relationships:
            edge = self._to_edge(dict(rel.items()))
            if edge is not None:
                edges.append(edge)
        nodes = [n["node_id"] for n in path.nodes]
        conf = 1.0
        for e in edges:
            conf *= min(e.confidence, e.provenance.confidence)
        return GraphPath(
            nodes=nodes,
            edges=edges,
            hops=len(edges),
            final_confidence=round(conf, 6),
        )

    def search_by_label(self, label: NodeType, key: str, value: str) -> list[GraphNode]:
        with self._driver.session(database=self._database) as session:
            records = session.run(
                """
                MATCH (n:Entity) WHERE n[$key] = $value RETURN properties(n) AS props
                """,
                key=key,
                value=value,
            ).data()
        return [self._to_node(r["props"]) for r in records]

    def communities(self) -> list[dict]:
        with self._driver.session(database=self._database) as session:
            records = session.run("MATCH (c:Community) RETURN c").data()
        return [dict(r["c"]) for r in records]

    def health(self) -> bool:
        try:
            with self._driver.session(database=self._database) as session:
                session.run("RETURN 1").single()
            return True
        except Exception:
            return False

    def close(self) -> None:
        self._driver.close()

    # ---------- 转换 ----------
    @staticmethod
    def _safe_hop_span(hops: int) -> int:
        """把跳数收敛到 1..3（G-RAG-3 上限），返回可安全内联的整数。

        Neo4j 不允许变量长度使用参数（Parameter maps cannot be used in MATCH patterns），
        因此必须内联；这里用整数白名单保证没有注入面。
        """
        try:
            value = int(hops)
        except (TypeError, ValueError):
            value = 1
        return max(1, min(value, 3))

    @staticmethod
    def _to_node(raw: dict) -> GraphNode:
        reserved = (
            "node_id",
            "name",
            "node_type",
            "label_text",
            "sec_level",
            "alignment_status",
        )
        props = {k: v for k, v in raw.items() if k not in reserved}
        node_type = raw.get("node_type", "Entity")
        try:
            resolved = NodeType(node_type)
        except ValueError:
            resolved = NodeType.PART
        return GraphNode(
            node_id=raw["node_id"],
            node_type=resolved,
            name=raw.get("name", ""),
            label=raw.get("label_text"),
            props=props,
            sec_level=int(raw.get("sec_level", 0)),
        )

    @staticmethod
    def _to_edge(raw: Any) -> GraphEdge | None:
        """把 Neo4j Relationship（或 dict）转成领域 ``GraphEdge``。

        缺 provenance / 合法性不满足 → 返回 None（静默丢弃脏边，绝不构造非法边）。
        """
        if raw is None:
            return None
        if isinstance(raw, dict):
            props = dict(raw)
        elif hasattr(raw, "items"):
            props = dict(raw.items())
        else:
            return None
        try:
            edge_type = EdgeType(props["edge_type"])
            relation = RelationType(props["relation"])
            provenance = Provenance(
                src_doc_id=props["src_doc_id"],
                src_version=int(props["src_version"]),
                chunk_uid=props["chunk_uid"],
                extraction_method=props["extraction_method"],
                confidence=float(props["confidence"]),
            )
            return GraphEdge(
                edge_id=props["edge_id"],
                src_node=props.get("src_node", ""),
                dst_node=props.get("dst_node", ""),
                relation=relation,
                edge_type=edge_type,
                provenance=provenance,
                valid_from=dt.date.fromisoformat(props["valid_from"]),
                valid_to=(
                    dt.date.fromisoformat(props["valid_to"]) if props.get("valid_to") else None
                ),
                confidence=float(props.get("edge_confidence", props["confidence"])),
            )
        except (KeyError, ValueError, TypeError):
            return None
