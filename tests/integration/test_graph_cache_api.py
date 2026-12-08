"""图缓存集成测试（M3 / PRD 风险 6）。

验证**端到端**的缓存行为：

- 子图查询第二次命中缓存（底层图库不再被遍历）
- 文档入库 / 改版后缓存被失效（不返回陈旧子图）
- 缓存**不跨主体**泄露权限结论（只缓存图数据，不缓存权限判定）
- 构型不同 → 不共用缓存条目
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes

#: 能产出节点与事实边的手册文本（表格 + 故障码）
REPAIR_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

表 1-1 紧固扭矩
序号 | 部位 | 扭矩
1 | 上盖 | 45 N·m
2 | 下盖 | 30 N·m

故障码 P0300 表示失火。
故障现象：发动机抖动
"""


@pytest.fixture()
def client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


def _parse_doc(client: TestClient, doc_id: str, text: str = REPAIR_TEXT, **extra) -> dict:
    """入库一份文档（走完整建图链路）。"""
    payload = {
        "doc_id": doc_id,
        "version": 1,
        "title": doc_id,
        "content": text,
        **extra,
    }
    r = client.post("/v1/docs/parse", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _some_node(client: TestClient):
    st = client.app.state.vnokh
    nodes = st.graph.all_nodes()
    assert nodes, "入库后应有节点"
    return nodes[0].node_id


# ---------- 装配 ----------

def test_health_reports_graph_cache_stats(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["graph_cache"] is not None
    assert "hits" in body["graph_cache"]
    assert "hit_rate" in body["graph_cache"]


def test_health_reports_graph_cache_provider(client: TestClient) -> None:
    body = client.get("/healthz").json()
    assert body["providers"].get("graph_cache") in {"memory", "redis"}


# ---------- 命中 ----------

def test_neighbors_query_populates_cache(client: TestClient) -> None:
    """子图查询走缓存 —— 第二次不再遍历底层图库。"""
    _parse_doc(client, "doc-cache-1")
    st = client.app.state.vnokh
    node_id = _some_node(client)

    body = {"node_id": node_id, "hops": 2, "edge_types": ["fact", "temporal"]}
    r = client.post(
        "/v1/graph/neighbors", json=body, headers={"X-Actor-Id": "aftersales_1"}
    )
    assert r.status_code == 200, r.text
    first = r.json()
    hits_before = st.graph_cache.stats.hits

    r2 = client.post(
        "/v1/graph/neighbors", json=body, headers={"X-Actor-Id": "aftersales_1"}
    )
    assert r2.status_code == 200
    assert r2.json()["edges"] == first["edges"]
    # 第二次命中缓存
    assert st.graph_cache.stats.hits > hits_before


def test_neighbors_cache_is_scoped_by_variant(client: TestClient) -> None:
    """构型不同 → 不共用条目（AUTO-3 串构型防护）。"""
    _parse_doc(client, "doc-cache-2")
    st = client.app.state.vnokh
    node_id = _some_node(client)

    base = {"node_id": node_id, "hops": 1, "edge_types": ["fact", "temporal"]}
    client.post(
        "/v1/graph/neighbors",
        json={**base, "variant": {"variant_id": "X3"}},
        headers={"X-Actor-Id": "aftersales_1"},
    )
    hits_x3 = st.graph_cache.stats.hits
    client.post(
        "/v1/graph/neighbors",
        json={**base, "variant": {"variant_id": "X5"}},
        headers={"X-Actor-Id": "aftersales_1"},
    )
    # 不同构型 → 新的缓存条目 → 不应命中 X3 的缓存
    assert st.graph_cache.stats.hits == hits_x3


def test_neighbors_cache_is_scoped_by_as_of(client: TestClient) -> None:
    """as_of 不同 → 不共用条目（G-RAG-5 时效不能混）。"""
    import datetime as dt

    _parse_doc(client, "doc-cache-2b")
    st = client.app.state.vnokh
    node_id = _some_node(client)

    base = {"node_id": node_id, "hops": 1, "edge_types": ["fact", "temporal"]}
    client.post(
        "/v1/graph/neighbors",
        json={**base, "as_of": "2026-01-01"},
        headers={"X-Actor-Id": "aftersales_1"},
    )
    hits_1 = st.graph_cache.stats.hits
    client.post(
        "/v1/graph/neighbors",
        json={**base, "as_of": dt.date(2026, 6, 1).isoformat()},
        headers={"X-Actor-Id": "aftersales_1"},
    )
    assert st.graph_cache.stats.hits == hits_1


# ---------- 失效 ----------

def test_ingest_invalidates_graph_cache(client: TestClient) -> None:
    """入库后缓存被失效（不返回陈旧子图）。"""
    _parse_doc(client, "doc-cache-3")
    st = client.app.state.vnokh
    node_id = _some_node(client)

    client.post(
        "/v1/graph/neighbors",
        json={"node_id": node_id, "hops": 2, "edge_types": ["fact", "temporal"]},
        headers={"X-Actor-Id": "aftersales_1"},
    )
    assert st.graph_cache.stats.stores > 0

    # 再次入库另一份文档 → 广播失效
    _parse_doc(
        client,
        "doc-cache-4",
        "第二章 冷却系统\n冷却液加注量为 6.5 L，规格为乙二醇防冻液。\n"
        "故障码 P0AFA 表示高压系统绝缘故障。\n",
    )
    assert st.graph_cache.stats.broadcasts > 0


def test_invalidation_is_broadcast_on_edge_write(client: TestClient) -> None:
    """写操作 → 失效广播（缓存不能比数据活得久）。"""
    st = client.app.state.vnokh
    cache = st.graph_cache
    cache.invalidate_all()
    before = cache.stats.broadcasts

    _parse_doc(client, "doc-cache-5")
    assert cache.stats.broadcasts > before


def test_rebuild_invalidates_graph_cache(client: TestClient) -> None:
    """增量重建 → 失效广播。"""
    _parse_doc(client, "doc-cache-5b")
    st = client.app.state.vnokh
    cache = st.graph_cache
    cache.invalidate_all()
    before = cache.stats.broadcasts

    r = client.post(
        "/v1/docs/rebuild",
        json={
            "doc_id": "doc-cache-5b",
            "version": 2,
            "title": "doc-cache-5b",
            "content": REPAIR_TEXT + "\n补充：上盖扭矩调整为 48 N·m。\n",
            "as_of": "2026-06-01",
        },
    )
    assert r.status_code == 200, r.text
    assert cache.stats.broadcasts > before


# ---------- 权限隔离 ----------

def test_cache_does_not_leak_permission_decisions(client: TestClient) -> None:
    """缓存**只缓存图数据** —— 权限判定每次重算，不随缓存跳过。

    车主（owner）看不到 L1 内容；同一子图对售后可见。
    缓存命中与否都不应改变可见性结果。
    """
    _parse_doc(client, "doc-cache-6", sec_level=1)
    node_id = _some_node(client)

    body = {"node_id": node_id, "hops": 2, "edge_types": ["fact", "temporal"]}
    r_owner = client.post("/v1/graph/neighbors", json=body, headers={"X-Actor-Id": "owner_1"})
    r_after = client.post(
        "/v1/graph/neighbors", json=body, headers={"X-Actor-Id": "aftersales_1"}
    )
    assert r_owner.status_code == 200
    assert r_after.status_code == 200
    # 车主看到的边不得多于售后（权限只减不增）
    assert len(r_owner.json()["edges"]) <= len(r_after.json()["edges"])


def test_cache_hit_does_not_change_permission_result(client: TestClient) -> None:
    """同一主体重复查询（第二次命中缓存）→ 可见性结果不变。"""
    _parse_doc(client, "doc-cache-7", sec_level=1)
    node_id = _some_node(client)
    body = {"node_id": node_id, "hops": 2, "edge_types": ["fact", "temporal"]}
    headers = {"X-Actor-Id": "owner_1"}

    first = client.post("/v1/graph/neighbors", json=body, headers=headers).json()
    second = client.post("/v1/graph/neighbors", json=body, headers=headers).json()
    assert first["edges"] == second["edges"]


# ---------- 评测隔离 ----------

def test_eval_runner_uses_isolated_cache(client: TestClient) -> None:
    """评测沙箱的缓存与线上缓存**互不污染**。"""
    st = client.app.state.vnokh
    assert st.eval_runner is not None
    # 评测沙箱用的是自己的图库实例
    eval_orch = st.eval_runner._orchestrator  # noqa: SLF001
    assert eval_orch is not st.orchestrator
