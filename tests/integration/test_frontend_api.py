"""业务前端支撑接口的集成测试（FR-7.5 图谱浏览器 / FR-9 多端 / FR-10 召回测试台）。

前端是零构建的原生 HTML/CSS/JS，由 FastAPI 直接托管（``/ui/{page}``）。
这些测试锁住**前端依赖的接口契约** —— 页面上任何一个字段名对不上、
或者可见性判定把该看的东西挡掉，前端就会静默空白。

覆盖三件真出过问题的事：
1. 图谱管理员（kgadmin）要能看**自己刚入库的**文档抽出的节点
   —— 此前被文档类型 ACL 挡住，图谱浏览器节点检索恒空；
2. 工作台锁定构型后提问，问句里再提一次配置**不得改写**构型
   —— 否则构型 id 与授权集对不上 → 4031，用户看不懂；
3. 车主边界不得因上面两条被放宽（M0-1：车主看不到任何 L1 召回/TSB）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes
from vnokh.services.redaction import WatermarkStamper

pytestmark = pytest.mark.integration

KG = {"x-actor-id": "kgadmin_1"}
OWNER = {"x-actor-id": "owner_1"}

#: 与 config/local.yaml 的 ``permissions.granted_variants`` 保持一致。
GRANTED_VARIANT = {
    "brand": "星河",
    "model": "X5",
    "model_year": 2022,
    "variant": "旗舰版",
    "powertrain": "纯电",
    "market": "CN",
}


@pytest.fixture
def client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


def _seed_repair_doc(client: TestClient, doc_id: str = "D001") -> None:
    """入库一篇 L1 维修手册（抽出 DTC 节点）。"""
    resp = client.post(
        "/v1/docs/parse",
        json={
            "doc_id": doc_id,
            "version": 1,
            "title": "星河 X5 维修手册",
            "doc_type": "repair",
            "authority_rank": 5,
            "sec_level": 1,
            "content": "故障码 P0300 表示发动机失火。\n\n前制动盘紧固扭矩 120 N·m。",
            "build": True,
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text


# ============================ FR-7.5 图谱浏览器 ============================
def test_graph_nodes_visible_to_kg_admin(client: TestClient) -> None:
    """图谱管理员要能检索到自己入库文档抽出的节点（PRD 2.2 全域 W）。"""
    _seed_repair_doc(client)
    resp = client.get("/v1/graph/nodes", params={"q": "P0300"}, headers=KG)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1, body
    assert body["nodes"][0]["node_id"] == "DTC:p0300"


def test_graph_node_detail_visible_to_kg_admin(client: TestClient) -> None:
    _seed_repair_doc(client)
    resp = client.get(
        "/v1/graph/node", params={"node_id": "DTC:p0300"}, headers=KG
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "P0300"


def test_graph_nodes_hidden_from_owner_for_l1_doc(client: TestClient) -> None:
    """M0-1：车主看不到 L1 维修手册 → 节点也不可见（否则泄露存在性）。"""
    _seed_repair_doc(client)
    resp = client.get("/v1/graph/nodes", params={"q": "P0300"}, headers=OWNER)
    assert resp.status_code == 200
    assert resp.json()["total"] == 0

    resp = client.get(
        "/v1/graph/node", params={"node_id": "DTC:p0300"}, headers=OWNER
    )
    assert resp.status_code == 403


def test_graph_nodes_search_filters_by_type(client: TestClient) -> None:
    _seed_repair_doc(client)
    resp = client.get(
        "/v1/graph/nodes", params={"q": "", "node_type": "DTC"}, headers=KG
    )
    assert resp.status_code == 200
    assert resp.json()["total"] >= 1

    resp = client.get(
        "/v1/graph/nodes", params={"q": "", "node_type": "PART"}, headers=KG
    )
    assert resp.status_code == 200
    assert resp.json()["total"] == 0


# ============================ FR-9 工作台问答 ============================
def test_chat_query_with_locked_variant_is_not_overridden_by_text(
    client: TestClient,
) -> None:
    """回归：问句里再提一次配置**不得改写**已锁定的构型。

    此前"X5 旗舰版……"被抽成「旗舰」，构型 id 变成 ``...-旗舰-...``，
    与授权集 ``...-旗舰版-...`` 不匹配 → 4031 越权拒绝（用户完全看不懂）。
    """
    _seed_repair_doc(client)
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "X5 旗舰版前制动盘异响，维修手册规定的紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-1",
            "channel": "workbench",
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error_code"] is None, body
    assert body["variant"] == GRANTED_VARIANT
    assert body["citations"], "应给出可核验引用"


def test_chat_query_conflicting_year_reconfirms(client: TestClient) -> None:
    """AUTO-3：文本年款与锁定构型冲突 → 反问重确认（4001），不闷头按旧构型答。"""
    _seed_repair_doc(client)
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "2023 款 X5 旗舰版的扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-2",
            "channel": "workbench",
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error_code"] == "4001"
    assert body["clarification_options"]


def test_owner_cannot_see_l1_content_in_chat(client: TestClient) -> None:
    """M0-1：车主端看不到 L1 维修手册内容。

    断言的是**性质**而不是错误码 —— 权限过滤发生在检索层，
    L1 文档直接不进候选集，所以既可能表现为"没找到"，
    也可能表现为"只给出 L0 引用"。唯一必须成立的是：
    **没有任何引用指向 L1 文档**。
    """
    _seed_repair_doc(client)
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "P0300 是什么意思",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-3",
            "channel": "app",
        },
        headers=OWNER,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    cited_docs = {c["doc_id"] for c in body["citations"]}
    assert "D001" not in cited_docs, f"L1 文档泄漏给车主：{body}"
    for cite in body["citations"]:
        # 引用的原文片段也不该含 L1 专属内容
        assert "P0300" not in cite.get("quote", "")


# ============================ FR-10 召回测试台 ============================
def test_recall_compare_returns_all_five_modes(client: TestClient) -> None:
    """五模式单跑对比（FR-10）—— 模式集合固定，前端按模式名渲染。"""
    _seed_repair_doc(client)
    resp = client.post(
        "/v1/recall/compare",
        json={
            "query": "前制动盘扭矩",
            "modes": ["graph", "vector", "bm25", "sql", "hybrid"],
            "top_k": 5,
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {m["mode"] for m in body["modes"]} == {
        "graph",
        "vector",
        "bm25",
        "sql",
        "hybrid",
    }
    # 重叠矩阵必须是对称的方阵
    overlap = body["overlap"]
    for mode in overlap:
        assert len(overlap[mode]) == 5


# ============================ 前端页面托管 ============================
def test_output_redacts_identifiers_and_watermarks_l2(client: TestClient) -> None:
    """SEC-3 / 第 12 章：出口遮蔽个体标识符，L2 答案带可追溯水印，复制尾注带构型。"""
    vin = "LSVAU2180N2123456"
    phone = "13800138000"
    resp = client.post(
        "/v1/docs/parse",
        json={
            "doc_id": "D-L2-PII",
            "version": 1,
            "title": "星河 X5 受限维修说明",
            "doc_type": "repair",
            "authority_rank": 5,
            "sec_level": 2,
            "content": (
                f"样车 VIN {vin} 的前制动盘紧固扭矩 120 N·m。"
                f"现场联系电话 {phone}。"
            ),
            "build": True,
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text

    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "前制动盘紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-redact",
            "channel": "workbench",
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error_code"] is None, body
    assert vin not in body["answer"]
    assert phone not in body["answer"]
    assert "[VIN已脱敏]" in body["answer"]
    assert "[手机号已脱敏]" in body["answer"]
    assert "vin" in body["redaction_kinds"]
    assert "phone" in body["redaction_kinds"]
    for cite in body["citations"]:
        assert vin not in cite["quote"]
        assert phone not in cite["quote"]
    assert body["watermarked"] is True
    payload = WatermarkStamper.extract(body["answer"])
    assert payload.startswith("kgadmin_1|"), payload
    assert "适用构型：星河-X5-2022-旗舰版-纯电-CN" in body["copy_footer"]


def test_l1_answer_is_not_watermarked(client: TestClient) -> None:
    """L1 内容不叠水印（只对 L2/L3）。"""
    _seed_repair_doc(client, doc_id="D-L1-PLAIN")
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "前制动盘紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-l1",
            "channel": "workbench",
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error_code"] is None, body
    assert body["watermarked"] is False
    assert "\u200b" not in body["answer"]
    assert "\u200c" not in body["answer"]
    assert "适用构型：星河-X5-2022-旗舰版-纯电-CN" in body["copy_footer"]


def test_export_approval_flow_for_l2(client: TestClient) -> None:
    """VA-18：L2 答案导出需审批，申请人本人不可批，批准后可取载荷。"""
    vin = "LSVAU2180N2123456"
    resp = client.post(
        "/v1/docs/parse",
        json={
            "doc_id": "D-L2-EXPORT",
            "version": 1,
            "title": "受限导出样例",
            "doc_type": "repair",
            "authority_rank": 5,
            "sec_level": 2,
            "content": f"样车 VIN {vin} 前制动盘紧固扭矩 120 N·m。",
            "build": True,
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text

    chat = client.post(
        "/v1/chat/query",
        json={
            "query": "前制动盘紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-export",
            "channel": "workbench",
        },
        headers=KG,
    ).json()
    assert chat["error_code"] is None, chat
    assert chat["answer_sec_level"] >= 2

    req = client.post(
        "/v1/export/request",
        json={
            "answer": chat["answer"],
            "copy_footer": chat["copy_footer"],
            "answer_sec_level": chat["answer_sec_level"],
            "session_id": "sess-export",
        },
        headers={"x-actor-id": "aftersales_1"},
    )
    assert req.status_code == 200, req.text
    body = req.json()
    assert body["status"] == "pending"
    export_id = body["export_id"]

    # 申请人本人不可审批
    self_decide = client.post(
        f"/v1/export/{export_id}/decide",
        json={"decision": "approve"},
        headers={"x-actor-id": "aftersales_1"},
    )
    assert self_decide.status_code == 403

    decide = client.post(
        f"/v1/export/{export_id}/decide",
        json={"decision": "approve", "note": "允许外发"},
        headers=KG,
    )
    assert decide.status_code == 200, decide.text
    assert decide.json()["status"] == "approved"

    consume = client.post(
        f"/v1/export/{export_id}/consume",
        headers={"x-actor-id": "aftersales_1"},
    )
    assert consume.status_code == 200, consume.text
    payload = consume.json()
    assert payload["status"] == "consumed"
    assert vin not in payload["payload"]
    assert "[VIN已脱敏]" in payload["payload"]
    assert "适用构型" in payload["payload"]


def test_weak_net_channel_marks_degraded(client: TestClient) -> None:
    """NFR-1：弱网 channel 降多跳并标记 degraded。"""
    _seed_repair_doc(client, doc_id="D-WEAK")
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "前制动盘紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-weak",
            "channel": "tablet_weak",
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error_code"] is None, body
    assert body["degraded"] is True
    assert "weak_net" in (body["degrade_reason"] or "")


def test_hash_intel_and_egress_and_cascade(client: TestClient) -> None:
    cat = client.get("/v1/variants/catalog").json()
    assert "星河" in cat["options"]

    text = "unique hash intel payload xyz-7788"
    add = client.post("/v1/security/hash-intel", params={"text": text})
    assert add.status_code == 200, add.text
    digest = add.json()["digest"]

    scan = client.post(
        "/v1/docs/scan",
        json={"doc_id": "hash-doc", "content": text, "topic_keywords": ["扭矩"]},
        headers=KG,
    )
    assert scan.status_code == 200, scan.text
    assert scan.json()["verdict"] == "malicious"

    egress = client.post(
        "/v1/security/egress-probe",
        json={"urls": ["http://127.0.0.1:8000", "https://example.com"]},
    )
    assert egress.status_code == 200, egress.text
    body = egress.json()
    assert body["ok"] is False
    assert body["failed"] >= 1

    client.delete("/v1/security/hash-intel", params={"digest": digest})


def test_chat_query_stream_sse(client: TestClient) -> None:
    """流式问答：SSE 含 status / token / done。"""
    _seed_repair_doc(client, doc_id="D-STREAM")
    with client.stream(
        "POST",
        "/v1/chat/query/stream",
        json={
            "query": "前制动盘紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-stream",
        },
        headers=KG,
    ) as resp:
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers.get("content-type", "")
        body = "".join(resp.iter_text())
    assert "event: status" in body
    assert "event: token" in body
    assert "event: done" in body
    assert "扭矩" in body or "answer" in body


def test_ocr_ingest_requires_text(client: TestClient) -> None:
    empty = client.post("/v1/ocr/ingest", json={"text": ""}, headers=KG)
    assert empty.status_code == 422
    ok = client.post(
        "/v1/ocr/ingest",
        json={"text": "星河 X5 2022 款 旗舰版", "brand": "星河", "model": "X5"},
        headers={"x-actor-id": "tech_1"},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["ready_for_query"] is True
    assert body["variant_hints"]["model_year"] == 2022


def test_pinned_version_filters_other_versions(client: TestClient) -> None:
    """历史会话锚定版本后，同文档其他版本不得进入引用。"""
    client.post(
        "/v1/docs/parse",
        json={
            "doc_id": "D-PIN",
            "version": 1,
            "title": "扭矩 v1",
            "doc_type": "repair",
            "authority_rank": 5,
            "sec_level": 1,
            "content": "前制动盘紧固扭矩 100 N·m。",
            "build": True,
        },
        headers=KG,
    )
    client.post(
        "/v1/docs/parse",
        json={
            "doc_id": "D-PIN",
            "version": 2,
            "title": "扭矩 v2",
            "doc_type": "repair",
            "authority_rank": 5,
            "sec_level": 1,
            "content": "前制动盘紧固扭矩 120 N·m。",
            "build": True,
        },
        headers=KG,
    )
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "前制动盘紧固扭矩是多少？",
            "variant_hint": GRANTED_VARIANT,
            "session_id": "sess-pin",
            "channel": "workbench",
            "pinned_versions": {"D-PIN": 1},
        },
        headers=KG,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error_code"] is None, body
    for c in body["citations"]:
        if c["doc_id"] == "D-PIN":
            assert c["version"] == 1


@pytest.mark.parametrize(
    "page",
    ["graph", "admin", "workbench", "recall", "owner", "cs", "dashboard", "tech"],
)
def test_ui_pages_are_served(client: TestClient, page: str) -> None:
    """前端入口页 —— 缺一个页面白名单项，对应页面就是 404。"""
    resp = client.get(f"/ui/{page}")
    assert resp.status_code == 200, resp.text
    assert "text/html" in resp.headers["content-type"]


def test_ui_index_is_served(client: TestClient) -> None:
    resp = client.get("/ui")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


def test_ui_page_rejects_path_traversal(client: TestClient) -> None:
    """页面名走白名单，不接受任意文件名（防路径穿越）。"""
    resp = client.get("/ui/..%2F..%2Fetc%2Fpasswd")
    assert resp.status_code == 404


def test_static_assets_are_served(client: TestClient) -> None:
    for asset in ("base.css", "base.js"):
        resp = client.get(f"/static/{asset}")
        assert resp.status_code == 200, asset
