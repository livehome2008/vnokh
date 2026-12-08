"""元数据库适配器 —— PostgreSQL（prod 形态，NFR-8 双态架构）。

对应关系：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``MetaStore`` | ``InMemoryMetaStore`` | ``PostgresMetaStore`` |

**为什么用 SQLAlchemy Core 而不是 ORM**：元数据表结构固定、查询维度有限
（按 doc_id / version / status 取），没有关联导航需求。Core 足够且更省开销。
所有 SQL 由 SQLAlchemy 编译 + **参数绑定**生成，**绝不拼接字符串**（SEC-6）。

**与审计库的隔离**：元数据可写可改（文档有版本演进），审计库 append-only。
两者分库分 schema 时互不影响 —— 审计的"不可篡改"不能被元数据表的写权限稀释。
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable
from typing import Any

from vnokh.domain.models import Chunk, Document

#: 文档表 DDL
_DOC_DDL = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id            TEXT        NOT NULL,
    version           INTEGER     NOT NULL,
    title             TEXT        NOT NULL,
    doc_type          TEXT        NOT NULL,
    status            TEXT        NOT NULL,
    authority_rank    TEXT        NOT NULL,
    authority_family  TEXT,
    sec_level         TEXT        NOT NULL,
    allowed_roles     JSONB       NOT NULL DEFAULT '[]'::jsonb,
    allowed_users     JSONB       NOT NULL DEFAULT '[]'::jsonb,
    supplier_org      TEXT,
    brands            JSONB       NOT NULL DEFAULT '[]'::jsonb,
    models            JSONB       NOT NULL DEFAULT '[]'::jsonb,
    model_years       JSONB       NOT NULL DEFAULT '[]'::jsonb,
    variants          JSONB       NOT NULL DEFAULT '[]'::jsonb,
    powertrains       JSONB       NOT NULL DEFAULT '[]'::jsonb,
    markets           JSONB       NOT NULL DEFAULT '[]'::jsonb,
    vin_range         JSONB,
    batch_from        DATE,
    batch_to          DATE,
    parse_confidence  DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    reprint_rights    TEXT,
    created_at        TIMESTAMPTZ,
    PRIMARY KEY (doc_id, version)
);

CREATE INDEX IF NOT EXISTS ix_documents_status  ON documents (status);
CREATE INDEX IF NOT EXISTS ix_documents_doc_id  ON documents (doc_id);
"""

#: 分片表 DDL
_CHUNK_DDL = """
CREATE TABLE IF NOT EXISTS chunks (
    chunk_uid        TEXT        PRIMARY KEY,
    doc_id           TEXT        NOT NULL,
    version          INTEGER     NOT NULL,
    strategy         TEXT        NOT NULL,
    text             TEXT        NOT NULL DEFAULT '',
    ordinal          INTEGER     NOT NULL DEFAULT 0,
    step_seq         INTEGER,
    parse_confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    batch_from       DATE,
    batch_to         DATE,
    metadata         JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS ix_chunks_doc     ON chunks (doc_id, version, ordinal);
"""


def _jsonb(value: Any) -> str:
    """序列化为 JSON 文本（由 SQLAlchemy 绑定为 JSONB 参数，非字符串拼接）。"""
    return json.dumps(value, ensure_ascii=False, default=str)


