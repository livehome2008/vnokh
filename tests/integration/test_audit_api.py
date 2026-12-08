"""SEC-8 审计持久化 —— API 集成测试。

验证：
- 审计状态端点报告持久化后端
- 审计查询端点可按条件过滤
- 保留期清理与个保法删除端点可用
- 问答 / 对齐 / 建图 三条路径都写审计
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes

pytestmark = pytest.mark.integration

REPAIR_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

表 1-1 紧固扭矩
部件 | 扭矩
高压配电盒 | 25 N·m

故障现象：加速无力
"""


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    """使用临时 SQLite 文件做持久化后端（不污染仓库）。"""
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    monkeypatch.setenv("VNOKH_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


def test_audit_status_reports_persistent_backend(client: TestClient) -> None:
    """SEC-8 自查：审计是否落在独立存储。"""
    body = client.get("/v1/audit/status").json()
    assert body["persistent"] is True
    assert body["retention_days"] == 180
    assert body["backend"] == "SQLiteAuditStore"


def test_query_creates_audit_record(client: TestClient) -> None:
    """问答必记审计。"""
    resp = client.post(
        "/v1/chat/query",
        json={"query": "P0AFA 怎么处理", "session_id": "s1"},
        headers={"x-actor-id": "tech1"},
    )
    assert resp.status_code == 200

    body = client.get("/v1/audit/query", params={"category": "query"}).json()
    assert body["count"] >= 1
    record = body["records"][0]
    assert record["category"] == "query"
    assert record["user_id"] == "tech1"
    assert record["query"]
    assert record["trace_id"]
    assert record["timestamp"]


def test_audit_query_filters_by_user(client: TestClient) -> None:
    client.post(
        "/v1/chat/query",
        json={"query": "P0AFA", "session_id": "s1"},
        headers={"x-actor-id": "tech1"},
    )
    client.post(
        "/v1/chat/query",
        json={"query": "P0AFA", "session_id": "s2"},
        headers={"x-actor-id": "tech2"},
    )
    body = client.get("/v1/audit/query", params={"user_id": "tech1"}).json()
    assert body["count"] == 1
    assert body["records"][0]["user_id"] == "tech1"


def test_audit_export_is_jsonl(client: TestClient) -> None:
    client.post(
        "/v1/chat/query",
        json={"query": "P0AFA", "session_id": "s1"},
        headers={"x-actor-id": "tech1"},
    )
    resp = client.get("/v1/audit/log")
    assert resp.status_code == 200
    lines = [ln for ln in resp.text.splitlines() if ln.strip()]
    assert len(lines) >= 1
    assert '"trace_id"' in lines[0]


def test_graph_change_is_audited(client: TestClient) -> None:
    """图谱变更必记（SEC-8）。"""
    resp = client.post(
        "/v1/docs/parse",
        json={
            "doc_id": "doc-audit-1",
            "version": 1,
            "title": "X5 维修手册",
            "doc_type": "repair",
            "authority_rank": 2,
            "sec_level": 1,
            "content": REPAIR_TEXT,
            "build": True,
        },
    )
    assert resp.status_code == 200, resp.text

    body = client.get("/v1/audit/query", params={"category": "graph_change"}).json()
    assert body["count"] >= 1
    record = body["records"][0]
    assert record["category"] == "graph_change"
    assert record["target"] == "doc-audit-1"
    assert record["details"]["doc_id"] == "doc-audit-1"
    assert "node_count" in record["details"]
    assert "edge_count" in record["details"]


def test_authority_conflict_is_audited(client: TestClient) -> None:
    """效力裁决必记（SEC-8）。"""
    resp = client.post(
        "/v1/authority/conflict",
        json={
            "family_id": "fam-1",
            "topic_key": "torque",
            "members": [{"rank": 1}, {"rank": 3}],
        },
        headers={"x-actor-id": "kgadmin"},
    )
    assert resp.status_code == 200

    body = client.get("/v1/audit/query", params={"category": "authority"}).json()
    assert body["count"] == 1
    record = body["records"][0]
    assert record["target"] == "fam-1"
    assert record["details"]["conflict"] is True


def test_purge_expired_endpoint(client: TestClient) -> None:
    body = client.post("/v1/audit/purge-expired").json()
    assert body["retention_days"] == 180
    assert body["removed"] >= 0


def test_purge_user_endpoint(client: TestClient) -> None:
    """个保法可删除：按用户整删。"""
    client.post(
        "/v1/chat/query",
        json={"query": "P0AFA", "session_id": "s1"},
        headers={"x-actor-id": "tech1"},
    )
    client.post(
        "/v1/chat/query",
        json={"query": "P0AFA", "session_id": "s2"},
        headers={"x-actor-id": "tech2"},
    )
    body = client.post("/v1/audit/purge-user", params={"user_id": "tech1"}).json()
    assert body["removed"] == 1

    remaining = client.get("/v1/audit/query", params={"user_id": "tech1"}).json()
    assert remaining["count"] == 0


def test_audit_survives_app_restart(tmp_path, monkeypatch) -> None:
    """**进程重启后审计仍在** —— SEC-8 持久化的核心诉求。"""
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    db = str(tmp_path / "audit.db")
    monkeypatch.setenv("VNOKH_AUDIT_DB_PATH", db)

    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        c.post(
            "/v1/chat/query",
            json={"query": "P0AFA", "session_id": "s1"},
            headers={"x-actor-id": "tech1"},
        )
        assert c.get("/v1/audit/query").json()["count"] >= 1

    # 全新应用实例（模拟重启）
    app2 = build_app()
    register_routes(app2)
    with TestClient(app2) as c2:
        body = c2.get("/v1/audit/query").json()
        assert body["count"] >= 1
        assert body["persistent"] is True
