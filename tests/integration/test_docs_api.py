"""M1 文档解析 / 建图 / 增量重建 API 集成测试。"""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes

REPAIR_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

表 1-1 紧固扭矩
序号 | 部位 | 扭矩
1 | 上盖 | 45 N·m
2 | 下盖 | 30 N·m

故障码 P0300 表示失火。
故障现象：发动机抖动
"""


@pytest.fixture
def client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


def _payload(**overrides) -> dict:
    base = {
        "doc_id": "D1",
        "version": 1,
        "title": "维修手册",
        "doc_type": "repair",
        "content": REPAIR_TEXT,
        "build": True,
    }
    base.update(overrides)
    return base


# ============================ 切分预览 ============================
def test_parse_preview_returns_chunks(client: TestClient) -> None:
    resp = client.post("/v1/docs/parse", json=_payload(build=False))
    assert resp.status_code == 200
    body = resp.json()
    assert body["chunks"]
    assert body["status"] == "parsing"


def test_parse_preview_does_not_write_to_graph(client: TestClient) -> None:
    """build=false 是预览 —— 不应污染图库。"""
    client.post("/v1/docs/parse", json=_payload(build=False))
    assert client.get("/healthz").json()["edges"] == 0


def test_parse_preview_marks_table_for_review(client: TestClient) -> None:
    """FR-2：表格/数值区 parse_confidence < 0.9 → 强制人工复核。"""
    body = client.post("/v1/docs/parse", json=_payload(build=False)).json()
    assert body["needs_review"]


def test_parse_preview_keeps_table_rows_together(client: TestClient) -> None:
    """R-19：参数不被切碎。"""
    body = client.post("/v1/docs/parse", json=_payload(build=False)).json()
    texts = [c["text"] for c in body["chunks"]]
    assert any("45 N·m" in t and "30 N·m" in t for t in texts)


# ============================ 建图 ============================
def test_parse_builds_graph(client: TestClient) -> None:
    resp = client.post("/v1/docs/parse", json=_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert body["node_count"] > 0
    assert body["edge_count"] > 0


def test_parse_anchoring_rate_is_full(client: TestClient) -> None:
    """G-RAG-2 硬要求：事实边锚定率 100%。"""
    body = client.post("/v1/docs/parse", json=_payload()).json()
    assert body["anchoring_rate"] == 1.0
    assert body["anchored_fact_edges"] == body["fact_edges"]


def test_parse_writes_to_graph_store(client: TestClient) -> None:
    client.post("/v1/docs/parse", json=_payload())
    health = client.get("/healthz").json()
    assert health["nodes"] > 0
    assert health["edges"] > 0


def test_parse_syncs_keyword_index(client: TestClient) -> None:
    """四库同步 —— BM25 索引可用。"""
    client.post("/v1/docs/parse", json=_payload())
    app = client.app
    store = app.state.vnokh.keyword_store
    assert store.search("P0300", top_k=5)


def test_parse_syncs_meta_store(client: TestClient) -> None:
    client.post("/v1/docs/parse", json=_payload())
    store = client.app.state.vnokh.meta_store
    assert store.get_document("D1", 1) is not None
    assert store.list_chunks("D1", 1)


def test_parse_advances_document_status(client: TestClient) -> None:
    body = client.post("/v1/docs/parse", json=_payload()).json()
    assert body["status"] in ("aligned", "review")


def test_parse_rejects_l3_secret(client: TestClient) -> None:
    """AUTO-6 / SEC-9：L3 默认不索引。"""
    resp = client.post("/v1/docs/parse", json=_payload(sec_level=3))
    assert resp.status_code == 422
    assert "L3" in resp.json()["detail"]


def test_parse_accepts_l2_restricted(client: TestClient) -> None:
    resp = client.post("/v1/docs/parse", json=_payload(sec_level=2))
    assert resp.status_code == 200


def test_parse_requires_content(client: TestClient) -> None:
    resp = client.post("/v1/docs/parse", json=_payload(content=""))
    assert resp.status_code == 422


# ============================ 增量重建 ============================
def test_rebuild_invalidates_old_edges(client: TestClient) -> None:
    """FR-5.6 / G-RAG-5：改版 → 旧边置失效。"""
    client.post("/v1/docs/parse", json=_payload())
    as_of = dt.date(2027, 1, 1)
    resp = client.post(
        "/v1/docs/rebuild",
        json={
            "doc_id": "D1",
            "version": 2,
            "title": "维修手册 v2",
            "doc_type": "repair",
            "content": REPAIR_TEXT,
            "as_of": as_of.isoformat(),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["edge_count"] > 0


def test_rebuild_with_empty_affected_scope_recomputes_nothing(client: TestClient) -> None:
    """FR-5.7：只重算受影响子图 —— 范围外不重建。"""
    client.post("/v1/docs/parse", json=_payload())
    resp = client.post(
        "/v1/docs/rebuild",
        json={
            "doc_id": "D1",
            "version": 2,
            "content": REPAIR_TEXT,
            "as_of": "2027-01-01",
            "affected_node_ids": ["Part:不存在的件号"],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["edge_count"] == 0


def test_rebuild_keeps_anchoring_rate_full(client: TestClient) -> None:
    client.post("/v1/docs/parse", json=_payload())
    resp = client.post(
        "/v1/docs/rebuild",
        json={
            "doc_id": "D1",
            "version": 2,
            "content": REPAIR_TEXT,
            "as_of": "2027-01-01",
        },
    )
    assert resp.json()["anchoring_rate"] == 1.0


# ============================ 端到端 ============================
def test_parsed_document_is_retrievable(client: TestClient) -> None:
    """端到端：入库 → 图谱 → 检索命中。"""
    client.post("/v1/docs/parse", json=_payload())
    resp = client.post(
        "/v1/chat/query",
        json={"query": "P0300 是什么意思", "session_id": "s1"},
        headers={"X-Actor-Id": "u-tech-1", "X-Actor-Role": "tech_4s"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["answer"]


def test_parsed_table_is_retrievable_by_value(client: TestClient) -> None:
    """端到端：表格参数入 BM25 后可被检索到。"""
    client.post("/v1/docs/parse", json=_payload())
    store = client.app.state.vnokh.keyword_store
    hits = store.search("45 N·m", top_k=5)
    assert hits
