"""SEC-8 审计持久化单元测试。

覆盖：
- 领域模型（字段完备性 / JSON 往返）
- SQLite 审计存储（append-only / 查询 / 保留期清理 / 个保法删除）
- 进程内审计存储（同端口行为）
- AuditService（字段口径统一）
- 装配层（provider 分发 + prod 禁用 memory）
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from vnokh.adapters.audit_store import InMemoryAuditStore, SQLiteAuditStore
from vnokh.config import AppConfig, ConfigError
from vnokh.domain.audit import (
    AUDIT_RETENTION_DAYS,
    BUSINESS_LOG_RETENTION_DAYS,
    AuditCategory,
    AuditRecord,
)
from vnokh.services.assembly import build_audit_store
from vnokh.services.audit import AuditService
from vnokh.services.observability import AuditLog


# ============================ 领域模型 ============================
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


def test_sec8_required_fields_are_present() -> None:
    """SEC-8 必记字段：提问/答案原文、意图、命中文档、命中路径与边型、
    用户、时间、IP、trace_id、权限判定、脱敏记录、对齐、图谱变更、效力裁决。
    """
    record = _record(
        hit_docs=("doc-1",),
        hit_paths=(("n1", "n2"),),
        edge_types=("fact",),
        permission_decisions=("ok",),
        redactions=("VIN",),
    )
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
        "category",
        "action",
        "target",
        "details",
    ):
        assert field in payload, f"SEC-8 必记字段缺失：{field}"


def test_audit_record_round_trips_through_json() -> None:
    """记录写入 → 读回，字段不丢（持久化的基本要求）。"""
    record = _record(
        hit_docs=("doc-1", "doc-2"),
        hit_paths=(("a", "b", "c"),),
        edge_types=("fact", "inferred"),
        permission_decisions=("doc:doc-1:allow",),
        redactions=("VIN",),
        category=AuditCategory.QUERY,
        action="query",
        target="doc-1",
        details={"k": "v"},
    )
    restored = AuditRecord.from_json(record.to_json())
    assert restored.trace_id == record.trace_id
    assert restored.hit_docs == record.hit_docs
    assert restored.hit_paths == record.hit_paths
    assert restored.edge_types == record.edge_types
    assert restored.permission_decisions == record.permission_decisions
    assert restored.redactions == record.redactions
    assert restored.details == record.details
    assert restored.category == record.category
    assert restored.timestamp == record.timestamp


def test_retention_constants_match_sec8() -> None:
    """SEC-8：审计保留 180 天，业务日志保留 90 天。"""
    assert AUDIT_RETENTION_DAYS == 180
    assert BUSINESS_LOG_RETENTION_DAYS == 90


def test_audit_categories_cover_five_event_families() -> None:
    """SEC-8 的五类必记：问答 / 对齐 / 图谱变更 / 效力裁决 / 脱敏。"""
    assert set(AuditCategory.ALL) == {
        "query",
        "alignment",
        "graph_change",
        "authority",
        "redaction",
    }


# ============================ SQLite 存储 ============================
def test_sqlite_store_persists_and_reads_back(tmp_path) -> None:
    """写入后从存储读回（不只是内存缓存）。"""
    path = tmp_path / "audit.db"
    store = SQLiteAuditStore(path)
    store.append(_record(trace_id="t-1"))
    store.append(_record(trace_id="t-2"))

    records = store.query()
    assert len(records) == 2
    assert [r.trace_id for r in records] == ["t-1", "t-2"]
    assert records[0].query == "P0AFA 怎么处理"


def test_sqlite_store_survives_reopen(tmp_path) -> None:
    """**进程重启后审计仍在** —— 这是 SEC-8 持久化的核心诉求。"""
    path = tmp_path / "audit.db"
    store = SQLiteAuditStore(path)
    store.append(_record(trace_id="t-1"))
    store.close()

    reopened = SQLiteAuditStore(path)
    records = reopened.query()
    assert len(records) == 1
    assert records[0].trace_id == "t-1"


def test_sqlite_store_is_append_only(tmp_path) -> None:
    """只读性：存储层没有单条记录的修改入口。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    # 端口协议刻意不提供 update —— 用 duck typing 断言
    assert not hasattr(store, "update")
    assert not hasattr(store, "update_record")
    assert not hasattr(store, "modify")
    # 只允许 append 作为单条写入口
    assert hasattr(store, "append")