class PostgresMetaStore:
    """PostgreSQL 元数据库（文档 + 分片 + 版本）。

    **延迟导入 psycopg**：local 形态无该依赖时不应因 import 失败。
    """

    def __init__(self, dsn: str, *, create_schema: bool = True) -> None:
        self._dsn = dsn
        self._engine = None
        self._create_schema = create_schema

    # ---------- 引擎 ----------
    def _get_engine(self):
        if self._engine is None:
            from sqlalchemy import create_engine

            self._engine = create_engine(self._dsn, pool_pre_ping=True, future=True)
            if self._create_schema:
                from sqlalchemy import text

                with self._engine.begin() as conn:
                    conn.execute(text(_DOC_DDL))
                    conn.execute(text(_CHUNK_DDL))
        return self._engine

    # ---------- 文档 ----------
    def put_document(self, doc: Document) -> None:
        """写入文档（按 (doc_id, version) 幂等覆盖）。"""
        from sqlalchemy import text

        sql = text(
            """
            INSERT INTO documents (
                doc_id, version, title, doc_type, status, authority_rank,
                authority_family, sec_level, allowed_roles, allowed_users,
                supplier_org, brands, models, model_years, variants, powertrains,
                markets, vin_range, batch_from, batch_to, parse_confidence,
                reprint_rights, created_at
            ) VALUES (
                :doc_id, :version, :title, :doc_type, :status, :authority_rank,
                :authority_family, :sec_level, :allowed_roles, :allowed_users,
                :supplier_org, :brands, :models, :model_years, :variants, :powertrains,
                :markets, :vin_range, :batch_from, :batch_to, :parse_confidence,
                :reprint_rights, :created_at
            )
            ON CONFLICT (doc_id, version) DO UPDATE SET
                title            = EXCLUDED.title,
                doc_type         = EXCLUDED.doc_type,
                status           = EXCLUDED.status,
                authority_rank   = EXCLUDED.authority_rank,
                authority_family = EXCLUDED.authority_family,
                sec_level        = EXCLUDED.sec_level,
                allowed_roles    = EXCLUDED.allowed_roles,
                allowed_users    = EXCLUDED.allowed_users,
                supplier_org     = EXCLUDED.supplier_org,
                brands           = EXCLUDED.brands,
                models           = EXCLUDED.models,
                model_years      = EXCLUDED.model_years,
                variants         = EXCLUDED.variants,
                powertrains      = EXCLUDED.powertrains,
                markets          = EXCLUDED.markets,
                vin_range        = EXCLUDED.vin_range,
                batch_from       = EXCLUDED.batch_from,
                batch_to         = EXCLUDED.batch_to,
                parse_confidence = EXCLUDED.parse_confidence,
                reprint_rights   = EXCLUDED.reprint_rights,
                created_at       = EXCLUDED.created_at
            """
        )
        vin_range = doc.vin_range
        params = {
            "doc_id": doc.doc_id,
            "version": doc.version,
            "title": doc.title,
            "doc_type": doc.doc_type.value,
            "status": doc.status.value,
            "authority_rank": doc.authority_rank.value,
            "authority_family": doc.authority_family,
            "sec_level": doc.sec_level.value,
            "allowed_roles": _jsonb(doc.allowed_roles),
            "allowed_users": _jsonb(doc.allowed_users),
            "supplier_org": doc.supplier_org,
            "brands": _jsonb(doc.brands),
            "models": _jsonb(doc.models),
            "model_years": _jsonb(doc.model_years),
            "variants": _jsonb(doc.variants),
            "powertrains": _jsonb(doc.powertrains),
            "markets": _jsonb(doc.markets),
            "vin_range": _jsonb(vin_range.model_dump(mode="json")) if vin_range else None,
            "batch_from": doc.batch_from,
            "batch_to": doc.batch_to,
            "parse_confidence": doc.parse_confidence,
            "reprint_rights": doc.reprint_rights,
            "created_at": doc.created_at,
        }
        with self._get_engine().begin() as conn:
            conn.execute(sql, params)

    def get_document(self, doc_id: str, version: int | None = None) -> Document | None:
        """取文档；``version=None`` 取最新版本（与 InMemory 语义一致）。"""
        from sqlalchemy import text

        if version is None:
            sql = text(
                "SELECT * FROM documents WHERE doc_id = :doc_id "
                "ORDER BY version DESC LIMIT 1"
            )
            params: dict[str, Any] = {"doc_id": doc_id}
        else:
            sql = text("SELECT * FROM documents WHERE doc_id = :doc_id AND version = :version")
            params = {"doc_id": doc_id, "version": version}
        with self._get_engine().connect() as conn:
            row = conn.execute(sql, params).mappings().first()
        return _row_to_document(row) if row else None

    def list_documents(self, status: str | None = None) -> list[Document]:
        """列文档（默认只列每个 doc_id 的**最新版本**）。"""
        from sqlalchemy import text

        if status is None:
            sql = text(
                """
                SELECT DISTINCT ON (doc_id) * FROM documents
                ORDER BY doc_id, version DESC
                """
            )
            params: dict[str, Any] = {}
        else:
            sql = text(
                """
                SELECT DISTINCT ON (doc_id) * FROM documents
                WHERE status = :status
                ORDER BY doc_id, version DESC
                """
            )
            params = {"status": status}
        with self._get_engine().connect() as conn:
            rows = conn.execute(sql, params).mappings().all()
        return [_row_to_document(r) for r in rows]

    # ---------- 分片 ----------
    def put_chunk(self, chunk: Chunk) -> None:
        from sqlalchemy import text

        sql = text(
            """
            INSERT INTO chunks (
                chunk_uid, doc_id, version, strategy, text, ordinal,
                step_seq, parse_confidence, batch_from, batch_to, metadata
            ) VALUES (
                :chunk_uid, :doc_id, :version, :strategy, :text, :ordinal,
                :step_seq, :parse_confidence, :batch_from, :batch_to, :metadata
            )
            ON CONFLICT (chunk_uid) DO UPDATE SET
                doc_id           = EXCLUDED.doc_id,
                version          = EXCLUDED.version,
                strategy         = EXCLUDED.strategy,
                text             = EXCLUDED.text,
                ordinal          = EXCLUDED.ordinal,
                step_seq         = EXCLUDED.step_seq,
                parse_confidence = EXCLUDED.parse_confidence,
                batch_from       = EXCLUDED.batch_from,
                batch_to         = EXCLUDED.batch_to,
                metadata         = EXCLUDED.metadata
            """
        )
        params = {
            "chunk_uid": chunk.chunk_uid,
            "doc_id": chunk.doc_id,
            "version": chunk.version,
            "strategy": chunk.strategy,
            "text": chunk.text,
            "ordinal": chunk.ordinal,
            "step_seq": chunk.step_seq,
            "parse_confidence": chunk.parse_confidence,
            "batch_from": chunk.batch_from,
            "batch_to": chunk.batch_to,
            "metadata": _jsonb(chunk.metadata),
        }
        with self._get_engine().begin() as conn:
            conn.execute(sql, params)

    def get_chunk(self, chunk_uid: str) -> Chunk | None:
        from sqlalchemy import text

        sql = text("SELECT * FROM chunks WHERE chunk_uid = :chunk_uid")
        with self._get_engine().connect() as conn:
            row = conn.execute(sql, {"chunk_uid": chunk_uid}).mappings().first()
        return _row_to_chunk(row) if row else None

    def list_chunks(self, doc_id: str | None = None, version: int | None = None) -> list[Chunk]:
        """列出分片。``doc_id=None`` 表示全库扫描（FR-6 SQL 精确路）。"""
        from sqlalchemy import text

        if doc_id is None and version is None:
            sql = text("SELECT * FROM chunks ORDER BY ordinal, chunk_uid")
            params: dict[str, Any] = {}
        elif version is None:
            sql = text(
                "SELECT * FROM chunks WHERE doc_id = :doc_id ORDER BY ordinal, chunk_uid"
            )
            params = {"doc_id": doc_id}
        else:
            sql = text(
                "SELECT * FROM chunks WHERE doc_id = :doc_id AND version = :version "
                "ORDER BY ordinal, chunk_uid"
            )
            params = {"doc_id": doc_id, "version": version}
        with self._get_engine().connect() as conn:
            rows = conn.execute(sql, params).mappings().all()
        return [_row_to_chunk(r) for r in rows]

    # ---------- 运维 ----------
    def health(self) -> bool:
        """连通性探测；异常一律吞掉返回 False（健康检查不应把请求打挂）。"""
        try:
            from sqlalchemy import text

            with self._get_engine().connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    def bulk_put_chunks(self, chunks: Iterable[Chunk]) -> int:
        """批量写分片（单事务 —— 逐条写会让大批量入库慢一个数量级）。"""
        from sqlalchemy import text

        rows = [
            {
                "chunk_uid": c.chunk_uid,
                "doc_id": c.doc_id,
                "version": c.version,
                "strategy": c.strategy,
                "text": c.text,
                "ordinal": c.ordinal,
                "step_seq": c.step_seq,
                "parse_confidence": c.parse_confidence,
                "batch_from": c.batch_from,
                "batch_to": c.batch_to,
                "metadata": _jsonb(c.metadata),
            }
            for c in chunks
        ]
        if not rows:
            return 0
        sql = text(
            """
            INSERT INTO chunks (
                chunk_uid, doc_id, version, strategy, text, ordinal,
                step_seq, parse_confidence, batch_from, batch_to, metadata
            ) VALUES (
                :chunk_uid, :doc_id, :version, :strategy, :text, :ordinal,
                :step_seq, :parse_confidence, :batch_from, :batch_to, :metadata
            )
            ON CONFLICT (chunk_uid) DO UPDATE SET
                doc_id           = EXCLUDED.doc_id,
                version          = EXCLUDED.version,
                strategy         = EXCLUDED.strategy,
                text             = EXCLUDED.text,
                ordinal          = EXCLUDED.ordinal,
                step_seq         = EXCLUDED.step_seq,
                parse_confidence = EXCLUDED.parse_confidence,
                batch_from       = EXCLUDED.batch_from,
                batch_to         = EXCLUDED.batch_to,
                metadata         = EXCLUDED.metadata
            """
        )
        with self._get_engine().begin() as conn:
            conn.execute(sql, rows)
        return len(rows)


