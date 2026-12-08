"""API 层测试（API-1…API-10）。"""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_edge
from vnokh.api.app import _principal_from_header, build_app, register_routes
from vnokh.domain.enums import DocType, NodeType, RelationType, Role, SecLevel
from vnokh.domain.models import Document, GraphNode, VinRange
from vnokh.services.permissions import DenyReason, PermissionFilter

pytestmark = pytest.mark.integration

VARIANT = {
    "brand": "星河",
    "model": "X5",
    "model_year": 2022,
    "variant": "旗舰",
    "powertrain": "纯电",
    "market": "中国",
}


@pytest.fixture
def client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def seeded_client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        state = c.app.state.vnokh
        state.graph.upsert_nodes([
            GraphNode(node_id="v-x5", node_type=NodeType.VARIANT, name="X5 2022"),
            GraphNode(node_id="p-pdu", node_type=NodeType.PART, name="高压配电盒"),
            GraphNode(node_id="d-p0afa", node_type=NodeType.DTC, name="P0AFA"),
        ])
        state.graph.upsert_edges([
            make_edge("e-1", "v-x5", "p-pdu", RelationType.HAS_SYSTEM),
            make_edge("e-2", "p-pdu", "d-p0afa", RelationType.REQUIRES_PART),
        ])
        yield c


