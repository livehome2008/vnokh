"""审计存储适配器 —— SQLite（local 形态，SEC-8）。

对应 NFR-8 双态架构的 **local** 一侧：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``AuditStore`` | ``SQLiteAuditStore`` | ``PostgresAuditStore`` |

**为什么用 SQLite 而不是 JSONL 文件**：SEC-8 要求"独立存储只读保留 180 天"。
JSONL 文件无法高效地做**保留期清理**与**按用户删除**（个保法可删除）——
每次清理都要全量扫描 + 重写整个文件。SQLite 给了这两件事 O(1) 索引支撑，
且是 Python 标准库自带，**不引入任何新依赖**。

**只读性**：表上不提供 UPDATE 路径 —— append-only 由端口协议（无 update 方法）
与本实现（只 INSERT / DELETE）双重保证。SQLite 文件本身仍可被 DBA 修改，
这是本地形态的固有局限；prod 形态用数据库权限（GRANT INSERT/SELECT only）补齐。

**保留期**：`purge_expired()` 按 ``retention_days``（默认 180）删除过期记录。
到期不清理 = 无限期保留个人数据，违反个保法"最小化 + 期限"原则。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from vnokh.domain.audit import AUDIT_RETENTION_DAYS, AuditRecord

#: 表结构（append-only）
_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id            TEXT    NOT NULL,
    timestamp           TEXT    NOT NULL,
    user_id             TEXT    NOT NULL,
    role                TEXT    NOT NULL,
    ip                  TEXT    NOT NULL,
    category            TEXT    NOT NULL,
    action              TEXT    NOT NULL DEFAULT '',
    target              TEXT    NOT NULL DEFAULT '',
    query               TEXT    NOT NULL DEFAULT '',
    answer              TEXT    NOT NULL DEFAULT '',
    intent              TEXT,
    hit_docs            TEXT    NOT NULL DEFAULT '[]',
    hit_paths           TEXT    NOT NULL DEFAULT '[]',
    edge_types          TEXT    NOT NULL DEFAULT '[]',
    permission_decisions TEXT   NOT NULL DEFAULT '[]',
    redactions          TEXT    NOT NULL DEFAULT '[]',
    danger_hit          INTEGER NOT NULL DEFAULT 0,
    cost_cny            REAL    NOT NULL DEFAULT 0,
    degraded            INTEGER NOT NULL DEFAULT 0,
    degrade_reason      TEXT,
    details             TEXT    NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS ix_audit_timestamp ON audit_log(timestamp);
CREATE INDEX IF NOT EXISTS ix_audit_user      ON audit_log(user_id);
CREATE INDEX IF NOT EXISTS ix_audit_category  ON audit_log(category);
CREATE INDEX IF NOT EXISTS ix_audit_trace     ON audit_log(trace_id);
"""


