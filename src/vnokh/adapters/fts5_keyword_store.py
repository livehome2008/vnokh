"""关键词库适配器 —— SQLite FTS5（prod 单机形态，TA-6）。

对应关系：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``KeywordStore`` | ``InMemoryKeywordStore`` | ``FTS5KeywordStore`` |

**为什么选 FTS5 而不是 Tantivy**：FTS5 是 SQLite 自带的（**零新增依赖**，
Python 标准库直接可用），且自带 BM25 排序（``bm25()`` 函数）。
Tantivy 的收益是吞吐与分词器的丰富度，但要多一个进程与一份运维负担；
在 FTS5 能满足规模之前，引入它是净负收益。

**分词**：中文没有空格分词。SQLite 的默认 ``unicode61`` 分词器会把
连续汉字当成**一个词**，导致 "制动系统异响" 整段无法被 "制动" 命中。
本实现按 **CJK 单字 + 拉丁词** 切分（与 :func:`vnokh.adapters.memory_stores.tokenize`
同一口径），保证 local 与 prod 的检索行为一致 ——
**两个 profile 的检索结果不该因为分词器不同而分叉**。

**SQL 注入防护（SEC-6）**：所有查询用**参数绑定**，不拼接字符串；
表名/列名是代码里的常量，不来自用户输入。
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path

from vnokh.domain.models import Chunk

#: FTS5 虚拟表 DDL（外部内容表 —— 内容存在普通表，FTS 表只存倒排）
_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    chunk_uid TEXT PRIMARY KEY,
    doc_id    TEXT NOT NULL,
    version   INTEGER NOT NULL,
    text      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_chunks_doc ON chunks (doc_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_uid UNINDEXED,
    text,
    tokenize = 'unicode61'
);
"""


def _fts_tokens(text: str) -> str:
    """切分成 FTS5 可索引的 token 串（空格分隔）。

    与内存实现的 ``tokenize`` 同口径：CJK 单字 + 拉丁词。
    """
    out: list[str] = []
    buf: list[str] = []
    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch in "_-"):
            buf.append(ch.lower())
        else:
            if buf:
                out.append("".join(buf))
                buf = []
            if "一" <= ch <= "鿿":
                out.append(ch)
    if buf:
        out.append("".join(buf))
    return " ".join(out)


class FTS5KeywordStore:
    """SQLite FTS5 关键词库（BM25 排序）。

    **连接策略**：``check_same_thread=False`` + 每次操作独立连接
    （SQLite 的连接不能跨线程共享，而 FastAPI 的 worker 池是多线程的）。
    写入走 WAL 模式以允许"读并发 + 单写"。
    """

    def __init__(self, path: str = ":memory:") -> None:
        self._path = path
        self._lock = threading.Lock()
        if self._path != ":memory:":
            # 目录可能不存在（首次启动）—— 不建目录会得到
            # "unable to open database file"，报错信息完全看不出是缺目录。
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # ---------- 连接 ----------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)

    # ---------- 写 ----------
    def upsert(self, chunk: Chunk, tokens: Sequence[str] | None = None) -> None:
        """写入/覆盖一个分片。

        ``tokens`` 被忽略 —— FTS5 用自己的分词器，这里只落**已切分**的文本，
        保证索引内容与检索查询的分词口径一致。
        """
        del tokens
        indexed = _fts_tokens(chunk.text)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO chunks (chunk_uid, doc_id, version, text) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(chunk_uid) DO UPDATE SET "
                "doc_id = excluded.doc_id, version = excluded.version, text = excluded.text",
                (chunk.chunk_uid, chunk.doc_id, chunk.version, chunk.text),
            )
            conn.execute("DELETE FROM chunks_fts WHERE chunk_uid = ?", (chunk.chunk_uid,))
            conn.execute(
                "INSERT INTO chunks_fts (chunk_uid, text) VALUES (?, ?)",
                (chunk.chunk_uid, indexed),
            )

    def delete_by_doc(self, doc_id: str) -> int:
        """按文档删除（重跑构建时用）。"""
        with self._lock, self._connect() as conn:
            uids = [
                r["chunk_uid"]
                for r in conn.execute("SELECT chunk_uid FROM chunks WHERE doc_id = ?", (doc_id,))
            ]
            if not uids:
                return 0
            conn.executemany("DELETE FROM chunks_fts WHERE chunk_uid = ?", [(u,) for u in uids])
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
            return len(uids)

    # ---------- 读 ----------
    def search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        """BM25 检索。

        FTS5 的查询语法（``AND`` / ``*`` / ``"..."``）会被用户查询里的
        裸词打断，直接把原始查询丢进 ``MATCH`` 会因语法错误抛异常。
        这里把查询切成 token 后用 ``AND`` 连接，并**全部加引号转义**，
        既避免语法注入，也避免 FTS5 把用户输入当操作符。
        """
        terms = [t for t in _fts_tokens(query).split() if t]
        if not terms:
            return []
        match_expr = " AND ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in terms)
        sql = (
            "SELECT f.chunk_uid AS uid, bm25(chunks_fts) AS score "
            "FROM chunks_fts f WHERE chunks_fts MATCH ? "
            "ORDER BY score LIMIT ?"
        )
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, (match_expr, int(top_k))).fetchall()
        # bm25() 越小越相关 —— 取负号转成"越大越好"，与内存实现口径一致
        return [(r["uid"], -float(r["score"])) for r in rows]

    def count(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()
        return int(row["n"]) if row else 0

    def get_chunk(self, chunk_uid: str) -> Chunk | None:
        """取分片（供向量召回补齐文本用）。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT chunk_uid, doc_id, version, text FROM chunks WHERE chunk_uid = ?",
                (chunk_uid,),
            ).fetchone()
        if row is None:
            return None
        return Chunk(
            chunk_uid=row["chunk_uid"],
            doc_id=row["doc_id"],
            version=row["version"],
            strategy="fts5",
            text=row["text"] or "",
        )

    def health(self) -> bool:
        try:
            with self._lock, self._connect() as conn:
                conn.execute("SELECT 1")
            return True
        except Exception:
            return False


__all__ = ["FTS5KeywordStore"]