# ---------- API-1 主问答 ----------
def test_chat_query_requires_variant(client: TestClient) -> None:
    resp = client.post("/v1/chat/query", json={"query": "高压配电盒扭矩多少"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["error_code"] == "4001"
    assert body["clarification_options"]



def test_chat_query_danger_interrupt(client: TestClient) -> None:
    resp = client.post("/v1/chat/query", json={"query": "电池冒烟了我先看看模块"})
    body = resp.json()
    assert body["error_code"] == "4003"
    assert body["disposition_card"]["card_id"] == "card-battery-thermal-runaway"


def test_chat_query_realtime_deep_link(client: TestClient) -> None:
    resp = client.post("/v1/chat/query", json={"query": "我现在胎压多少", "channel": "车机"})
    body = resp.json()
    assert body["error_code"] == "4002"
    assert body["deep_link"] == "vnokh://tbox/vehicle-status"


def test_chat_query_remote_control_refused(client: TestClient) -> None:
    resp = client.post("/v1/chat/query", json={"query": "帮我远程解锁"})
    assert resp.json()["error_code"] == "4031"


# ---------- M0 决议 M0-1：车主看不到任何 L1 的召回/TSB ----------
def test_owner_principal_cannot_read_recall_notice() -> None:
    """车主 Principal 看不到 L1 召回（密级层拦截，上限 L0）。"""
    p = _principal_from_header("owner-1")
    assert p.role is Role.OWNER
    assert p.sec_level_ceiling is SecLevel.L0_PUBLIC
    decision = PermissionFilter().check_document(
        p,
        Document(
            doc_id="d-recall",
            title="召回公告",
            doc_type=DocType.RECALL,
            sec_level=SecLevel.L1_INTERNAL,
        ),
    )
    assert decision.allowed is False
    assert decision.reason is DenyReason.SEC_LEVEL


def test_owner_cannot_read_repair_manual_at_api_layer() -> None:
    """车主看不到维修手册。"""
    p = _principal_from_header("owner-1")
    decision = PermissionFilter().check_document(
        p,
        Document(
            doc_id="d-repair",
            title="维修手册",
            doc_type=DocType.REPAIR,
            sec_level=SecLevel.L1_INTERNAL,
        ),
    )
    assert decision.allowed is False


def test_owner_vin_scope_is_injected_from_header() -> None:
    """X-Owner-VIN 头注入车主本人车辆作用域（不改变 L1 密级边界）。"""
    p = _principal_from_header("owner-1", "VIN-ABC")
    assert p.owned_vin_scopes == ("VIN-ABC",)
    assert p.subject_vin == "VIN-ABC"


def test_owner_with_vin_scope_still_cannot_read_l1_recall() -> None:
    """注入本人 VIN 后仍看不到 L1 召回 —— VIN 作用域不放宽密级边界。"""
    p = _principal_from_header("owner-1", "VIN-ABC")
    decision = PermissionFilter().check_document(
        p,
        Document(
            doc_id="d-recall",
            title="召回公告",
            doc_type=DocType.RECALL,
            sec_level=SecLevel.L1_INTERNAL,
            vin_range=VinRange(production_from=dt.date(2022, 1, 1)),
        ),
    )
    assert decision.allowed is False
    assert decision.reason is DenyReason.SEC_LEVEL



# ---------- API-2 子图查询 ----------
def test_graph_neighbors(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/v1/graph/neighbors", json={"node_id": "v-x5", "hops": 2, "edge_types": ["fact"]}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["edges"]) == 2
    assert all(e["edge_type"] == "fact" for e in body["edges"])
    assert all(e["provenance"]["chunk_uid"] for e in body["edges"])


def test_graph_neighbors_rejects_invalid_edge_type(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/v1/graph/neighbors", json={"node_id": "v-x5", "hops": 1, "edge_types": ["bogus"]}
    )
    assert resp.status_code == 400


def test_graph_neighbors_hops_capped_at_3(seeded_client: TestClient) -> None:
    resp = seeded_client.post("/v1/graph/neighbors", json={"node_id": "v-x5", "hops": 9})
    assert resp.status_code == 422  # pydantic 校验拦截


# ---------- API-3 路径推理 ----------
def test_graph_path_found(seeded_client: TestClient) -> None:
    resp = seeded_client.post("/v1/graph/path", json={"src": "v-x5", "dst": "d-p0afa"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["found"] is True
    assert body["hops"] == 2
    assert body["path_type"] == "fact"


def test_graph_path_not_found(seeded_client: TestClient) -> None:
    resp = seeded_client.post("/v1/graph/path", json={"src": "v-x5", "dst": "nonexistent"})
    body = resp.json()
    assert body["found"] is False
    assert body["truncated"] is True


# ---------- API-4 节点详情 ----------
def test_graph_node_detail(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/v1/graph/node", params={"node_id": "p-pdu"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["node_id"] == "p-pdu"
    assert body["provenance"]


def test_graph_node_404(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/v1/graph/node", params={"node_id": "nope"})
    assert resp.status_code == 404


# ---------- 图接口权限强制（FR-11 / SEC-11 默认拒绝） ----------
def test_graph_node_l1_is_denied_to_owner(seeded_client: TestClient) -> None:
    """L1 节点对车主不可见 → 403（默认拒绝）。"""
    seeded_client.app.state.vnokh.graph.upsert_nodes([
        GraphNode(
            node_id="n-secret",
            node_type=NodeType.PART,
            name="内部件",
            sec_level=SecLevel.L1_INTERNAL,
        )
    ])
    resp = seeded_client.get(
        "/v1/graph/node",
        params={"node_id": "n-secret"},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 403


def test_graph_node_l1_visible_to_technician(seeded_client: TestClient) -> None:
    """L1 节点对技师可见 → 200。"""
    seeded_client.app.state.vnokh.graph.upsert_nodes([
        GraphNode(
            node_id="n-secret",
            node_type=NodeType.PART,
            name="内部件",
            sec_level=SecLevel.L1_INTERNAL,
        )
    ])
    resp = seeded_client.get(
        "/v1/graph/node",
        params={"node_id": "n-secret"},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert resp.status_code == 200


def test_graph_neighbors_prunes_invisible_edges(seeded_client: TestClient) -> None:
    """L5 边权限传播：端点不可见的边被剪枝，不出现在结果里。"""
    seeded_client.app.state.vnokh.graph.upsert_nodes([
        GraphNode(
            node_id="n-secret",
            node_type=NodeType.PART,
            name="内部件",
            sec_level=SecLevel.L1_INTERNAL,
        )
    ])
    seeded_client.app.state.vnokh.graph.upsert_edges([
        make_edge("e-secret", "p-pdu", "n-secret", RelationType.REQUIRES_PART),
    ])
    resp = seeded_client.post(
        "/v1/graph/neighbors",
        json={"node_id": "p-pdu", "hops": 1, "edge_types": ["fact"]},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 200
    edge_ids = {e["edge_id"] for e in resp.json()["edges"]}
    assert "e-secret" not in edge_ids


def test_graph_neighbors_keeps_visible_edges(seeded_client: TestClient) -> None:
    """可见边不受影响。"""
    resp = seeded_client.post(
        "/v1/graph/neighbors",
        json={"node_id": "v-x5", "hops": 2, "edge_types": ["fact"]},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 200
    assert len(resp.json()["edges"]) == 2


def test_graph_path_through_invisible_node_is_denied(seeded_client: TestClient) -> None:
    """路径含不可见节点 → 403。"""
    seeded_client.app.state.vnokh.graph.upsert_nodes([
        GraphNode(
            node_id="n-secret",
            node_type=NodeType.PART,
            name="内部件",
            sec_level=SecLevel.L1_INTERNAL,
        )
    ])
    seeded_client.app.state.vnokh.graph.upsert_edges([
        make_edge("e-secret", "p-pdu", "n-secret", RelationType.REQUIRES_PART),
    ])
    resp = seeded_client.post(
        "/v1/graph/path",
        json={"src": "v-x5", "dst": "n-secret"},
        headers={"X-Actor-Id": "owner-1"},
    )
    assert resp.status_code == 403


def test_graph_path_visible_for_technician(seeded_client: TestClient) -> None:
    """技师可访问同一条路径。"""
    resp = seeded_client.post(
        "/v1/graph/path",
        json={"src": "v-x5", "dst": "d-p0afa"},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["found"] is True


# ---------- 可观测性端点 ----------
def test_metrics_endpoint_exposes_prometheus_text(client: TestClient) -> None:
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert "vnokh_query_total" in resp.text


def test_audit_log_endpoint_returns_jsonl(client: TestClient) -> None:
    resp = client.get("/v1/audit/log")
    assert resp.status_code == 200
    assert resp.text == "" or resp.text.startswith("{")


def test_chat_query_writes_audit_record(client: TestClient) -> None:
    client.post("/v1/chat/query", json={"query": "电池冒烟了我先看看模块"})
    resp = client.get("/v1/audit/log")
    body = resp.text.strip()
    assert body, "危险中断也应写审计记录"
    assert "电池冒烟" in body


# ---------- API-6 文档上传 ----------
def test_doc_upload_enters_quarantine(client: TestClient) -> None:
    resp = client.post(
        "/v1/docs/upload",
        json={"doc_id": "d1", "title": "手册", "doc_type": "manual", "content": "x"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "drafting"
    assert "隔离区" in body["message"]


def test_doc_upload_rejects_l3(client: TestClient) -> None:
    resp = client.post(
        "/v1/docs/upload",
        json={"doc_id": "d3", "title": "密钥", "doc_type": "manual", "sec_level": 3},
    )
    assert resp.status_code == 422
    assert "L3" in resp.json()["detail"]


# ---------- API-8 实时车况路由 ----------
def test_realtime_route(client: TestClient) -> None:
    resp = client.post("/v1/realtime/route", json={"channel": "app", "targets": ["胎压"]})
    body = resp.json()
    assert body["deep_link"] == "vnokh://app/vehicle-status"
    assert "T-Box" in body["notice"]


# ---------- API-9 反馈分流 ----------
def test_safety_feedback_escalates_to_p0(client: TestClient) -> None:
    resp = client.post(
        "/v1/feedback",
        json={"query": "电池冒烟", "rating": -1, "comment": "差点出事故", "safety_related": True},
    )
    body = resp.json()
    assert body["priority"] == "P0"
    assert body["sla_hours"] == 48


def test_normal_negative_feedback_is_p2(client: TestClient) -> None:
    resp = client.post("/v1/feedback", json={"query": "保养", "rating": -1, "comment": "没答上"})
    body = resp.json()
    assert body["priority"] == "P2"


def test_feedback_clusters_on_repeat_queries(client: TestClient) -> None:
    a = client.post("/v1/feedback", json={"query": "扭矩答错了", "rating": -1}).json()
    b = client.post("/v1/feedback", json={"query": "扭矩 答错了！！", "rating": -1}).json()
    assert a["cluster_id"] == b["cluster_id"]
    assert b["cluster_count"] == 2
    clusters = client.get("/v1/feedback/clusters", params={"min_count": 2}).json()
    assert clusters["stats"]["repeat_clusters"] >= 1
    assert any(c["cluster_id"] == a["cluster_id"] for c in clusters["clusters"])


def test_account_delete_grace_zero_is_immediate(client: TestClient) -> None:
    resp = client.post("/v1/account/delete", params={"user_id": "gone-user-1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["scheduled"] is False
    assert body["grace_days"] == 0


def test_recall_golden_crud_and_run(client: TestClient) -> None:
    created = client.post(
        "/v1/recall/golden",
        json={
            "case_id": "rg-api-1",
            "query": "前制动盘扭矩",
            "expected_chunk_uids": ["missing-uid"],
            "modes": ["bm25", "hybrid"],
            "tags": ["api"],
        },
    )
    assert created.status_code == 200, created.text
    listed = client.get("/v1/recall/golden", params={"tag": "api"}).json()
    assert any(c["case_id"] == "rg-api-1" for c in listed["cases"])
    ran = client.post("/v1/recall/golden/run", params={"case_id": "rg-api-1"})
    assert ran.status_code == 200, ran.text
    body = ran.json()
    assert body["count"] == 1
    assert "bm25" in body["results"][0]["recall_at_k"]
    deleted = client.delete("/v1/recall/golden", params={"case_id": "rg-api-1"})
    assert deleted.status_code == 200


def test_variant_batch_register(client: TestClient) -> None:
    resp = client.post(
        "/v1/variants/batches",
        json={
            "batch_id": "b-api-1",
            "variant_id": "星河-X5-2022-旗舰版-纯电-CN",
            "change_type": "facelift",
            "effective_date": "2022-06-01",
        },
    )
    assert resp.status_code == 200, resp.text
    listed = client.get("/v1/variants/batches").json()
    assert any(b["batch_id"] == "b-api-1" for b in listed["batches"])


def test_p0_escalation_endpoint_after_danger(client: TestClient) -> None:
    """危险中断应启动升级链，ops 接口可见 stage 0。"""
    client.post(
        "/v1/chat/query",
        json={"query": "电池冒烟了我先看看模块"},
        headers={"x-actor-id": "owner_1"},
    )
    resp = client.get("/v1/ops/p0-escalations")
    assert resp.status_code == 200
    body = resp.json()
    assert body["stats"]["events"] >= 1
    assert any(e["stage"] == 0 for e in body["events"])


# ---------- API-10 评测 ----------
def test_eval_run(client: TestClient) -> None:
    resp = client.post("/v1/eval/run", json={"suite": "graph_multihop", "limit": 10})
    assert resp.status_code == 200
    assert resp.json()["started"] is True


# ---------- 健康检查 ----------
def test_openapi_is_served(client: TestClient) -> None:
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json()["paths"]
    for path in (
        "/v1/chat/query",
        "/v1/graph/neighbors",
        "/v1/graph/path",
        "/v1/graph/node",
        "/v1/align/review",
        "/v1/docs/upload",
        "/v1/authority/conflict",
        "/v1/realtime/route",
        "/v1/feedback",
        "/v1/eval/run",
    ):
        assert path in paths, f"缺少接口 {path}"
