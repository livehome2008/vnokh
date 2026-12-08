"""FR-5.5 社区检测与 G-RAG-6 拦截 —— 集成测试。

**核心断言**：

1. 流水线能检测出社区并写回图谱；
2. 社区摘要**不能**作为答案依据 —— 出口网关会拦截（G-RAG-6）；
3. 社区 → 成员的边**永远是 inferred**（G-RAG-1）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes
from vnokh.domain.enums import EdgeType, NodeType

pytestmark = pytest.mark.integration

REPAIR_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

表 1-1 高压配电盒紧固扭矩
项目 | 扭矩值 | 备注
配电盒螺栓 | 25 Nm | 使用专用工具

步骤 1. 断开高压电源并等待 5 分钟。
步骤 2. 使用专用工具紧固配电盒螺栓至 25 Nm。

第二章 制动系统
制动主缸由缸体与活塞组成。
制动管路连接制动主缸与制动软管。
制动软管连接制动管路与制动卡钳。
"""


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    monkeypatch.setenv("VNOKH_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def seeded(client: TestClient) -> TestClient:
    r = client.post(
        "/v1/docs/parse",
        json={"doc_id": "d1", "title": "维修手册", "content": REPAIR_TEXT, "build": True},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert r.status_code == 200, r.text
    return client


class TestCommunityBuild:
    def test_build_endpoint_returns_communities(self, seeded: TestClient) -> None:
        r = seeded.post("/v1/graph/communities", json={"write": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["community_count"] >= 1
        assert body["communities"]

    def test_communities_marked_summary_only(self, seeded: TestClient) -> None:
        r = seeded.post("/v1/graph/communities", json={"write": True})
        for c in r.json()["communities"]:
            assert c["summary_only"] is True
            assert c["summary"]  # 摘要已生成

    def test_community_nodes_written_to_graph(self, seeded: TestClient) -> None:
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        community_nodes = [
            n for n in st.graph.all_nodes() if n.node_type is NodeType.COMMUNITY
        ]
        assert community_nodes
        for n in community_nodes:
            assert n.props["summary_only"] is True

    def test_membership_edges_are_inferred(self, seeded: TestClient) -> None:
        """★ G-RAG-1：社区归属边绝不能是 fact。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        comm_edges = [
            e
            for e in st.graph.all_edges()
            if e.props.get("summary_only") is True
        ]
        assert comm_edges
        for e in comm_edges:
            assert e.edge_type is EdgeType.INFERRED

    def test_membership_edges_have_provenance(self, seeded: TestClient) -> None:
        """★ G-RAG-2：边必须可溯源。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        comm_edges = [e for e in st.graph.all_edges() if e.props.get("summary_only") is True]
        for e in comm_edges:
            assert e.provenance is not None
            assert e.provenance.chunk_uid != "unknown"

    def test_orchestrator_index_refreshed(self, seeded: TestClient) -> None:
        """社区写库后必须刷新编排器索引 —— 否则 G-RAG-6 拦截失效。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        assert len(st.orchestrator.community_index.communities) >= 1

    def test_graph_change_audited(self, seeded: TestClient) -> None:
        """SEC-8：社区构建属于图谱变更，必须留痕。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        records = st.observability.audit.records()
        actions = [
            r.action
            for r in records
            if r.category == "graph_change"
        ]
        assert "build_communities" in actions

    def test_list_endpoint_returns_communities(self, seeded: TestClient) -> None:
        seeded.post("/v1/graph/communities", json={"write": True})
        r = seeded.get("/v1/graph/communities")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] >= 1
        for c in body["communities"]:
            assert c["summary_only"] is True

    def test_write_false_does_not_persist(self, seeded: TestClient) -> None:
        seeded.post("/v1/graph/communities", json={"write": False})
        st = seeded.app.state.vnokh
        community_nodes = [
            n for n in st.graph.all_nodes() if n.node_type is NodeType.COMMUNITY
        ]
        assert not community_nodes


class TestGRag6Interception:
    """G-RAG-6：社区摘要仅用于导航，不作依据。"""

    def test_gateway_blocks_when_edge_cites_community(self, seeded: TestClient) -> None:
        """引用边指向社区节点 → 出口网关必须 BLOCK。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        from vnokh.domain.models import GraphEdge, Provenance

        comm_node = next(n for n in st.graph.all_nodes() if n.node_type is NodeType.COMMUNITY)
        other = next(
            n for n in st.graph.all_nodes() if n.node_type is not NodeType.COMMUNITY
        )
        # 造一条指向社区节点的边，模拟"答案依据链里有社区"
        edge = GraphEdge(
            edge_id="comm-cite",
            src_node=other.node_id,
            dst_node=comm_node.node_id,
            relation=__import__(
                "vnokh.domain.enums", fromlist=["RelationType"]
            ).RelationType.INFERRED_LINK,
            edge_type=EdgeType.INFERRED,
            provenance=Provenance(
                src_doc_id="d1",
                src_version=1,
                chunk_uid="c1",
                extraction_method="rule",
                confidence=0.5,
            ),
            valid_from=__import__("datetime").date(2022, 1, 1),
            props={"summary_only": True},
        )
        detected = st.orchestrator._detect_community_summary_citation(
            "答案正文", [edge], _empty_recall()
        )
        assert detected is True

    def test_gateway_blocks_when_answer_quotes_summary(self, seeded: TestClient) -> None:
        """★ 答案正文抄了社区摘要 → 必须检出（最危险的一条路径）。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        index = st.orchestrator.community_index
        assert index.communities
        summary = index.communities[0].summary
        assert summary
        detected = st.orchestrator._detect_community_summary_citation(
            f"根据知识库：{summary}", [], _empty_recall()
        )
        assert detected is True

    def test_normal_answer_not_flagged(self, seeded: TestClient) -> None:
        """普通答案不得被误判 —— 误报会阻断正常问答。"""
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        detected = st.orchestrator._detect_community_summary_citation(
            "高压配电盒紧固扭矩为 25 Nm，依据 OEM 维修手册。",
            [],
            _empty_recall(),
        )
        assert detected is False

    def test_community_summary_cite_blocked_metric(self, seeded: TestClient) -> None:
        seeded.post("/v1/graph/communities", json={"write": True})
        st = seeded.app.state.vnokh
        metrics = st.observability.metrics.render()
        assert "vnokh_community_summary_cite_blocked_count" in metrics


def _empty_recall():
    from vnokh.services.retrieval import RecallResult

    return RecallResult()
