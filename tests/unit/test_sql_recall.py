"""SQL 精确路：模板校验 + token 索引。"""

from __future__ import annotations

import pytest

from vnokh.domain.models import Chunk
from vnokh.services.sql_recall import (
    ExactTokenIndex,
    SqlRecallError,
    build_sql_recall,
    extract_exact_tokens,
    ocr_variants,
    validate_template,
)


def _chunk(uid: str, text: str, **meta) -> Chunk:
    return Chunk(
        chunk_uid=uid,
        doc_id="D1",
        version=1,
        strategy="para",
        text=text,
        metadata=meta,
    )


def test_extract_dtc_and_part() -> None:
    toks = extract_exact_tokens("故障码 P0300，件号 BRK-12345")
    kinds = {t.kind: t.value for t in toks}
    assert kinds["dtc"] == "P0300"
    assert kinds["part"] == "BRK-12345"


def test_ocr_variants_correct_near_dtc() -> None:
    assert "P0123" in ocr_variants("P0I23")
    toks = extract_exact_tokens("读码 P0I23")
    assert any(t.value == "P0123" for t in toks)


def test_validate_template_rejects_injection() -> None:
    with pytest.raises(SqlRecallError):
        validate_template("drop_table", {"token": "P0300"})
    with pytest.raises(SqlRecallError):
        validate_template("exact_token", {"token": "P0300; DROP"})


def test_exact_index_lookup_not_substring() -> None:
    idx = ExactTokenIndex()
    idx.index_chunk(_chunk("c1", "诊断码 P0300 随机缺火"))
    idx.index_chunk(_chunk("c2", "文本里偶然出现 XP0300Y 不应命中"))
    hits = idx.lookup("P0300", kinds=("dtc",))
    assert [uid for uid, _ in hits] == ["c1"]


def test_build_sql_recall_callback() -> None:
    chunks = {
        "c1": _chunk("c1", "DTC P0420 催化效率偏低"),
        "c2": _chunk("c2", "前制动片 AB-998877"),
    }
    idx = ExactTokenIndex()
    idx.index_chunks(chunks.values())
    fn = build_sql_recall(index=idx, get_chunk=chunks.get)
    hits = fn("请查 P0420")
    assert len(hits) == 1
    assert hits[0].source == "sql"
    assert hits[0].chunk_uid == "c1"
    assert fn("无关闲聊") == []