# ---------- 行 → 模型 ----------
def _row_to_document(row: Any) -> Document:
    """DB 行 → :class:`Document`。

    枚举字段按值还原；JSONB 列按 JSON 解析。**枚举值非法时抛错**而不是
    静默降级 —— 库里出现未知枚举说明写入侧有 bug，静默吞掉会让下游
    权限判定基于错误的密级/角色做决策。
    """
    from vnokh.domain.enums import AuthorityRank, DocType, DocumentStatus, SecLevel
    from vnokh.domain.models import VinRange

    vin_range = None
    raw_vin = row["vin_range"]
    if raw_vin:
        vin_range = VinRange.model_validate(
            raw_vin if isinstance(raw_vin, dict) else json.loads(raw_vin)
        )
    return Document(
        doc_id=row["doc_id"],
        version=row["version"],
        title=row["title"],
        doc_type=DocType(row["doc_type"]),
        status=DocumentStatus(row["status"]),
        authority_rank=AuthorityRank(row["authority_rank"]),
        authority_family=row["authority_family"],
        sec_level=SecLevel(row["sec_level"]),
        allowed_roles=list(_load_json(row["allowed_roles"])),
        allowed_users=list(_load_json(row["allowed_users"])),
        supplier_org=row["supplier_org"],
        brands=list(_load_json(row["brands"])),
        models=list(_load_json(row["models"])),
        model_years=[int(y) for y in _load_json(row["model_years"])],
        variants=list(_load_json(row["variants"])),
        powertrains=list(_load_json(row["powertrains"])),
        markets=list(_load_json(row["markets"])),
        vin_range=vin_range,
        batch_from=row["batch_from"],
        batch_to=row["batch_to"],
        parse_confidence=row["parse_confidence"],
        reprint_rights=row["reprint_rights"],
        created_at=row["created_at"],
    )


def _row_to_chunk(row: Any) -> Chunk:
    return Chunk(
        chunk_uid=row["chunk_uid"],
        doc_id=row["doc_id"],
        version=row["version"],
        strategy=row["strategy"],
        text=row["text"] or "",
        ordinal=row["ordinal"],
        step_seq=row["step_seq"],
        parse_confidence=row["parse_confidence"],
        batch_from=row["batch_from"],
        batch_to=row["batch_to"],
        metadata=dict(_load_json(row["metadata"])),
    )


def _load_json(value: Any) -> Any:
    """JSONB 列可能是 dict（psycopg 已解析）或 str（SQLite 风格）。"""
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value


__all__ = ["PostgresMetaStore"]
