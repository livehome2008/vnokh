"""进程内向量库 / 关键词库 / 元数据库适配器（本地单机形态）。

对应 NFR-8 双态架构的 **local** 一侧：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``VectorStore`` | ``InMemoryVectorStore``（numpy 余弦） | ``MilvusVectorStore`` |
| ``KeywordStore`` | ``InMemoryKeywordStore``（BM25） | ``FTS5KeywordStore`` |
| ``MetaStore`` | ``InMemoryMetaStore`` | ``PostgresMetaStore`` |

三者都是纯 Python 实现，**无外部依赖**，保证 M0 本地形态 `docker compose up`
之外也能跑通全链路。prod 侧的适配器已于 2026-12-07 全部落地
（见 ``adapters/milvus_vector_store.py`` / ``fts5_keyword_store.py`` /
``postgres_meta_store.py``）。
"""

from __future__ import annotations

import datetime as dt
import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence

from vnokh.domain.models import Chunk, Document

# ============================ 分词 ============================
_CJK_RE = re.compile(r"[一-龥]")
_WORD_RE = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    """中英混合分词（与 FakeEmbedder 一致）：英文按词，中文按字 + 二元组。

    BM25 与向量共用同一套分词，保证两路的召回语义可对齐。
    """
    lowered = text.lower()
    tokens = _WORD_RE.findall(lowered)
    cjk = _CJK_RE.findall(lowered)
    tokens.extend(cjk)
    tokens.extend(a + b for a, b in zip(cjk, cjk[1:], strict=False))
    return tokens


# ============================ 向量库 ============================
class InMemoryVectorStore:
    """进程内向量库（numpy 余弦相似度）。

    规模上限约 10 万分片（内存换速度），M0/M1 单品牌试点足够。
    """

    def __init__(self, *, dim: int = 1024) -> None:
        self._dim = dim
        self._vectors: dict[str, list[float]] = {}
        self._chunks: dict[str, Chunk] = {}

    def upsert(self, chunk: Chunk, vector: list[float]) -> None:
        self._vectors[chunk.chunk_uid] = list(vector)
        self._chunks[chunk.chunk_uid] = chunk

    def search(self, vector: list[float], top_k: int = 10) -> list[tuple[str, float]]:
        if not self._vectors:
            return []
        query_norm = _norm(vector)
        if query_norm == 0:
            return []
        scored: list[tuple[str, float]] = []
        for uid, vec in self._vectors.items():
            sim = _dot(vec, vector) / (_norm(vec) * query_norm)
            scored.append((uid, sim))
        scored.sort(key=lambda x: -x[1])
        return scored[:top_k]

    def delete_by_doc(self, doc_id: str) -> int:
        victims = [uid for uid, c in self._chunks.items() if c.doc_id == doc_id]
        for uid in victims:
            self._vectors.pop(uid, None)
            self._chunks.pop(uid, None)
        return len(victims)

    def count(self) -> int:
        return len(self._vectors)

    def get_chunk(self, chunk_uid: str) -> Chunk | None:
        return self._chunks.get(chunk_uid)

    def health(self) -> bool:
        return True


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


def _norm(a: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in a))


