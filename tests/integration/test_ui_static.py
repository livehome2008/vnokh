"""前端集成测试（FR-7.5 / FR-9 / FR-10 / 第 12 章）。

覆盖三件事：

1. **页面可达** —— 每个工作台路由返回 200，且是预期的 HTML；
2. **静态资源可达** —— 页面引用的 CSS / JS 都能取到（防止 404 静默坏掉）；
3. **关键元素在位** —— 页面含该工作台的核心 DOM 契约
   （构型选择器 / 引用抽屉 / 处置卡位 / 五模式复选 / 图表容器……），
   以及 **API 契约对齐** —— 前端调用的接口都真实存在。

**为什么要有这一层**：前端是零构建的原生 HTML/JS，
没有编译期检查 —— 元素 id 写错、接口路径写错，只会在浏览器里
静默失效（按钮点了没反应、抽屉永远是空的）。这些测试把
"页面能打开且接得上后端"变成 CI 可验证的契约。
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import UI_PAGES, build_app, register_routes

pytestmark = pytest.mark.integration


@pytest.fixture
def client() -> TestClient:
    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


# ============================ 1. 页面可达 ============================

#: 工作台路由 → (标题关键字, 必须出现的关键元素 id)
#:
#: 这些 id 是**各页面的 DOM 契约** —— 页面 JS 按 id 取元素，
#: 改 id 就等于改契约（前端零构建，没有编译期检查兜底）。
UI_CONTRACTS: dict[str, tuple[str, tuple[str, ...]]] = {
    # FR-7.5：力导向画布 + 边类型图例 + 构型切片 + 社区折叠 + 节点检索
    "graph": (
        "图谱浏览器",
        ("canvas", "arrow-fact", "arrow-inferred", "arrow-temporal",
         "v-Brand", "v-Year", "collapse-communities", "search-input"),
    ),
    # FR-9：售后工程师工作台 —— 构型六元组 + 提问 + 引用抽屉
    "workbench": (
        "工作台",
        ("v-Brand", "v-Model", "v-Year", "v-Variant", "v-Powertrain", "v-Market",
         "query-input", "ask-btn", "citation-drawer", "citation-count",
         "copy-answer-btn", "export-answer-btn", "pin-version-btn"),
    ),
    # FR-9：4S 技师平板 —— 弱网 / 拍照 OCR / 离线缓存
    "tech": (
        "技师平板",
        ("weak-net", "photo-input", "ocr-text", "ocr-btn", "query", "ask-btn",
         "cache-btn", "export-btn", "answer-area", "t-Brand", "t-Year"),
    ),
    # FR-9 / M1：管理后台 —— 复核队列 / 对齐审核 / 文档入库 / 效力台账
    "admin": (
        "管理后台",
        ("review-list", "review-refresh", "align-submit", "align-r1", "align-r2",
         "up-run", "sc-run", "pa-run", "conflict-list", "comm-build", "audit-list",
         "export-list", "export-refresh"),
    ),
    # FR-10：召回测试台 —— 五模式对比 + 重叠矩阵 + 多跳路径 + 评测
    "recall": (
        "召回测试台",
        ("query", "run-btn", "mode-results", "overlap-box",
         "path-src", "path-dst", "path-btn", "eval-run", "eval-report"),
    ),
    # FR-9：车主端 —— 语音优先 + 卡片式 + 车辆信息 + 身份切换
    "owner": (
        "车主助手",
        ("query", "ask-btn", "mic-btn", "car-info", "answer-area", "identity-btn"),
    ),
    # FR-9：客服坐席 —— 话术 + 来源核对 + 实时路由 + 反馈回流
    "cs": (
        "客服坐席助手",
        ("query", "ask-btn", "script-text", "citation-drawer",
         "cs-Brand", "cs-Year", "cs-lock", "rt-targets", "rt-btn", "fb-up", "fb-down"),
    ),
    # 第 12 章：运营看板 —— 指标块 / 四张图 / 原始指标 / trace 树
    "dashboard": (
        "运营看板",
        ("db-tiles", "chart-adoption", "chart-cache", "chart-edges", "chart-cost",
         "raw-metrics", "trace-list", "trace-refresh"),
    ),
}


def test_ui_index_reachable(client: TestClient) -> None:
    """导航门户页可达。"""
    resp = client.get("/ui")
    assert resp.status_code == 200, resp.text
    assert "text/html" in resp.headers["content-type"]
    assert "VNOKH" in resp.text


@pytest.mark.parametrize("page", sorted(UI_CONTRACTS))
def test_ui_page_reachable(client: TestClient, page: str) -> None:
    """每个工作台路由返回 200。"""
    resp = client.get(f"/ui/{page}")
    assert resp.status_code == 200, resp.text
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.parametrize("page", sorted(UI_CONTRACTS))
def test_ui_page_contract(client: TestClient, page: str) -> None:
    """页面含该工作台的核心 DOM 契约。"""
    title_kw, element_ids = UI_CONTRACTS[page]
    resp = client.get(f"/ui/{page}")
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert title_kw in body, f"{page} 页面标题应含「{title_kw}」"
    for eid in element_ids:
        assert f'id="{eid}"' in body, f"{page} 页面缺少元素 id={eid}"


def test_unknown_ui_page_404(client: TestClient) -> None:
    """未登记的页面名 → 404（白名单，防路径穿越）。"""
    assert client.get("/ui/nope").status_code == 404
    assert client.get("/ui/../app.py").status_code == 404
    assert client.get("/ui/app.py").status_code == 404


def test_ui_pages_registry_matches_files() -> None:
    """路由白名单里的文件都真实存在。"""
    from vnokh.api.app import STATIC_DIR

    for page, filename in UI_PAGES.items():
        assert (STATIC_DIR / filename).is_file(), f"{page} → {filename} 缺失"


# ============================ 2. 静态资源 ============================

#: 所有页面共用的基础资源
SHARED_ASSETS = ("base.css", "base.js", "qa.js")


@pytest.mark.parametrize("asset", SHARED_ASSETS)
def test_shared_static_asset_reachable(client: TestClient, asset: str) -> None:
    """共享 CSS / JS 可达。"""
    resp = client.get(f"/static/{asset}")
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("page", sorted(UI_CONTRACTS))
def test_page_referenced_assets_exist(client: TestClient, page: str) -> None:
    """页面里引用的每个 /static 资源都真实可取。"""
    body = client.get(f"/ui/{page}").text
    refs = set(re.findall(r'(?:href|src)="(/static/[^"]+)"', body))
    assert refs, f"{page} 页面没有引用任何静态资源"
    for ref in sorted(refs):
        resp = client.get(ref)
        assert resp.status_code == 200, f"{page} 引用的 {ref} 取不到"


# ============================ 3. API 契约对齐 ============================

#: 前端会调用的接口 → 期望的 HTTP 方法
FRONTEND_API_CONTRACT: list[tuple[str, str]] = [
    ("/v1/chat/query", "POST"),
    ("/v1/graph/neighbors", "POST"),
    ("/v1/graph/path", "POST"),
    ("/v1/graph/node", "GET"),
    ("/v1/graph/nodes", "GET"),
    ("/v1/graph/chunk", "GET"),
    ("/v1/recall/compare", "POST"),
    ("/v1/review/queue", "GET"),
    ("/v1/align/review", "POST"),
    ("/v1/docs/parse", "POST"),
    ("/v1/docs/scan", "POST"),
    ("/v1/docs/upload", "POST"),
    ("/v1/docs/authoritative", "POST"),
    ("/v1/realtime/route", "POST"),
    ("/v1/feedback", "POST"),
    ("/v1/feedback/clusters", "GET"),
    ("/v1/ops/p0-escalations", "GET"),
    ("/v1/account/purge-pending", "POST"),
    ("/v1/recall/golden", "GET"),
    ("/v1/recall/golden", "POST"),
    ("/v1/recall/golden/run", "POST"),
    ("/v1/variants/batches", "GET"),
    ("/v1/variants/batches", "POST"),
    ("/v1/eval/run", "POST"),
    ("/v1/eval/report", "GET"),
    ("/v1/traces", "GET"),
    ("/v1/audit/log", "GET"),
    ("/v1/export/request", "POST"),
    ("/v1/export/queue", "GET"),
    ("/v1/ocr/ingest", "POST"),
    ("/v1/chat/query/stream", "POST"),
    ("/v1/variants/catalog", "GET"),
    ("/v1/security/hash-intel", "GET"),
    ("/v1/security/egress-probe", "POST"),
    ("/v1/sessions/purge-expired", "POST"),
    ("/metrics", "GET"),
]


@pytest.mark.parametrize("path,method", FRONTEND_API_CONTRACT)
def test_frontend_api_contract_exists(client: TestClient, path: str, method: str) -> None:
    """前端调用的接口必须真实存在（路径 + 方法都对得上）。"""
    routes = {
        (r.path, tuple(sorted(r.methods or [])))
        for r in client.app.routes
        if hasattr(r, "methods")
    }
    # OpenAPI 里 methods 是集合；我们只关心该方法是否在路由上
    matched = [
        p for p, methods in routes if p == path and method in methods
    ]
    assert matched, f"{method} {path} 不存在 —— 前端会拿到 404"


def test_openapi_lists_frontend_apis(client: TestClient) -> None:
    """OpenAPI 文档里能查到前端依赖的接口（契约可视化）。"""
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    for path, _method in FRONTEND_API_CONTRACT:
        assert path in paths, f"{path} 未出现在 OpenAPI 契约里"


# ============================ 4. 共享内核契约 ============================

def test_base_js_exposes_shared_api(client: TestClient) -> None:
    """``VNOKH`` 共享内核必须导出各页面依赖的成员。"""
    body = client.get("/static/base.js").text
    for member in (
        "api", "apiGet", "apiPost", "toast", "esc", "clear",
        "bindActor", "readVariant", "variantFilled", "stripChunkMarkers",
        "bindCascadeVariant",
    ):
        assert member in body, f"base.js 未导出 {member}"


def test_qa_js_exposes_shared_engine(client: TestClient) -> None:
    """``QA`` 共享问答内核必须导出各页面依赖的成员。"""
    body = client.get("/static/qa.js").text
    for member in (
        "ask", "renderAnswer", "citationList", "authorityBar",
        "dispositionCard", "relationChain", "expandCitation", "copyAnswer",
    ):
        assert member in body, f"qa.js 未导出 {member}"


def test_identity_header_injected_by_client(client: TestClient) -> None:
    """前端客户端**自动**注入身份头 —— 页面不需要手写。"""
    body = client.get("/static/base.js").text
    assert "X-Actor-Id" in body
    assert "getActor()" in body


def test_strip_chunk_markers_removes_internal_ids(client: TestClient) -> None:
    """术语清洗：答案正文里的内部 chunk_uid 必须被去掉。"""
    body = client.get("/static/base.js").text
    assert "stripChunkMarkers" in body
    # 正则要能吃下形如 [tsb-brake-v1-0001] 的标记
    assert re.search(r"\\\[.*?\\\]", body), "stripChunkMarkers 缺少标记正则"
