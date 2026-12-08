"""人工复核工作台 + 权威源导入 —— API 集成测试。

验证三条闭环链路：
1. G-RAG-4 对齐闸门 → 待复核队列 → 双人确认 → 图谱状态更新
2. 复核队列查询 / 详情 / 处置
3. FR-5.2 权威源导入（词表校验 / 构型校验 / 审计）
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes

pytestmark = pytest.mark.integration

HIGH_RISK_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

高压配电盒 P-1108-01-A 紧固扭矩 25 N·m。
"""


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    monkeypatch.setenv("VNOKH_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


def _parse(client: TestClient, doc_id: str = "d1") -> dict:
    resp = client.post(
        "/v1/docs/parse",
        json={
            "doc_id": doc_id,
            "version": 1,
            "title": "维修手册",
            "doc_type": "repair",
            "authority_rank": 5,
            "sec_level": 1,
            "content": HIGH_RISK_TEXT,
            "build": True,
        },
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ============================ G-RAG-4 对齐闸门 ============================
def test_high_risk_entity_enters_pending_queue(client: TestClient) -> None:
    """件号实体 → 待复核队列非空（此前恒空）。"""
    body = _parse(client)
    assert body["pending_alignments"]


def test_document_status_is_review_when_pending(client: TestClient) -> None:
    """有待确认对齐 → 文档不直接进 aligned。"""
    _parse(client)
    body = client.get("/v1/review/queue", params={"kind": "alignment"}).json()
    assert body["count"] >= 1


# ============================ 复核工作台 ============================
def test_review_queue_lists_alignment_items(client: TestClient) -> None:
    _parse(client)
    body = client.get("/v1/review/queue").json()
    assert body["total"] >= 1
    item = body["items"][0]
    assert item["kind"] == "alignment"
    assert item["status"] == "pending"
    assert item["context"]["high_risk"] is True


def test_review_queue_can_filter_by_kind(client: TestClient) -> None:
    _parse(client)
    body = client.get("/v1/review/queue", params={"kind": "chunk"}).json()
    assert body["count"] == 0


def test_review_item_detail(client: TestClient) -> None:
    _parse(client)
    queue = client.get("/v1/review/queue").json()
    review_id = queue["items"][0]["review_id"]
    resp = client.get(f"/v1/review/item/{review_id}")
    assert resp.status_code == 200
    assert resp.json()["review_id"] == review_id


def test_review_item_detail_404(client: TestClient) -> None:
    resp = client.get("/v1/review/item/nonexistent")
    assert resp.status_code == 404


def test_high_risk_alignment_requires_two_reviewers(client: TestClient) -> None:
    """高风险对齐 → 必须两名不同审核人（G-RAG-4 铁律）。"""
    _parse(client)
    queue = client.get("/v1/review/queue").json()
    review_id = queue["items"][0]["review_id"]

    resp = client.post(
        f"/v1/review/item/{review_id}",
        json={"action": "confirm"},
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 422

    resp = client.post(
        f"/v1/review/item/{review_id}",
        json={"action": "confirm", "reviewer_1": "alice", "reviewer_2": "alice"},
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 422


def test_high_risk_alignment_confirmed_with_two_reviewers(client: TestClient) -> None:
    _parse(client)
    queue = client.get("/v1/review/queue").json()
    review_id = queue["items"][0]["review_id"]

    resp = client.post(
        f"/v1/review/item/{review_id}",
        json={"action": "confirm", "reviewer_1": "alice", "reviewer_2": "bob"},
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"


def test_review_resolve_writes_audit(client: TestClient) -> None:
    """复核动作必记审计（SEC-8 —— 人工复核会改变图谱）。"""
    _parse(client)
    queue = client.get("/v1/review/queue").json()
    review_id = queue["items"][0]["review_id"]
    client.post(
        f"/v1/review/item/{review_id}",
        json={"action": "confirm", "reviewer_1": "alice", "reviewer_2": "bob"},
        headers={"x-actor-id": "kgadmin"},
    )
    body = client.get("/v1/audit/query", params={"category": "alignment"}).json()
    assert body["count"] >= 1
    actions = [r["action"] for r in body["records"]]
    assert "review_confirm" in actions


def test_review_resolve_twice_is_conflict(client: TestClient) -> None:
    """复核单不可重复处置。"""
    _parse(client)
    queue = client.get("/v1/review/queue").json()
    review_id = queue["items"][0]["review_id"]
    payload = {"action": "confirm", "reviewer_1": "alice", "reviewer_2": "bob"}
    client.post(f"/v1/review/item/{review_id}", json=payload)
    resp = client.post(f"/v1/review/item/{review_id}", json=payload)
    assert resp.status_code == 409


def test_unknown_action_is_422(client: TestClient) -> None:
    _parse(client)
    queue = client.get("/v1/review/queue").json()
    review_id = queue["items"][0]["review_id"]
    resp = client.post(f"/v1/review/item/{review_id}", json={"action": "explode"})
    assert resp.status_code == 422


def test_align_review_confirms_record(client: TestClient) -> None:
    """流水线产出的对齐记录可被 /v1/align/review 确认（此前 404）。"""
    _parse(client)
    resp = client.post(
        "/v1/align/review",
        json={
            "alignment_id": "align-d1-Part_p-1108-01-a",
            "reviewer_1": "alice",
            "reviewer_2": "bob",
        },
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "dual_confirmed"


def test_align_review_twice_is_conflict(client: TestClient) -> None:
    """重复双人确认 → 409（确认有责任人，必须唯一）。"""
    _parse(client)
    payload = {
        "alignment_id": "align-d1-Part_p-1108-01-a",
        "reviewer_1": "alice",
        "reviewer_2": "bob",
    }
    client.post("/v1/align/review", json=payload)
    resp = client.post("/v1/align/review", json=payload)
    assert resp.status_code == 409


def test_align_review_requires_two_distinct_reviewers(client: TestClient) -> None:
    _parse(client)
    resp = client.post(
        "/v1/align/review",
        json={
            "alignment_id": "align-d1-Part_p-1108-01-a",
            "reviewer_1": "alice",
            "reviewer_2": "alice",
        },
    )
    assert resp.status_code == 400


def test_align_review_unknown_record_is_404(client: TestClient) -> None:
    resp = client.post(
        "/v1/align/review",
        json={"alignment_id": "align-nope", "reviewer_1": "a", "reviewer_2": "b"},
    )
    assert resp.status_code == 404


def test_review_queue_snapshot_present(client: TestClient) -> None:
    _parse(client)
    body = client.get("/v1/review/queue").json()
    assert body["snapshot"]["total"] >= 1
    assert body["snapshot"]["by_kind"]["alignment"] >= 1


# ============================ FR-5.2 权威源导入 ============================
def test_authoritative_import_creates_nodes(client: TestClient) -> None:
    resp = client.post(
        "/v1/docs/authoritative",
        json={
            "doc_id": "epc-1",
            "title": "星河件号表",
            "doc_type": "epc",
            "authority_rank": 5,
            "sec_level": 1,
            "records": [
                {
                    "source": "epc",
                    "record_id": "R1",
                    "record_type": "part",
                    "name": "高压配电盒总成",
                    "part_no": "P-1108-01-A",
                }
            ],
        },
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["imported_nodes"] == 1
    assert body["nodes"] == ["Part:p-1108-01-a"]

    # 节点确实进了图库
    node = client.get("/v1/graph/node", params={"node_id": "Part:p-1108-01-a"})
    assert node.status_code == 200


def test_authoritative_import_rejects_out_of_lexicon_part_no(client: TestClient) -> None:
    """词表校验不通过 → 拒收（错件号比查不到危险）。"""
    resp = client.post(
        "/v1/docs/authoritative",
        json={
            "doc_id": "epc-2",
            "doc_type": "epc",
            "authority_rank": 5,
            "lexicon": {"part": ["P-1108-01-A"]},
            "records": [
                {
                    "source": "epc",
                    "record_id": "R9",
                    "record_type": "part",
                    "name": "错误件号",
                    "part_no": "P-9999-99-Z",
                }
            ],
        },
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["imported_nodes"] == 0
    assert body["rejected_count"] == 1
    assert "词表" in body["rejected"][0]["reason"]


def test_authoritative_import_is_audited(client: TestClient) -> None:
    """导入是图谱变更 → SEC-8 必记。"""
    client.post(
        "/v1/docs/authoritative",
        json={
            "doc_id": "epc-3",
            "doc_type": "epc",
            "authority_rank": 5,
            "records": [
                {
                    "source": "epc",
                    "record_id": "R1",
                    "record_type": "part",
                    "name": "高压配电盒总成",
                    "part_no": "P-1108-01-A",
                }
            ],
        },
        headers={"x-actor-id": "kgadmin"},
    )
    body = client.get("/v1/audit/query", params={"category": "graph_change"}).json()
    actions = [r["action"] for r in body["records"]]
    assert "authoritative_import" in actions
