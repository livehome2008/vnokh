"""审计存储适配器 —— PostgreSQL（prod 形态，SEC-8）。

对应 NFR-8 双态架构的 **prod** 一侧：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``AuditStore`` | ``SQLiteAuditStore`` | ``PostgresAuditStore`` |

**实现方式**：SQLAlchemy Core（不是 ORM）—— 审计表结构固定、无关联查询需求，
Core 足够且更省开销。SQL 由 SQLAlchemy 编译 + **参数绑定**，绝不拼接
（SEC-6 SQL 五铁律）。

**只读性（prod 侧真正落地）**：审计表建议只授予 ``INSERT`` / ``SELECT`` 权限，
不给 ``UPDATE`` / ``DELETE``：

.. code-block:: sql

    GRANT INSERT, SELECT ON audit_log TO vnokh_audit;
    -- 保留期清理由 DBA 用独立账号执行（避免应用账号有 DELETE 权限）
    GRANT DELETE ON audit_log TO vnokh_audit_retention;

这样即使应用被攻破，攻击者也**改不了已写入的审计记录**。
``purge_user`` / ``purge_expired`` 需要 DELETE 权限 —— 若应用账号没有，
这两个方法会抛异常（这是**预期的 fail-closed**：清理动作必须由特权账号执行）。
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from vnokh.domain.audit import AUDIT_RETENTION_DAYS, AuditRecord

#: 表 DDL（append-only）
_DDL = """
CREATE TABLE IF NOT EXISTS audit_log (
    id                   BIGSERIAL PRIMARY KEY,
    trace_id             TEXT        NOT NULL,
    timestamp            TIMESTAMPTZ NOT NULL,
    user_id              TEXT        NOT NULL,
    role                 TEXT        NOT NULL,
    ip                   TEXT        NOT NULL,
    category             TEXT        NOT NULL,
    action               TEXT        NOT NULL DEFAULT '',
    target               TEXT        NOT NULL DEFAULT '',
    query                TEXT        NOT NULL DEFAULT '',
    answer               TEXT        NOT NULL DEFAULT '',
    intent               TEXT,
    hit_docs             JSONB       NOT NULL DEFAULT '[]'::jsonb,
    hit_paths            JSONB       NOT NULL DEFAULT '[]'::jsonb,
    edge_types           JSONB       NOT NULL DEFAULT '[]'::jsonb,
    permission_decisions JSONB       NOT NULL DEFAULT '[]'::jsonb,
    redactions           JSONB       NOT NULL DEFAULT '[]'::jsonb,
    danger_hit           BOOLEAN     NOT NULL DEFAULT FALSE,
    cost_cny             NUMERIC(12,6) NOT NULL DEFAULT 0,
    degraded             BOOLEAN     NOT NULL DEFAULT FALSE,
    degrade_reason       TEXT,
    details              JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS ix_audit_timestamp ON audit_log (timestamp);
CREATE INDEX IF NOT EXISTS ix_audit_user      ON audit_log (user_id);
CREATE INDEX IF NOT EXISTS ix_audit_category  ON audit_log (category);
CREATE INDEX IF NOT EXISTS ix_audit_trace     ON audit_log (trace_id);
"""


class PostgresAuditStore:
    """PostgreSQL 审计存储（append-only）。

    **延迟导入** ``psycopg``：本地形态无该依赖时不应因 import 失败。
    """

    def __init__(self, dsn: str, *, create_schema: bool = True) -> None:
        self._dsn = dsn
        self._engine = None
        self._create_schema = create_schema

    def _get_engine(self):
        """惰性建引擎（延迟导入 psycopg）。"""
        if self._engine is None:
            from sqlalchemy import create_engine

            self._engine = create_engine(self._dsn, pool_pre_ping=True, future=True)
            if self._create_schema:
                from sqlalchemy import text

                with self._engine.begin() as conn:
                    conn.execute(text(_DDL))
        return self._engine

    # ---------- 写 ----------
    def append(self, record: AuditRecord) -> None:
        """追加一条记录（唯一单条写入口）。"""
        from sqlalchemy import text

        sql = text(
            """
            INSERT INTO audit_log (
                trace_id, timestamp, user_id, role, ip, category, action, target,
                query, answer, intent, hit_docs, hit_paths, edge_types,
                permission_decisions, redactions, danger_hit, cost_cny,
                degraded, degrade_reason, details
            ) VALUES (
                :trace_id, :timestamp, :user_id, :role, :ip, :category, :action, :target,
                :query, :answer, :intent, :hit_docs, :hit_paths, :edge_types,
                :permission_decisions, :redactions, :danger_hit, :cost_cny,
                :degraded, :degrade_reason, :details
            )
            """
        )
        params = {
            "trace_id": record.trace_id,
            "timestamp": record.timestamp,
            "user_id": record.user_id,
            "role": record.role,
            "ip": record.ip,
            "category": record.category,
            "action": record.action,
            "target": record.target,
            "query": record.query,
            "answer": record.answer,
            "intent": record.intent,
            "hit_docs": json.dumps(list(record.hit_docs), ensure_ascii=False),
            "hit_paths": json.dumps([list(p) for p in record.hit_paths], ensure_ascii=False),
            "edge_types": json.dumps(list(record.edge_types), ensure_ascii=False),
            "permission_decisions": json.dumps(
                list(record.permission_decisions), ensure_ascii=False
            ),
            "redactions": json.dumps(list(record.redactions), ensure_ascii=False),
            "danger_hit": record.danger_hit,
            "cost_cny": record.cost_cny,
            "degraded": record.degraded,
            "degrade_reason": record.degrade_reason,
            "details": json.dumps(record.details, ensure_ascii=False),
        }
        with self._get_engine().begin() as conn:
            conn.execute(sql, params)

    # ---------- 读 ----------
    def query(
        self,
        *,
        user_id: str | None = None,
        category: str | None = None,
        trace_id: str | None = None,
        since: dt.datetime | None = None,
        until: dt.datetime | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[AuditRecord]:
        from sqlalchemy import text

        clauses: list[str] = []
        params: dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if user_id is not None:
            clauses.append("user_id = :user_id")
            params["user_id"] = user_id
        if category is not None:
            clauses.append("category = :category")
            params["category"] = category
        if trace_id is not None:
            clauses.append("trace_id = :trace_id")
            params["trace_id"] = trace_id
        if since is not None:
            clauses.append("timestamp >= :since")
            params["since"] = since
        if until is not None:
            clauses.append("timestamp <= :until")
            params["until"] = until

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = text(f"SELECT * FROM audit_log{where} ORDER BY id ASC LIMIT :limit OFFSET :offset")
        with self._get_engine().connect() as conn:
            rows = conn.execute(sql, params).mappings().all()
        return [_row_to_record(r) for r in rows]

    def count(self) -> int:
        from sqlalchemy import text

        with self._get_engine().connect() as conn:
            return int(conn.execute(text("SELECT COUNT(*) FROM audit_log")).scalar_one())

    # ---------- 删（合规 / 保留期） ----------
    def purge_user(self, user_id: str) -> int:
        """个保法可删除：整用户删除。需要 DELETE 权限（由特权账号执行）。"""
        from sqlalchemy import text

        with self._get_engine().begin() as conn:
            result = conn.execute(text("DELETE FROM audit_log WHERE user_id = :u"), {"u": user_id})
            return int(result.rowcount or 0)

    def purge_expired(self, *, retention_days: int = AUDIT_RETENTION_DAYS) -> int:
        """保留期到期清理（SEC-8：180 天）。"""
        if retention_days <= 0:
            return 0
        from sqlalchemy import text

        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=retention_days)
        with self._get_engine().begin() as conn:
            result = conn.execute(
                text("DELETE FROM audit_log WHERE timestamp < :cutoff"), {"cutoff": cutoff}
            )
            return int(result.rowcount or 0)

    # ---------- 运维 ----------
    def health(self) -> bool:
        try:
            from sqlalchemy import text

            with self._get_engine().connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False


def _row_to_record(row: Any) -> AuditRecord:
    """DB 行 → 审计记录（JSONB 可能是 str 或已解析对象）。"""
    def _loads(value: Any, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, str):
            return json.loads(value)
        return value

    raw_ts = row["timestamp"]
    return AuditRecord(
        trace_id=row["trace_id"],
        timestamp=raw_ts if isinstance(raw_ts, dt.datetime) else dt.datetime.fromisoformat(raw_ts),
        user_id=row["user_id"],
        role=row["role"],
        ip=row["ip"],
        query=row["query"],
        answer=row["answer"],
        intent=row["intent"],
        hit_docs=tuple(_loads(row["hit_docs"], [])),
        hit_paths=tuple(tuple(p) for p in _loads(row["hit_paths"], [])),
        edge_types=tuple(_loads(row["edge_types"], [])),
        permission_decisions=tuple(_loads(row["permission_decisions"], [])),
        redactions=tuple(_loads(row["redactions"], [])),
        danger_hit=bool(row["danger_hit"]),
        cost_cny=float(row["cost_cny"] or 0),
        degraded=bool(row["degraded"]),
        degrade_reason=row["degrade_reason"],
        category=row["category"],
        action=row["action"],
        target=row["target"],
        details=dict(_loads(row["details"], {})),
    )


__all__ = ["PostgresAuditStore"]
