"""FR-13 / PRD 11.4 链路追踪 Span 树 —— 单测。

**核心断言**：Span 树**不含正文**，只含哈希与脱敏摘要。
这是 PRD 11.4 的硬要求（"正文只存哈希+脱敏摘要"）——
trace 会进第三方追踪系统，带正文等于扩大数据暴露面。
"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.adapters.tracing_sink import (
    FanoutSpanSink,
    LangfuseSpanSink,
    OtlpHttpSpanSink,
    build_span_sink,
    dump_trace,
)
from vnokh.services.tracing import (
    ROOT_SPAN_NAME,
    SPAN_NAMES,
    MemorySpanSink,
    NullSpan,
    Span,
    Trace,
    Tracer,
    current_trace,
    hash_content,
    redact_text,
    span_scope,
)


# ============================ 脱敏 ============================
class TestRedaction:
    def test_redact_text_does_not_leak_content(self) -> None:
        secret = "我的VIN是LSVAA1234P1234567，手机13800138000"
        out = redact_text(secret)
        assert "LSVAA" not in out
        assert "13800138000" not in out
        assert "VIN" not in out

    def test_redact_text_reports_length_and_hash(self) -> None:
        text = "高压配电盒紧固扭矩 25 Nm"
        out = redact_text(text)
        assert f"len={len(text)}" in out
        assert hash_content(text) in out

    def test_redact_empty_string(self) -> None:
        assert redact_text("") == ""

    def test_hash_is_salted_and_stable(self) -> None:
        """哈希必须稳定（同内容同哈希）且带盐（不裸奔）。"""
        import hashlib

        text = "hello"
        h = hash_content(text)
        assert h == hash_content(text)
        bare = hashlib.sha256(text.encode()).hexdigest()[:16]
        assert h != bare

    def test_hash_differs_for_different_content(self) -> None:
        assert hash_content("a") != hash_content("b")


# ============================ Span 树 ============================
class TestTracer:
    def test_trace_builds_root_span(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            pass
        trace = sink.last()
        assert trace is not None
        assert trace.root.name == ROOT_SPAN_NAME
        assert trace.trace_id == "t-1"

    def test_span_names_match_prd_11_4(self) -> None:
        """PRD 11.4 的 Span 名必须与实现逐一对应。"""
        assert SPAN_NAMES == (
            "danger_trie",
            "intent_classify",
            "variant_extract",
            "prefilter",
            "entity_link",
            "graph_recall",
            "hybrid_recall",
            "authority_resolve",
            "batch_check",
            "generate",
            "output_gateway",
        )

    def test_nested_spans_form_tree(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            with span_scope("intent_classify") as sp:
                sp.attributes["intent"] = "repair"
                with span_scope("generate") as inner:
                    inner.attributes["tokens"] = 42
        trace = sink.last()
        assert trace is not None
        children = trace.root.children
        assert len(children) == 1
        assert children[0].name == "intent_classify"
        assert children[0].attributes["intent"] == "repair"
        assert len(children[0].children) == 1
        assert children[0].children[0].name == "generate"

    def test_span_attributes_are_preserved(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            with span_scope("generate") as sp:
                sp.attributes["answer_len"] = 128
        trace = sink.last()
        assert trace is not None
        assert trace.root.children[0].attributes["answer_len"] == 128

    def test_span_input_output_are_redacted(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            with span_scope("generate") as sp:
                sp.set_input("系统提示：请输出零件号")
                sp.set_output("零件号 ABC-12345")
        trace = sink.last()
        assert trace is not None
        sp = trace.root.children[0]
        assert "请输出零件号" not in sp.input_summary
        assert "ABC-12345" not in sp.output_summary
        assert sp.input_summary.startswith("[len=")

    def test_trace_root_input_is_redacted(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1") as ctx:
            ctx.set_input("我的车 VIN 是 LSVAA1234P1234567")
        trace = sink.last()
        assert trace is not None
        assert "LSVAA" not in trace.root.input_summary

    def test_span_records_duration(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            with span_scope("generate"):
                pass
        trace = sink.last()
        assert trace is not None
        assert trace.root.children[0].duration_ms >= 0
        assert trace.root.children[0].end_time is not None

    def test_span_records_exception(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with pytest.raises(ValueError):
            with tracer.trace("t-1"):
                with span_scope("generate"):
                    raise ValueError("boom")
        trace = sink.last()
        assert trace is not None
        assert "ValueError" in (trace.root.children[0].error or "")

    def test_trace_emitted_even_on_exception(self) -> None:
        """异常路径也必须留 trace —— 排查第 2 步依赖它。"""
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with pytest.raises(RuntimeError):
            with tracer.trace("t-1"):
                raise RuntimeError("x")
        assert sink.last() is not None

    def test_span_scope_without_trace_is_noop(self) -> None:
        """无活动 trace 时埋点必须零开销且不报错。"""
        with span_scope("generate") as sp:
            assert isinstance(sp, NullSpan)
            sp.attributes["x"] = 1
            sp.set_input("secret")
            sp.set_output("secret")

    def test_current_trace_returns_none_outside(self) -> None:
        assert current_trace() is None

    def test_current_trace_inside_trace(self) -> None:
        tracer = Tracer(MemorySpanSink())
        with tracer.trace("t-1"):
            assert current_trace() is not None
            assert current_trace().trace_id == "t-1"

    def test_disabled_tracer_does_not_emit(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink, enabled=False)
        with tracer.trace("t-1"):
            pass
        assert sink.last() is None

    def test_sink_failure_does_not_break_flow(self) -> None:
        """追踪后端挂掉**绝不能**影响主链路。"""

        class BrokenSink(MemorySpanSink):
            def emit(self, trace: Trace) -> None:
                raise RuntimeError("sink down")

        tracer = Tracer(BrokenSink())
        with tracer.trace("t-1"):
            pass  # 不应抛异常

    def test_memory_sink_is_bounded(self) -> None:
        sink = MemorySpanSink(capacity=3)
        tracer = Tracer(sink)
        for i in range(10):
            with tracer.trace(f"t-{i}"):
                pass
        assert len(sink.traces()) == 3

    def test_trace_flatten_returns_all_spans(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            with span_scope("a"):
                with span_scope("b"):
                    pass
        trace = sink.last()
        assert trace is not None
        names = [s.name for s in trace.flatten()]
        assert names == [ROOT_SPAN_NAME, "a", "b"]

    def test_trace_lookup_by_name(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1"):
            with span_scope("generate"):
                pass
        trace = sink.last()
        assert trace is not None
        assert trace.span("generate") is not None
        assert trace.span("nonexistent") is None


# ============================ OTLP 适配器 ============================
class TestOtlpSink:
    def _trace(self) -> Trace:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("trace-abcdef01"):
            with span_scope("generate") as sp:
                sp.attributes["tokens"] = 100
                sp.set_input("机密原文")
        return sink.last()

    def test_otlp_payload_structure(self) -> None:
        sink = OtlpHttpSpanSink("http://localhost:4318/v1/traces")
        payload = sink._to_otlp(self._trace())
        assert "resourceSpans" in payload
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(spans) == 2  # root + generate
        assert spans[0]["name"] == ROOT_SPAN_NAME
        assert spans[1]["name"] == "generate"

    def test_otlp_ids_are_normalized_hex(self) -> None:
        sink = OtlpHttpSpanSink("http://localhost:4318/v1/traces")
        payload = sink._to_otlp(self._trace())
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        for sp in spans:
            assert len(sp["traceId"]) == 32
            assert len(sp["spanId"]) == 16
            int(sp["traceId"], 16)
            int(sp["spanId"], 16)

    def test_otlp_payload_carries_no_plaintext(self) -> None:
        """OTLP 载荷里不能出现正文。"""
        sink = OtlpHttpSpanSink("http://localhost:4318/v1/traces")
        payload = sink._to_otlp(self._trace())
        blob = dump_trace(payload)
        assert "机密原文" not in blob

    def test_otlp_attribute_types(self) -> None:
        sink = OtlpHttpSpanSink("http://localhost:4318/v1/traces")
        payload = sink._to_otlp(self._trace())
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        gen = next(s for s in spans if s["name"] == "generate")
        attrs = {a["key"]: a["value"] for a in gen["attributes"]}
        assert attrs["tokens"]["intValue"] == "100"
        assert attrs["vnokh.input.summary"]["stringValue"].startswith("[len=")

    def test_otlp_timestamps_are_nanos(self) -> None:
        sink = OtlpHttpSpanSink("http://localhost:4318/v1/traces")
        payload = sink._to_otlp(self._trace())
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        for sp in spans:
            assert int(sp["startTimeUnixNano"]) > 0
            assert int(sp["endTimeUnixNano"]) >= int(sp["startTimeUnixNano"])

    def test_otlp_span_count_capped(self) -> None:
        sink = OtlpHttpSpanSink("http://x/v1/traces", max_spans_per_trace=2)
        sink2 = MemorySpanSink()
        tracer = Tracer(sink2)
        with tracer.trace("t-1"):
            for name in ("a", "b", "c"):
                with span_scope(name):
                    pass
        payload = sink._to_otlp(sink2.last())
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(spans) == 2

    def test_otlp_failure_is_counted_not_raised(self) -> None:
        sink = OtlpHttpSpanSink("http://127.0.0.1:1/v1/traces", timeout_s=0.1)
        sink.emit(self._trace())  # 不抛
        assert sink.stats["failed"] == 1


class TestLangfuseSink:
    def test_endpoint_built_from_base_url(self) -> None:
        sink = LangfuseSpanSink("http://langfuse.local")
        assert sink.endpoint.endswith("/api/public/otel/v1/traces")

    def test_endpoint_preserved_if_already_otel(self) -> None:
        sink = LangfuseSpanSink("http://langfuse.local/v1/traces")
        assert sink.endpoint == "http://langfuse.local/v1/traces"

    def test_auth_header_present_when_keys_given(self) -> None:
        sink = LangfuseSpanSink("http://langfuse.local", public_key="pk", secret_key="sk")
        assert "Authorization" in sink._headers
        assert sink._headers["Authorization"].startswith("Basic ")


class TestBuildSpanSink:
    def test_memory_provider(self) -> None:
        assert isinstance(build_span_sink("memory"), MemorySpanSink)

    def test_otlp_provider(self) -> None:
        sink = build_span_sink("otlp", base_url="http://localhost:4318/v1/traces")
        assert isinstance(sink, OtlpHttpSpanSink)

    def test_langfuse_provider(self) -> None:
        sink = build_span_sink("langfuse", base_url="http://langfuse.local")
        assert isinstance(sink, LangfuseSpanSink)

    def test_langfuse_keep_memory_fanout(self) -> None:
        sink = build_span_sink(
            "langfuse",
            base_url="http://langfuse.local",
            keep_memory=True,
        )
        assert isinstance(sink, FanoutSpanSink)
        kinds = {type(s).__name__ for s in sink.sinks}
        assert "MemorySpanSink" in kinds
        assert "LangfuseSpanSink" in kinds

    def test_fanout_emit_reaches_memory(self) -> None:
        mem = MemorySpanSink()
        remote = OtlpHttpSpanSink("http://127.0.0.1:1/v1/traces", timeout_s=0.05)
        fan = FanoutSpanSink([mem, remote])
        tracer = Tracer(fan)
        with tracer.trace("t-fan"):
            with span_scope("generate"):
                pass
        assert mem.last() is not None
        assert mem.last().trace_id == "t-fan"

    def test_unknown_provider_raises(self) -> None:
        with pytest.raises(ValueError):
            build_span_sink("nope")

    def test_missing_base_url_raises(self) -> None:
        with pytest.raises(ValueError):
            build_span_sink("otlp", base_url="")
        with pytest.raises(ValueError):
            build_span_sink("langfuse", base_url="")


# ============================ Span 模型 ============================
class TestSpanModel:
    def test_span_to_dict_is_json_safe(self) -> None:
        span = Span(
            name="x",
            span_id="s1",
            start_time=dt.datetime.now(dt.UTC),
        )
        d = span.to_dict()
        assert d["name"] == "x"
        assert d["children"] == []

    def test_trace_to_dict_roundtrip(self) -> None:
        sink = MemorySpanSink()
        tracer = Tracer(sink)
        with tracer.trace("t-1", user_id="u1", intent="repair"):
            with span_scope("generate"):
                pass
        trace = sink.last()
        assert trace is not None
        d = trace.to_dict()
        assert d["trace_id"] == "t-1"
        assert d["user_id"] == "u1"
        assert d["attributes"]["intent"] == "repair"
