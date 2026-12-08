"""可观测性单元测试（FR-13 / PRD 11.1 指标 / SEC-8 审计）。"""

from __future__ import annotations

import datetime as dt
import json

from vnokh.services.observability import (
    AuditLog,
    AuditRecord,
    MetricsRegistry,
    Observability,
    declare_core_metrics,
)


# ============================ 指标 ============================
def test_gauge_is_rendered() -> None:
    m = MetricsRegistry()
    m.describe("vnokh_test", "测试指标")
    m.set_gauge("vnokh_test", 3.5)
    text = m.render()
    assert "vnokh_test 3.5" in text
    assert "# TYPE vnokh_test gauge" in text


def test_gauge_with_labels() -> None:
    m = MetricsRegistry()
    m.set_gauge("vnokh_recall_hits", 7, source="vector")
    assert 'vnokh_recall_hits{source="vector"} 7' in m.render()


def test_counter_accumulates() -> None:
    m = MetricsRegistry()
    m.inc_counter("vnokh_query_total")
    m.inc_counter("vnokh_query_total")
    m.inc_counter("vnokh_query_total", value=3)
    text = m.render()
    assert "vnokh_query_total 5" in text
    assert "# TYPE vnokh_query_total counter" in text


def test_counter_with_labels_are_separate_series() -> None:
    m = MetricsRegistry()
    m.inc_counter("vnokh_query_error_total", error_code="4031")
    m.inc_counter("vnokh_query_error_total", error_code="4290")
    text = m.render()
    assert 'vnokh_query_error_total{error_code="4031"} 1' in text
    assert 'vnokh_query_error_total{error_code="4290"} 1' in text


def test_histogram_renders_buckets_sum_count() -> None:
    m = MetricsRegistry()
    m.describe("vnokh_query_latency_ms", "延迟")
    m.observe("vnokh_query_latency_ms", 12.0)
    m.observe("vnokh_query_latency_ms", 120.0)
    text = m.render()
    assert "vnokh_query_latency_ms_bucket" in text
    assert "vnokh_query_latency_ms_count 2" in text
    assert "vnokh_query_latency_ms_sum 132" in text


def test_histogram_bucket_is_cumulative() -> None:
    m = MetricsRegistry()
    m.observe("vnokh_x", 3.0)
    m.observe("vnokh_x", 30.0)
    text = m.render()
    # le="5" 只含 3.0；le="50" 含两个
    assert 'vnokh_x_bucket{le="5"} 1' in text
    assert 'vnokh_x_bucket{le="50"} 2' in text


def test_core_metrics_are_declared() -> None:
    m = MetricsRegistry()
    declare_core_metrics(m)
    text = m.render()
    for name in (
        "vnokh_graph_edge_type_ratio",
        "vnokh_alignment_pending_count",
        "vnokh_inference_decay_blocked_total",
        "vnokh_provenance_missing_total",
        "vnokh_graph_query_timeout_total",
    ):
        assert name in text


def test_poison_metrics_are_declared() -> None:
    """SEC-2 投毒防线指标必须已声明（否则渲染不出来）。"""
    m = MetricsRegistry()
    declare_core_metrics(m)
    text = m.render()
    for name in (
        "vnokh_poison_blocked_total",
        "vnokh_poison_stripped_total",
        "vnokh_poison_quarantined_total",
        "vnokh_graph_poison_downgraded_total",
        "vnokh_graph_dual_confirm_pending_count",
    ):
        assert name in text


# ============================ 审计 ============================
def _record(**kwargs) -> AuditRecord:
    base = {
        "trace_id": "trace-1",
        "timestamp": dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        "user_id": "tech1",
        "role": "tech_4s",
        "ip": "10.0.0.1",
        "query": "P0AFA 怎么处理",
        "answer": "按手册检查高压回路",
        "intent": "repair",
    }
    base.update(kwargs)
    return AuditRecord(**base)


def test_audit_record_is_stored() -> None:
    log = AuditLog()
    log.record(_record())
    assert len(log) == 1
    assert log.records()[0].query == "P0AFA 怎么处理"


def test_audit_record_contains_all_required_fields() -> None:
    """SEC-8 必记字段。"""
    log = AuditLog()
    log.record(
        _record(
            hit_docs=("doc-1",),
            hit_paths=(("n1", "n2"),),
            edge_types=("fact",),
            permission_decisions=("ok",),
            redactions=("VIN",),
            danger_hit=False,
            cost_cny=0.01,
        )
    )
    record = log.records()[0]
    payload = json.loads(record.to_json())
    for field in (
        "trace_id",
        "timestamp",
        "user_id",
        "role",
        "ip",
        "query",
        "answer",
        "intent",
        "hit_docs",
        "hit_paths",
        "edge_types",
        "permission_decisions",
        "redactions",
        "danger_hit",
        "cost_cny",
    ):
        assert field in payload


def test_audit_export_is_jsonl() -> None:
    log = AuditLog()
    log.record(_record())
    log.record(_record(trace_id="trace-2"))
    lines = log.export_jsonl().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["trace_id"] == "trace-1"
    assert json.loads(lines[1])["trace_id"] == "trace-2"


def test_audit_respects_capacity() -> None:
    log = AuditLog(capacity=3)
    for i in range(10):
        log.record(_record(trace_id=f"t-{i}"))
    assert len(log) == 3
    # 环形缓冲保留最新的
    assert log.records()[-1].trace_id == "t-9"


def test_audit_sink_is_called() -> None:
    received: list[AuditRecord] = []
    log = AuditLog(sink=received.append)
    log.record(_record())
    assert len(received) == 1


def test_audit_clear() -> None:
    log = AuditLog()
    log.record(_record())
    log.clear()
    assert len(log) == 0


# ============================ 组合 ============================
def test_trace_ids_are_unique() -> None:
    obs = Observability()
    ids = {obs.next_trace_id() for _ in range(100)}
    assert len(ids) == 100


def test_observability_records_audit() -> None:
    obs = Observability()
    obs.record(_record())
    assert len(obs.audit) == 1