def test_sqlite_store_query_filters(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    store.append(_record(user_id="u1", category=AuditCategory.QUERY))
    store.append(_record(user_id="u2", category=AuditCategory.ALIGNMENT))
    store.append(_record(user_id="u1", category=AuditCategory.GRAPH_CHANGE))

    assert len(store.query(user_id="u1")) == 2
    assert len(store.query(category=AuditCategory.ALIGNMENT)) == 1
    assert len(store.query(user_id="u1", category=AuditCategory.QUERY)) == 1
    assert len(store.query(trace_id="trace-1")) == 3
    assert len(store.query(limit=1)) == 1
    assert len(store.query(limit=1, offset=1)) == 1


def test_sqlite_store_query_by_time_range(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    store.append(_record(timestamp=dt.datetime(2026, 1, 1, tzinfo=dt.UTC)))
    store.append(_record(timestamp=dt.datetime(2026, 6, 1, tzinfo=dt.UTC)))
    store.append(_record(timestamp=dt.datetime(2026, 12, 1, tzinfo=dt.UTC)))

    since = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    until = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
    records = store.query(since=since, until=until)
    assert len(records) == 1
    assert records[0].timestamp.month == 6


def test_sqlite_store_purges_expired_records(tmp_path) -> None:
    """保留期到期清理（SEC-8：180 天）。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    old = dt.datetime.now(dt.UTC) - dt.timedelta(days=200)
    fresh = dt.datetime.now(dt.UTC)
    store.append(_record(timestamp=old, trace_id="old"))
    store.append(_record(timestamp=fresh, trace_id="fresh"))

    removed = store.purge_expired(retention_days=AUDIT_RETENTION_DAYS)
    assert removed == 1
    remaining = store.query()
    assert len(remaining) == 1
    assert remaining[0].trace_id == "fresh"


def test_sqlite_store_purge_expired_with_zero_is_noop(tmp_path) -> None:
    """``retention_days <= 0`` 视为"不清理" —— 不静默删光数据。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    store.append(_record())
    assert store.purge_expired(retention_days=0) == 0
    assert store.count() == 1


def test_sqlite_store_purges_user(tmp_path) -> None:
    """个保法可删除：整用户删除。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    store.append(_record(user_id="u1"))
    store.append(_record(user_id="u1"))
    store.append(_record(user_id="u2"))

    assert store.purge_user("u1") == 2
    assert store.count() == 1
    assert store.query()[0].user_id == "u2"


def test_sqlite_store_count_and_health(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    assert store.count() == 0
    assert store.health() is True
    store.append(_record())
    assert store.count() == 1


def test_sqlite_store_creates_parent_directory(tmp_path) -> None:
    """路径的父目录不存在时自动创建（避免运维踩坑）。"""
    path = tmp_path / "nested" / "deeper" / "audit.db"
    store = SQLiteAuditStore(path)
    store.append(_record())
    assert path.exists()
    assert store.count() == 1


# ============================ 进程内存储 ============================
def test_inmemory_store_behaves_like_the_port() -> None:
    store = InMemoryAuditStore()
    store.append(_record(user_id="u1"))
    store.append(_record(user_id="u2"))
    assert store.count() == 2
    assert len(store.query(user_id="u1")) == 1
    assert store.purge_user("u1") == 1
    assert store.count() == 1
    assert store.health() is True


# ============================ AuditLog 双写 ============================
def test_audit_log_writes_to_both_memory_and_store(tmp_path) -> None:
    """双写：内存（快查）+ 持久化（合规）。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    log = AuditLog(store=store)
    log.record(_record())
    assert len(log) == 1
    assert log.persistent is True
    assert len(store.query()) == 1


def test_audit_log_without_store_is_pure_memory() -> None:
    log = AuditLog()
    log.record(_record())
    assert log.persistent is False
    assert len(log) == 1


def test_audit_log_reads_from_store_when_configured(tmp_path) -> None:
    """进程重启后内存为空，但持久化数据必须能查。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    store.append(_record(trace_id="persisted"))

    log = AuditLog(store=store)
    records = log.records()
    assert len(records) == 1
    assert records[0].trace_id == "persisted"


def test_audit_log_query_filters(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    log = AuditLog(store=store)
    log.record(_record(user_id="u1", category=AuditCategory.QUERY))
    log.record(_record(user_id="u2", category=AuditCategory.ALIGNMENT))
    assert len(log.query(user_id="u1")) == 1
    assert len(log.query(category=AuditCategory.ALIGNMENT)) == 1


def test_audit_log_export_jsonl_from_store(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    log = AuditLog(store=store)
    log.record(_record(trace_id="t-1"))
    log.record(_record(trace_id="t-2"))
    lines = log.export_jsonl().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["trace_id"] == "t-1"


def test_audit_log_clear_does_not_touch_store(tmp_path) -> None:
    """``clear`` 只清内存态 —— 持久化数据的删除必须走显式 purge。"""
    store = SQLiteAuditStore(tmp_path / "audit.db")
    log = AuditLog(store=store)
    log.record(_record())
    log.clear()
    assert store.count() == 1


# ============================ AuditService ============================
def test_audit_service_records_query_with_all_fields() -> None:
    svc = AuditService(AuditLog())
    record = svc.record_query(
        trace_id="t-1",
        user_id="tech1",
        role="tech_4s",
        ip="10.0.0.1",
        query="q",
        answer="a",
        intent="repair",
        hit_docs=("doc-1",),
        hit_paths=(("n1", "n2"),),
        edge_types=("fact",),
        permission_decisions=("doc:doc-1:allow",),
        redactions=("VIN",),
        danger_hit=True,
        cost_cny=0.02,
    )
    assert record.category == AuditCategory.QUERY
    assert record.permission_decisions == ("doc:doc-1:allow",)
    assert record.redactions == ("VIN",)
    assert record.danger_hit is True
    assert record.cost_cny == 0.02


def test_audit_service_records_alignment() -> None:
    svc = AuditService(AuditLog())
    record = svc.record_alignment(
        trace_id="t-2",
        user_id="kgadmin",
        role="kg_admin",
        ip="10.0.0.2",
        action="dual_confirm",
        alignment_id="align-1",
        mention="高压配电盒",
        target_node_id="p-pdu",
        confidence=0.93,
        status="dual_confirmed",
        high_risk=True,
        candidate_set=("p-pdu", "p-pdu-old"),
        reviewers=("alice", "bob"),
    )
    assert record.category == AuditCategory.ALIGNMENT
    assert record.target == "align-1"
    assert record.details["reviewers"] == ["alice", "bob"]
    assert record.details["high_risk"] is True


def test_audit_service_records_graph_change() -> None:
    svc = AuditService(AuditLog())
    record = svc.record_graph_change(
        trace_id="t-3",
        user_id="kgadmin",
        role="kg_admin",
        ip="10.0.0.2",
        action="ingest",
        doc_id="doc-1",
        version=2,
        node_count=3,
        edge_count=2,
        node_ids=("n1",),
        edge_ids=("e1",),
        invalidated_edge_ids=("e0",),
        anchoring_rate=1.0,
    )
    assert record.category == AuditCategory.GRAPH_CHANGE
    assert record.target == "doc-1"
    assert record.details["node_count"] == 3
    assert record.details["invalidated_edge_ids"] == ["e0"]
    assert record.details["anchoring_rate"] == 1.0


def test_audit_service_records_authority_decision() -> None:
    svc = AuditService(AuditLog())
    record = svc.record_authority(
        trace_id="t-4",
        user_id="kgadmin",
        role="kg_admin",
        ip="10.0.0.2",
        action="resolve",
        authority_family="fam-1",
        rule="A",
        winner="oem",
        overridden=("exp",),
        conflict=False,
        statement="以厂家手册为准",
    )
    assert record.category == AuditCategory.AUTHORITY
    assert record.details["winner"] == "oem"
    assert record.details["rule"] == "A"


def test_audit_service_records_redaction() -> None:
    svc = AuditService(AuditLog())
    record = svc.record_redaction(
        trace_id="t-5",
        user_id="tech1",
        role="tech_4s",
        ip="10.0.0.1",
        field="vin",
        kind="identifier",
        count=2,
    )
    assert record.category == AuditCategory.REDACTION
    assert record.target == "vin"
    assert record.details["count"] == 2


def test_audit_service_persists_to_store(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    svc = AuditService(AuditLog(store=store))
    svc.record_query(
        trace_id="t-1",
        user_id="u1",
        role="r",
        ip="ip",
        query="q",
        answer="a",
    )
    assert svc.count() == 1
    assert svc.persistent is True
    assert len(store.query()) == 1


def test_audit_service_purge_helpers(tmp_path) -> None:
    store = SQLiteAuditStore(tmp_path / "audit.db")
    svc = AuditService(AuditLog(store=store))
    svc.record_query(trace_id="t-1", user_id="u1", role="r", ip="ip", query="q", answer="a")
    svc.record_query(trace_id="t-2", user_id="u2", role="r", ip="ip", query="q", answer="a")
    assert svc.purge_user("u1") == 1
    assert svc.count() == 1
    assert svc.purge_expired() == 0


# ============================ 装配层 ============================
def _config(raw: dict) -> AppConfig:
    return AppConfig(profile=raw.get("profile", "local"), raw=raw)


def test_build_audit_store_sqlite(tmp_path) -> None:
    cfg = _config({"audit": {"provider": "sqlite", "sqlite": {"path": str(tmp_path / "a.db")}}})
    store = build_audit_store(cfg, "sqlite")
    assert isinstance(store, SQLiteAuditStore)


def test_build_audit_store_memory_in_local() -> None:
    cfg = _config({"profile": "local"})
    store = build_audit_store(cfg, "memory")
    assert isinstance(store, InMemoryAuditStore)


def test_build_audit_store_memory_is_rejected_in_prod() -> None:
    """prod 形态禁止内存态 —— SEC-8 要求独立存储。"""
    cfg = _config({"profile": "prod"})
    with pytest.raises(ConfigError, match="SEC-8"):
        build_audit_store(cfg, "memory")


def test_build_audit_store_postgres_requires_dsn() -> None:
    cfg = _config({"profile": "prod"})
    with pytest.raises(ConfigError, match="dsn"):
        build_audit_store(cfg, "postgres")


def test_build_audit_store_rejects_unknown_provider() -> None:
    cfg = _config({"profile": "local"})
    with pytest.raises(ConfigError, match="未知的 audit.provider"):
        build_audit_store(cfg, "mysql")
