"""FR-13 / PRD 11.4 —— 编排器 Span 树接线集成测试。

**核心断言**：

1. PRD 11.4 的 11 个 Span 名在真实问答流程中**全部出现**；
2. Span 树**不含正文**（只有哈希与长度）；
3. trace_id 与审计记录一致（合规追溯不断链）。
"""

from __future__ import annotations

import asyncio

import pytest

from vnokh.api.app import build_app, register_routes
from vnokh.domain.enums import Role, SecLevel
from vnokh.domain.models import Variant
from vnokh.services.permissions import Principal
from vnokh.services.tracing import SPAN_NAMES, MemorySpanSink

pytestmark = pytest.mark.integration

REPAIR_TEXT = """第一章 概述
本手册适用于星河 X5 2022 款旗舰版纯电车型。

表 1-1 高压配电盒紧固扭矩
项目 | 扭矩值 | 备注
配电盒螺栓 | 25 Nm | 使用专用工具

步骤 1. 断开高压电源并等待 5 分钟。
步骤 2. 使用专用工具紧固配电盒螺栓至 25 Nm。
"""

VARIANT = Variant(
    brand="星河",
    model="X5",
    model_year=2022,
    variant="旗舰",
    powertrain="纯电",
    market="中国",
)


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    monkeypatch.setenv("VNOKH_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    app = build_app()
    register_routes(app)
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c


@pytest.fixture
def seeded(app_client):
    """上传并建图一篇维修手册。"""
    r = app_client.post(
        "/v1/docs/parse",
        json={"doc_id": "d1", "title": "维修手册", "content": REPAIR_TEXT, "build": True},
        headers={"X-Actor-Id": "tech-1"},
    )
    assert r.status_code == 200, r.text
    return app_client


def _principal() -> Principal:
    return Principal(
        user_id="tech-1",
        role=Role.TECH_4S,
        sec_level_ceiling=SecLevel.L2_RESTRICTED,
        authorized_variants=(VARIANT,),
        owned_vin_scopes=(),
    )


def _run_query(client) -> object:
    st = client.app.state.vnokh
    resp = asyncio.run(
        st.orchestrator.query(
            _request(),
            _principal(),
        )
    )
    return resp


def _request():
    from vnokh.services.orchestrator import QueryRequest

    return QueryRequest(
        query="高压配电盒紧固扭矩多少",
        session_id="s-trace",
        variant_hint=VARIANT,
    )


class TestOrchestratorSpanWiring:
    def test_tracer_is_assembled(self, app_client) -> None:
        st = app_client.app.state.vnokh
        assert st.tracer is not None
        assert st.tracer.enabled is True
        assert isinstance(st.tracer.sink, MemorySpanSink)

    def test_query_produces_trace(self, seeded) -> None:
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        assert trace.root.name == "query"

    def test_all_prd_span_names_present(self, seeded) -> None:
        """PRD 11.4 的 11 个 Span 名必须全部出现在真实流程中。"""
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        names = {s.name for s in trace.flatten()}
        missing = set(SPAN_NAMES) - names
        assert not missing, f"缺少 span：{sorted(missing)}"

    def test_span_execution_order_matches_prd(self, seeded) -> None:
        """执行顺序必须与 PRD 11.4 的树一致（顺序即排查线索）。"""
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        order = [s.name for s in trace.root.children]
        # prefilter 出现两次（构型 ACL + 内容 ACL），其余按序
        assert order.index("danger_trie") < order.index("intent_classify")
        assert order.index("intent_classify") < order.index("variant_extract")
        assert order.index("variant_extract") < order.index("entity_link")
        assert order.index("entity_link") < order.index("hybrid_recall")
        assert order.index("hybrid_recall") < order.index("graph_recall")
        assert order.index("graph_recall") < order.index("batch_check")
        assert order.index("batch_check") < order.index("generate")
        assert order.index("generate") < order.index("authority_resolve")
        assert order.index("authority_resolve") < order.index("output_gateway")

    def test_span_tree_carries_no_plaintext(self, seeded) -> None:
        """★ 核心断言：Span 树里不能出现提问原文或答案原文。"""
        resp = _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        blob = str(trace.to_dict())
        assert "高压配电盒紧固扭矩多少" not in blob
        assert resp.answer not in blob
        # 摘要应形如 [len=N sha256=...]
        assert trace.root.input_summary.startswith("[len=")

    def test_danger_interrupt_still_traced(self, seeded) -> None:
        """危险中断路径也要留 trace（排查第 2 步依赖）。"""
        st = seeded.app.state.vnokh
        from vnokh.services.orchestrator import QueryRequest

        asyncio.run(
            st.orchestrator.query(
                QueryRequest(query="我电池热失控冒烟了怎么办", session_id="s-d"),
                _principal(),
            )
        )
        trace = st.tracer.sink.last()
        assert trace is not None
        names = {s.name for s in trace.flatten()}
        assert "danger_trie" in names

    def test_trace_id_matches_audit_trace_id(self, seeded) -> None:
        """trace_id 必须与审计记录一致 —— 否则合规追溯断链。"""
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        audit = st.observability.audit.records()
        assert audit, "应有审计记录"
        assert any(r.trace_id == trace.trace_id for r in audit)

    def test_output_gateway_span_records_block_reason(self, seeded) -> None:
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        gw = trace.span("output_gateway")
        assert gw is not None
        assert "blocked" in gw.attributes
        assert "failed_checks" in gw.attributes

    def test_generate_span_records_lengths(self, seeded) -> None:
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        gen = trace.span("generate")
        assert gen is not None
        assert gen.attributes["prompt_len"] > 0
        assert gen.attributes["answer_len"] > 0

    def test_hybrid_recall_span_records_per_source(self, seeded) -> None:
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        span = trace.span("hybrid_recall")
        assert span is not None
        assert "per_source" in span.attributes

    def test_variant_extract_span_records_variant_id(self, seeded) -> None:
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        span = trace.span("variant_extract")
        assert span is not None
        assert span.attributes["variant_id"] == VARIANT.variant_id


class TestTraceEndpoints:
    def test_traces_endpoint_lists_traces(self, seeded) -> None:
        _run_query(seeded)
        r = seeded.get("/v1/traces?limit=5")
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is True
        assert body["count"] >= 1
        assert body["traces"][0]["root"]["name"] == "query"

    def test_traces_endpoint_has_no_plaintext(self, seeded) -> None:
        _run_query(seeded)
        r = seeded.get("/v1/traces?limit=5")
        assert "高压配电盒紧固扭矩多少" not in r.text

    def test_trace_detail_by_id(self, seeded) -> None:
        _run_query(seeded)
        st = seeded.app.state.vnokh
        trace = st.tracer.sink.last()
        assert trace is not None
        r = seeded.get(f"/v1/traces/{trace.trace_id}")
        assert r.status_code == 200
        assert r.json()["trace"]["trace_id"] == trace.trace_id

    def test_trace_detail_unknown_id_returns_none(self, seeded) -> None:
        r = seeded.get("/v1/traces/does-not-exist")
        assert r.status_code == 200
        assert r.json()["trace"] is None
