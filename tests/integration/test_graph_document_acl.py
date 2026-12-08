"""P0 安全回归：图谱派生内容必须服从**来源文档 ACL**（L4）。

背景（真实漏洞）：
    图谱节点/边是从文档里抽出来的，但权限判定只看**节点级** ACL
    （密级 + 标签 + 构型），**从不检查来源文档的 ACL**。

    后果：车主（L0 密级上限，按 PRD 9.2 与 M0-1 决议看不到任何 L1 内容）
    仍能通过问答拿到 TSB 抽出来的症状/故障码正文 ——
    因为 TSB 节点的 ``sec_level`` 是 L0，但 TSB *文档*是 L1 且
    文档类型矩阵明确禁止 OWNER 角色。

修复：``PermissionFilter.check_edge`` 增加 ``src_doc`` 参数；
      图谱节点/边/路径的对外路径一律先判来源文档 ACL。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_edge
from vnokh.api.app import build_app, register_routes
from vnokh.domain.enums import AuthorityRank, DocType, NodeType, RelationType, SecLevel
from vnokh.domain.models import Document, GraphNode

pytestmark = pytest.mark.integration

#: 一份 TSB 文档 —— L1，且文档类型矩阵明确排除 OWNER
TSB_DOC = Document(
    doc_id="tsb-brake",
    version=1,
    title="X5 制动系统技术服务通报",
    doc_type=DocType.TSB,
    authority_rank=AuthorityRank.TSB,
    sec_level=SecLevel.L1_INTERNAL,
)

#: 一份公开手册 —— L0，OWNER 可见
MANUAL_DOC = Document(
    doc_id="manual-owner",
    version=1,
    title="X5 用户手册",
    doc_type=DocType.MANUAL,
    authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
    sec_level=SecLevel.L0_PUBLIC,
)


@pytest.fixture
def client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


def _seed_tsb_graph(client: TestClient) -> None:
    """把一份 TSB 抽出的症状节点与边写进图库（模拟入库流水线产物）。"""
    st = client.app.state.vnokh
    st.documents[(TSB_DOC.doc_id, TSB_DOC.version)] = TSB_DOC
    if st.meta_store is not None:
        st.meta_store.put_document(TSB_DOC)
    st.graph.upsert_nodes([
        GraphNode(
            node_id="Symptom:制动盘异响",
            node_type=NodeType.SYMPTOM,
            name="制动盘异响",
            sec_level=SecLevel.L0_PUBLIC,
            props={"src_doc_id": TSB_DOC.doc_id, "src_version": TSB_DOC.version},
        ),
        GraphNode(
            node_id="DTC:p0300",
            node_type=NodeType.DTC,
            name="P0300",
            sec_level=SecLevel.L0_PUBLIC,
            props={"src_doc_id": TSB_DOC.doc_id, "src_version": TSB_DOC.version},
        ),
    ])
    st.graph.upsert_edges([
        make_edge(
            "e-tsb-1",
            "Symptom:制动盘异响",
            "DTC:p0300",
            RelationType.MANIFESTS_AS,
            doc_id=TSB_DOC.doc_id,
        ),
    ])


# ---------- 节点级：来源文档不可见 → 节点不可见 ----------
def test_tsb_derived_node_hidden_from_owner(client: TestClient) -> None:
    """车主看不到 TSB 抽出来的症状节点（节点级 ACL 叠加来源文档 ACL）。"""
    _seed_tsb_graph(client)
    resp = client.get(
        "/v1/graph/node",
        params={"node_id": "Symptom:制动盘异响"},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 403, resp.text


def test_tsb_derived_node_visible_to_technician(client: TestClient) -> None:
    """技师（L2）能看到同一个节点 —— 修复没有把内容一刀切掉。"""
    _seed_tsb_graph(client)
    resp = client.get(
        "/v1/graph/node",
        params={"node_id": "Symptom:制动盘异响"},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert resp.status_code == 200, resp.text


def test_owner_node_search_does_not_leak_tsb_node_names(client: TestClient) -> None:
    """检索结果里不能出现看不见的节点名（泄露资源存在性）。"""
    _seed_tsb_graph(client)
    resp = client.get(
        "/v1/graph/nodes",
        params={"q": "制动"},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["nodes"] == [], body
    assert body["total"] == 0, body


def test_technician_node_search_sees_tsb_node(client: TestClient) -> None:
    """技师检索能看到 TSB 节点 —— 修复没有误伤授权方。"""
    _seed_tsb_graph(client)
    resp = client.get(
        "/v1/graph/nodes",
        params={"q": "制动"},
        headers={"X-Actor-Id": "tech-1"},
    )
    body = resp.json()
    assert [n["node_id"] for n in body["nodes"]] == ["Symptom:制动盘异响"], body


# ---------- 边级：来源文档不可见 → 边被剪枝 ----------
def test_tsb_derived_edge_pruned_for_owner(client: TestClient) -> None:
    """车主看不到 TSB 抽出的边（邻接查询）。"""
    _seed_tsb_graph(client)
    resp = client.post(
        "/v1/graph/neighbors",
        json={"node_id": "Symptom:制动盘异响", "hops": 1, "edge_types": ["fact"]},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["edges"] == [], resp.text


def test_tsb_derived_edge_visible_to_technician(client: TestClient) -> None:
    """技师能看到 TSB 抽出的边。"""
    _seed_tsb_graph(client)
    resp = client.post(
        "/v1/graph/neighbors",
        json={"node_id": "Symptom:制动盘异响", "hops": 1, "edge_types": ["fact"]},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["edges"]) == 1, resp.text


# ---------- 路径级：来源文档不可见 → 整条路径不可用 ----------
def test_tsb_derived_path_denied_for_owner(client: TestClient) -> None:
    """车主走多跳路径拿到 TSB 关联链 —— 必须拒绝。"""
    _seed_tsb_graph(client)
    resp = client.post(
        "/v1/graph/path",
        json={"src": "Symptom:制动盘异响", "dst": "DTC:p0300", "max_hops": 3},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 403, resp.text


def test_tsb_derived_path_visible_to_technician(client: TestClient) -> None:
    """技师能看到同一条路径。"""
    _seed_tsb_graph(client)
    resp = client.post(
        "/v1/graph/path",
        json={"src": "Symptom:制动盘异响", "dst": "DTC:p0300", "max_hops": 3},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["found"] is True


# ---------- 公开内容不受影响 ----------
def test_owner_still_sees_l0_manual_content(client: TestClient) -> None:
    """L0 手册抽出的节点 —— 车主照常可见（修复不能误伤公开内容）。"""
    st = client.app.state.vnokh
    st.documents[(MANUAL_DOC.doc_id, MANUAL_DOC.version)] = MANUAL_DOC
    if st.meta_store is not None:
        st.meta_store.put_document(MANUAL_DOC)
    st.graph.upsert_nodes([
        GraphNode(
            node_id="Part:制动盘",
            node_type=NodeType.PART,
            name="制动盘",
            sec_level=SecLevel.L0_PUBLIC,
            props={"src_doc_id": MANUAL_DOC.doc_id, "src_version": MANUAL_DOC.version},
        ),
    ])
    resp = client.get(
        "/v1/graph/node",
        params={"node_id": "Part:制动盘"},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 200, resp.text


# ---------- 单元级：check_edge 的文档级判定 ----------
def test_check_edge_denied_when_src_doc_not_visible() -> None:
    """来源文档不可见 → 边不可见（即使两端节点都是 L0）。"""
    from vnokh.api.app import _principal_from_header
    from vnokh.services.permissions import DenyReason, PermissionFilter

    perm = PermissionFilter()
    owner = _principal_from_header("owner-1")
    edge = make_edge("e1", "n1", "n2", doc_id=TSB_DOC.doc_id)
    n1 = GraphNode(node_id="n1", node_type=NodeType.SYMPTOM, name="n1")
    n2 = GraphNode(node_id="n2", node_type=NodeType.DTC, name="n2")

    # 不传 src_doc → 退回纯节点级判定 → 放行
    assert perm.check_edge(owner, edge, n1, n2).allowed is True
    # 传了不可见的 src_doc → 拒绝
    decision = perm.check_edge(owner, edge, n1, n2, src_doc=TSB_DOC)
    assert decision.allowed is False
    assert decision.reason is DenyReason.DOC_ACL


def test_check_edge_allowed_when_src_doc_visible() -> None:
    """来源文档可见 → 边照常放行。"""
    from vnokh.api.app import _principal_from_header
    from vnokh.services.permissions import PermissionFilter

    perm = PermissionFilter()
    owner = _principal_from_header("owner-1")
    edge = make_edge("e1", "n1", "n2", doc_id=MANUAL_DOC.doc_id)
    n1 = GraphNode(node_id="n1", node_type=NodeType.PART, name="n1")
    n2 = GraphNode(node_id="n2", node_type=NodeType.PART, name="n2")
    assert perm.check_edge(owner, edge, n1, n2, src_doc=MANUAL_DOC).allowed is True