# ============================ 关键词库（BM25） ============================
class InMemoryKeywordStore:
    """进程内 BM25 关键词库。

    BM25 参数：``k1=1.5`` / ``b=0.75``（标准取值）。
    码值与件号走**精确子串**加权（PRD FR-6 的"码值/件号精确路"），
    避免纯 BM25 把件号切碎。
    """

    K1 = 1.5
    B = 0.75

    def __init__(self) -> None:
        #: 倒排索引：token → {chunk_uid: 词频}
        self._postings: dict[str, dict[str, int]] = defaultdict(dict)
        #: 每个分片的文档长度（token 总数）
        self._doc_len: dict[str, int] = {}
        #: 每个分片的 token 集合（用于重写时清理倒排）
        self._doc_terms: dict[str, set[str]] = {}
        self._chunks: dict[str, Chunk] = {}
        self._avg_len: float = 0.0

    def upsert(self, chunk: Chunk, tokens: Sequence[str]) -> None:
        # 同 chunk_uid 重写时先清掉旧倒排，避免 term 频次叠加
        self._remove_from_index(chunk.chunk_uid)
        counts = Counter(tokens)
        for token, tf in counts.items():
            self._postings[token][chunk.chunk_uid] = tf
        self._doc_terms[chunk.chunk_uid] = set(counts)
        self._doc_len[chunk.chunk_uid] = sum(counts.values())
        self._chunks[chunk.chunk_uid] = chunk
        self._recompute_avg()

    def _remove_from_index(self, chunk_uid: str) -> None:
        for token in self._doc_terms.pop(chunk_uid, set()):
            postings = self._postings.get(token)
            if postings is None:
                continue
            postings.pop(chunk_uid, None)
            if not postings:
                del self._postings[token]
        self._doc_len.pop(chunk_uid, None)

    def search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        if not self._postings:
            return []
        q_tokens = tokenize(query)
        if not q_tokens:
            return []
        n_docs = len(self._doc_len)
        avg_len = self._avg_len or 1.0
        scores: dict[str, float] = defaultdict(float)

        for token in q_tokens:
            postings = self._postings.get(token)
            if not postings:
                continue
            df = len(postings)
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            for uid, tf in postings.items():
                dl = self._doc_len.get(uid, 1)
                denom = tf + self.K1 * (1 - self.B + self.B * dl / avg_len)
                scores[uid] += idf * (tf * (self.K1 + 1)) / denom

        # 码值/件号精确路：查询中出现件号或 DTC 码时，精确命中额外加权
        for token in _exact_tokens(query):
            for uid in self._postings.get(token.lower(), {}):
                scores[uid] += 2.0

        ranked = sorted(scores.items(), key=lambda x: -x[1])
        return ranked[:top_k]

    def delete_by_doc(self, doc_id: str) -> int:
        victims = [uid for uid, c in self._chunks.items() if c.doc_id == doc_id]
        for uid in victims:
            self._remove_from_index(uid)
            self._chunks.pop(uid, None)
        self._recompute_avg()
        return len(victims)

    def count(self) -> int:
        """已索引的分片数（不是词条数）。"""
        return len(self._doc_len)

    def get_chunk(self, chunk_uid: str) -> Chunk | None:
        return self._chunks.get(chunk_uid)

    def health(self) -> bool:
        return True

    def _recompute_avg(self) -> None:
        if not self._doc_len:
            self._avg_len = 0.0
            return
        self._avg_len = sum(self._doc_len.values()) / len(self._doc_len)


def _exact_tokens(text: str) -> list[str]:
    """抽取精确码值/件号 token（件号、DTC 码）。"""
    tokens: list[str] = []
    tokens.extend(re.findall(r"\b[A-Z]{1,4}[-/]?\d{3,8}(?:[-/][A-Z0-9]{1,6})?\b", text.upper()))
    tokens.extend(re.findall(r"\b[A-Z][0-9A-Z]{2,4}\b", text.upper()))
    return tokens


# ============================ 元数据库 ============================
class InMemoryMetaStore:
    """进程内元数据库（文档 + 分片 + 版本）。"""

    def __init__(self) -> None:
        self._docs: dict[tuple[str, int], Document] = {}
        self._latest: dict[str, int] = {}
        self._chunks: dict[str, Chunk] = {}

    # ---------- 文档 ----------
    def put_document(self, doc: Document) -> None:
        self._docs[(doc.doc_id, doc.version)] = doc
        current = self._latest.get(doc.doc_id, 0)
        if doc.version >= current:
            self._latest[doc.doc_id] = doc.version

    def get_document(self, doc_id: str, version: int | None = None) -> Document | None:
        if version is not None:
            return self._docs.get((doc_id, version))
        latest = self._latest.get(doc_id)
        return self._docs.get((doc_id, latest)) if latest is not None else None

    def list_documents(self, status: str | None = None) -> list[Document]:
        docs = list(self._docs.values())
        if status is None:
            return docs
        return [d for d in docs if d.status.value == status]

    # ---------- 分片 ----------
    def put_chunk(self, chunk: Chunk) -> None:
        self._chunks[chunk.chunk_uid] = chunk

    def get_chunk(self, chunk_uid: str) -> Chunk | None:
        return self._chunks.get(chunk_uid)

    def list_chunks(self, doc_id: str | None = None, version: int | None = None) -> list[Chunk]:
        """列出分片。

        ``doc_id=None`` 表示**列出全部**分片 —— 结构化精确路
        （FR-6 的 SQL 路）需要按 token 全库扫描，不预先知道 doc_id。

        注：``doc_id`` 之前是**必填**位置参数，而调用方
        （``sql_recall``）按"全库扫描"语义调用它 —— 每次调用都抛
        ``TypeError``，SQL 精确路实际上**从未生效**。
        """
        chunks = list(self._chunks.values())
        if doc_id is not None:
            chunks = [c for c in chunks if c.doc_id == doc_id]
        if version is not None:
            chunks = [c for c in chunks if c.version == version]
        return sorted(chunks, key=lambda c: c.ordinal)

    def health(self) -> bool:
        return True

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)


__all__ = [
    "InMemoryKeywordStore",
    "InMemoryMetaStore",
    "InMemoryVectorStore",
    "tokenize",
]
