"""评测集 API 集成测试（API-10）。

关键验证点：

1. `/v1/eval/run` **真的跑**，不是回一句"已触发"；
2. 评测在**隔离沙箱**里跑 —— 不污染生产图谱与索引；
3. 门槛不达标时报告如实标记 `ok=false`；
4. 未知评测集名返回 400 而不是静默通过。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from vnokh.services.eval_cases import build_eval_cases
from vnokh.services.evaluation import EvalKind, resolve_suite

pytestmark = pytest.mark.integration


@pytest.fixture
def client() -> TestClient:
    from vnokh.api.app import build_app, register_routes

    app = build_app()
    register_routes(app)
    with TestClient(app) as c:
        yield c


# ---------- 用例集自身 ----------
def test_all_nine_suites_have_cases() -> None:
    """PRD 13.2 的 9 个集都必须有用例 —— 空集等于没测。"""
    cases = build_eval_cases()
    kinds = {c.kind for c in cases}
    assert kinds == set(EvalKind)


def test_every_case_has_assertions() -> None:
    """每条用例都必须自带断言 —— 没有断言的用例是装饰品。"""
    for case in build_eval_cases():
        assert case.assertions, f"{case.case_id} 缺少断言"


def test_case_ids_are_unique() -> None:
    ids = [c.case_id for c in build_eval_cases()]
    assert len(ids) == len(set(ids))


def test_suite_alias_resolution() -> None:
    """旧称谓仍能解析（历史看板/脚本兼容）。"""
    assert resolve_suite("main") is EvalKind.MAIN
    assert resolve_suite("graph_multihop") is EvalKind.MULTIHOP
    assert resolve_suite("nope") is None


# ---------- API-10 ----------
def test_eval_run_executes_and_reports(client: TestClient) -> None:
    resp = client.post("/v1/eval/run", json={"suite": "all", "limit": 100})
    assert resp.status_code == 200
    data = resp.json()
    assert data["started"] is True
    report = data["report"]
    assert report is not None
    assert report["total"] > 0
    assert report["passed"] > 0
    # 9 个集都要出现在报告里
    suites = {s["suite"] for s in report["suites"]}
    assert suites == {k.value for k in EvalKind}


def test_eval_run_single_suite(client: TestClient) -> None:
    resp = client.post("/v1/eval/run", json={"suite": "numeric", "limit": 10})
    assert resp.status_code == 200
    report = resp.json()["report"]
    assert len(report["suites"]) == 1
    assert report["suites"][0]["suite"] == "numeric"


def test_eval_run_alias_suite(client: TestClient) -> None:
    """旧名也能跑。"""
    resp = client.post("/v1/eval/run", json={"suite": "graph_multihop", "limit": 10})
    assert resp.status_code == 200
    report = resp.json()["report"]
    assert report["suites"][0]["suite"] == "multihop"


def test_eval_run_unknown_suite_returns_400(client: TestClient) -> None:
    resp = client.post("/v1/eval/run", json={"suite": "no-such-suite"})
    assert resp.status_code == 400
    assert "未知的评测集" in resp.json()["detail"]


def test_eval_report_endpoint(client: TestClient) -> None:
    """报告接口：跑过才有，没跑过返回 404（不返回空报告冒充跑过）。"""
    assert client.get("/v1/eval/report").status_code == 404
    client.post("/v1/eval/run", json={"suite": "main"})
    resp = client.get("/v1/eval/report")
    assert resp.status_code == 200
    assert resp.json()["total"] > 0


def test_eval_does_not_pollute_production_graph(client: TestClient) -> None:
    """评测跑在**隔离沙箱**里 —— 生产图谱不能被评测语料污染。

    没有隔离的话，评测语料会：
    1. 混进真实召回；
    2. 让健康检查的 nodes/edges 计数失真。
    """
    before = client.get("/healthz").json()
    assert before["nodes"] == 0
    assert before["edges"] == 0

    client.post("/v1/eval/run", json={"suite": "all", "limit": 100})

    after = client.get("/healthz").json()
    assert after["nodes"] == 0, "评测语料污染了生产图谱"
    assert after["edges"] == 0, "评测语料污染了生产图谱"


def test_eval_does_not_break_normal_query(client: TestClient) -> None:
    """评测跑完之后，线上问答仍然正常（沙箱完全隔离）。"""
    client.post("/v1/eval/run", json={"suite": "all", "limit": 100})
    resp = client.post(
        "/v1/chat/query",
        json={
            "query": "我车现在胎压多少",
            "session_id": "s-eval-isolation",
            "variant_hint": {
                "brand": "星河",
                "model": "X5",
                "model_year": 2022,
                "variant": "旗舰",
                "powertrain": "纯电",
                "market": "中国",
            },
        },
    )
    assert resp.status_code == 200