class SQLiteAuditStore:
    """SQLite 审计存储（append-only）。

    **线程安全**：SQLite 连接默认不可跨线程共享。这里用
    ``check_same_thread=False`` + 进程内锁串行化写入（审计写入是低频操作，
    串行化不影响吞吐）。
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._path = str(path)
        self._lock = threading.RLock()
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ---------- 写 ----------
    def append(self, record: AuditRecord) -> None:
        """追加一条记录（唯一单条写入口）。"""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_log (
                    trace_id, timestamp, user_id, role, ip, category, action, target,
                    query, answer, intent, hit_docs, hit_paths, edge_types,
                    permission_decisions, redactions, danger_hit, cost_cny,
                    degraded, degrade_reason, details
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    record.trace_id,
                    record.timestamp.isoformat(),
                    record.user_id,
                    record.role,
                    record.ip,
                    record.category,
                    record.action,
                    record.target,
                    record.query,
                    record.answer,
                    record.intent,
                    json.dumps(list(record.hit_docs), ensure_ascii=False),
                    json.dumps([list(p) for p in record.hit_paths], ensure_ascii=False),
                    json.dumps(list(record.edge_types), ensure_ascii=False),
                    json.dumps(list(record.permission_decisions), ensure_ascii=False),
                    json.dumps(list(record.redactions), ensure_ascii=False),
                    1 if record.danger_hit else 0,
                    record.cost_cny,
                    1 if record.degraded else 0,
                    record.degrade_reason,
                    json.dumps(record.details, ensure_ascii=False),
                ),
            )
            self._conn.commit()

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
        """按条件读回（**顺序 = 时间升序**，与内存态一致）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if trace_id is not None:
            clauses.append("trace_id = ?")
            params.append(trace_id)
        if since is not None:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())
        if until is not None:
            clauses.append("timestamp <= ?")
            params.append(until.isoformat())

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM audit_log{where} ORDER BY id ASC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_record(r) for r in rows]

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()
        return int(row["n"]) if row else 0

    # ---------- 删（合规 / 保留期） ----------
    def purge_user(self, user_id: str) -> int:
        """个保法可删除：整用户删除。返回删除条数。"""
        with self._lock:
            cur = self._conn.execute("DELETE FROM audit_log WHERE user_id = ?", (user_id,))
            self._conn.commit()
            return cur.rowcount

    def purge_expired(self, *, retention_days: int = AUDIT_RETENTION_DAYS) -> int:
        """保留期到期清理（SEC-8：180 天）。返回删除条数。

        基准取**写入时间**的截止点；``retention_days <= 0`` 视为不清理
        （不静默删光数据 —— 那是配置错误，不是清理策略）。
        """
        if retention_days <= 0:
            return 0
        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=retention_days)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM audit_log WHERE timestamp < ?", (cutoff.isoformat(),)
            )
            self._conn.commit()
            return cur.rowcount

    # ---------- 运维 ----------
    def health(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _row_to_record(row: sqlite3.Row) -> AuditRecord:
    """DB 行 → 审计记录。"""
    return AuditRecord(
        trace_id=row["trace_id"],
        timestamp=dt.datetime.fromisoformat(row["timestamp"]),
        user_id=row["user_id"],
        role=row["role"],
        ip=row["ip"],
        query=row["query"],
        answer=row["answer"],
        intent=row["intent"],
        hit_docs=tuple(json.loads(row["hit_docs"])),
        hit_paths=tuple(tuple(p) for p in json.loads(row["hit_paths"])),
        edge_types=tuple(json.loads(row["edge_types"])),
        permission_decisions=tuple(json.loads(row["permission_decisions"])),
        redactions=tuple(json.loads(row["redactions"])),
        danger_hit=bool(row["danger_hit"]),
        cost_cny=float(row["cost_cny"]),
        degraded=bool(row["degraded"]),
        degrade_reason=row["degrade_reason"],
        category=row["category"],
        action=row["action"],
        target=row["target"],
        details=json.loads(row["details"]),
    )


class InMemoryAuditStore:
    """进程内审计存储（append-only，**不持久化**）。

    与 ``SQLiteAuditStore`` 同端口，但进程重启即丢失。

    **用途**：
    - 单元测试（不碰文件系统）；
    - ``audit.provider: memory`` 的显式配置（演示态）；
    - 持久化后端不可用时的**显式降级** —— 必须显式配置，不静默降级
      （见 ``services/assembly.py`` 的 fail-fast 规则）。

    仍然遵守 append-only：无 update 方法，只有 ``purge_user`` / ``purge_expired``。
    """

    def __init__(self) -> None:
        self._records: list[AuditRecord] = []
        self._lock = threading.RLock()

    def append(self, record: AuditRecord) -> None:
        with self._lock:
            self._records.append(record)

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
        with self._lock:
            records = list(self._records)
        if user_id is not None:
            records = [r for r in records if r.user_id == user_id]
        if category is not None:
            records = [r for r in records if r.category == category]
        if trace_id is not None:
            records = [r for r in records if r.trace_id == trace_id]
        if since is not None:
            records = [r for r in records if r.timestamp >= since]
        if until is not None:
            records = [r for r in records if r.timestamp <= until]
        return records[offset : offset + limit]

    def purge_user(self, user_id: str) -> int:
        with self._lock:
            before = len(self._records)
            self._records = [r for r in self._records if r.user_id != user_id]
            return before - len(self._records)

    def purge_expired(self, *, retention_days: int = AUDIT_RETENTION_DAYS) -> int:
        if retention_days <= 0:
            return 0
        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=retention_days)
        with self._lock:
            before = len(self._records)
            self._records = [r for r in self._records if r.timestamp >= cutoff]
            return before - len(self._records)

    def count(self) -> int:
        with self._lock:
            return len(self._records)

    def health(self) -> bool:
        return True


__all__ = ["InMemoryAuditStore", "SQLiteAuditStore"]
