"""进程内向量库 / 关键词库 / 元数据库适配器单元测试（local 形态）。"""

from __future__ import annotations

import pytest

from vnokh.adapters.memory_stores import (
    InMemoryKeywordStore,
    InMemoryMetaStore,
    InMemoryVectorStore,
    tokenize,
)
from vnokh.domain.enums import AuthorityRank, DocType
from vnokh.domain.models import Chunk, Document


def _chunk(uid: str, doc: str, text: str, ordinal: int = 0) -> Chunk:
    return Chunk(chunk_uid=uid, doc_id=doc, version=1, strategy="s1", text=text, ordinal=ordinal)


def _doc(doc_id: str, version: int = 1, title: str = "手册") -> Document:
    return Document(
        doc_id=doc_id,
        version=version,
        title=title,
        doc_type=DocType.MANUAL,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
    )


# ============================ 分词 ============================
def test_tokenize_splits_english_words() -> None:
    assert "abc123" in tokenize("ABC123 故障")


def test_tokenize_splits_cjk_into_chars_and_bigrams() -> None:
    tokens = tokenize("电池故障")
    assert "电" in tokens
    assert "池故" in tokens


# ============================ 向量库 ============================
def test_vector_store_upsert_and_count() -> None:
    store = InMemoryVectorStore(dim=4)
    store.upsert(_chunk("c1", "d1", "文本"), [1.0, 0.0, 0.0, 0.0])
    assert store.count() == 1


def test_vector_store_search_ranks_by_similarity() -> None:
    store = InMemoryVectorStore(dim=2)
    store.upsert(_chunk("c1", "d1", "a"), [1.0, 0.0])
    store.upsert(_chunk("c2", "d1", "b"), [0.0, 1.0])
    results = store.search([1.0, 0.0], top_k=2)
    assert results[0][0] == "c1"
    assert results[0][1] > results[1][1]


def test_vector_store_delete_by_doc() -> None:
    store = InMemoryVectorStore(dim=2)
    store.upsert(_chunk("c1", "d1", "a"), [1.0, 0.0])
    store.upsert(_chunk("c2", "d2", "b"), [0.0, 1.0])
    assert store.delete_by_doc("d1") == 1
    assert store.count() == 1


def test_vector_store_empty_search_is_safe() -> None:
    store = InMemoryVectorStore(dim=2)
    assert store.search([1.0, 0.0]) == []


def test_vector_store_zero_query_returns_empty() -> None:
    store = InMemoryVectorStore(dim=2)
    store.upsert(_chunk("c1", "d1", "a"), [1.0, 0.0])
    assert store.search([0.0, 0.0]) == []


# ============================ 关键词库 ============================
def test_keyword_store_upsert_and_count() -> None:
    store = InMemoryKeywordStore()
    store.upsert(_chunk("c1", "d1", "电池热失控"), tokenize("电池热失控"))
    assert store.count() == 1


def test_keyword_store_finds_matching_chunk() -> None:
    store = InMemoryKeywordStore()
    store.upsert(_chunk("c1", "d1", "电池热失控警告"), tokenize("电池热失控警告"))
    store.upsert(_chunk("c2", "d1", "空调滤芯更换"), tokenize("空调滤芯更换"))
    results = store.search("电池热失控", top_k=5)
    assert results
    assert results[0][0] == "c1"


def test_keyword_store_relevance_is_positive() -> None:
    store = InMemoryKeywordStore()
    store.upsert(_chunk("c1", "d1", "电池热失控"), tokenize("电池热失控"))
    results = store.search("电池热失控")
    assert results[0][1] > 0


def test_keyword_store_part_no_gets_exact_boost() -> None:
    """件号精确路：查询含件号时精确命中应排在前面。"""
    store = InMemoryKeywordStore()
    store.upsert(_chunk("c1", "d1", "普通零件说明"), tokenize("普通零件说明"))
    store.upsert(_chunk("c2", "d1", "件号 AC-FLT-001 适用于 X5"), tokenize("件号 AC-FLT-001 适用于 X5"))
    results = store.search("AC-FLT-001", top_k=5)
    assert results[0][0] == "c2"


def test_keyword_store_delete_by_doc() -> None:
    store = InMemoryKeywordStore()
    store.upsert(_chunk("c1", "d1", "电池"), tokenize("电池"))
    store.upsert(_chunk("c2", "d2", "空调"), tokenize("空调"))
    assert store.delete_by_doc("d1") == 1
    assert store.count() == 1


def test_keyword_store_reupsert_does_not_double_count() -> None:
    """同 chunk_uid 重写 → 词频不叠加。"""
    store = InMemoryKeywordStore()
    chunk = _chunk("c1", "d1", "电池")
    store.upsert(chunk, tokenize("电池"))
    first = store.search("电池")[0][1]
    store.upsert(chunk, tokenize("电池"))
    second = store.search("电池")[0][1]
    assert first == pytest.approx(second)


def test_keyword_store_empty_query_is_safe() -> None:
    store = InMemoryKeywordStore()
    store.upsert(_chunk("c1", "d1", "电池"), tokenize("电池"))
    assert store.search("") == []


# ============================ 元数据库 ============================
def test_meta_store_put_and_get_document() -> None:
    store = InMemoryMetaStore()
    store.put_document(_doc("d1"))
    assert store.get_document("d1") is not None
    assert store.get_document("d1").title == "手册"


def test_meta_store_get_latest_version() -> None:
    store = InMemoryMetaStore()
    store.put_document(_doc("d1", version=1, title="v1"))
    store.put_document(_doc("d1", version=2, title="v2"))
    assert store.get_document("d1").version == 2
    assert store.get_document("d1", version=1).title == "v1"


def test_meta_store_list_documents_by_status() -> None:
    store = InMemoryMetaStore()
    store.put_document(_doc("d1"))
    assert len(store.list_documents()) == 1
    assert store.list_documents(status="active") == []
    assert len(store.list_documents(status="drafting")) == 1


def test_meta_store_chunks_are_ordered() -> None:
    store = InMemoryMetaStore()
    store.put_chunk(_chunk("c2", "d1", "第二片", ordinal=2))
    store.put_chunk(_chunk("c1", "d1", "第一片", ordinal=1))
    chunks = store.list_chunks("d1")
    assert [c.chunk_uid for c in chunks] == ["c1", "c2"]


def test_meta_store_get_chunk() -> None:
    store = InMemoryMetaStore()
    store.put_chunk(_chunk("c1", "d1", "内容"))
    assert store.get_chunk("c1").text == "内容"
    assert store.get_chunk("missing") is None
