"""FR-2 解析切分单元测试（6 策略 + 三专道 + parse_confidence）。"""

from __future__ import annotations

from vnokh.services.parsing import (
    OCR_CONFUSABLE_MAP,
    PARSE_REVIEW_THRESHOLD,
    ChunkStrategy,
    DocumentParser,
    normalize_dtc_code,
)


# ============================ DTC 专道 ============================
def test_normalize_dtc_code_keeps_valid_code() -> None:
    assert normalize_dtc_code("P0300") == "P0300"


def test_normalize_dtc_code_sub_code() -> None:
    assert normalize_dtc_code("P0301A") == "P0301A"


def test_normalize_dtc_code_fixes_o_to_zero() -> None:
    """OCR 易错字符：O → 0。"""
    assert normalize_dtc_code("PO300") == "P0300"


def test_normalize_dtc_code_fixes_l_to_one() -> None:
    assert normalize_dtc_code("Pl300") == "P1300"


def test_normalize_dtc_code_fixes_b_to_eight() -> None:
    assert normalize_dtc_code("P0B00") == "P0800"


def test_normalize_dtc_code_fixes_s_to_five() -> None:
    assert normalize_dtc_code("P0S00") == "P0500"


def test_normalize_dtc_code_preserves_leading_letter() -> None:
    """首位字母不可纠正（U0 与 00 语义不同）。"""
    assert normalize_dtc_code("U0100") == "U0100"


def test_normalize_dtc_code_is_idempotent() -> None:
    once = normalize_dtc_code("PO300")
    assert normalize_dtc_code(once) == once


def test_ocr_confusable_map_covers_documented_pairs() -> None:
    for wrong, right in (("O", "0"), ("I", "1"), ("B", "8"), ("S", "5")):
        assert OCR_CONFUSABLE_MAP[wrong] == right


# ============================ 表格专道 ============================
TABLE_TEXT = """第一章 总则
本手册适用于 X5 车型。

表 1-1 高压配电盒紧固扭矩
序号 | 部位 | 扭矩
1 | 上盖 | 45 N·m
2 | 下盖 | 30 N·m

正文继续说明其他内容。
"""


def test_table_is_kept_as_one_block() -> None:
    """表格专道：整表一片，不切碎（R-19 核心诉求）。"""
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D1")
    table_blocks = [b for b in result.blocks if b.strategy is ChunkStrategy.TABLE]
    assert len(table_blocks) == 1
    assert table_blocks[0].meta["table_lines"] == 4


def test_table_keeps_all_rows() -> None:
    """表格内容不得丢失 —— 参数不被切碎。"""
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D1")
    table_text = "\n".join(c.text for c in result.chunks if "45 N·m" in c.text)
    assert "45 N·m" in table_text
    assert "30 N·m" in table_text


def test_table_has_structured_summary() -> None:
    """FR-4 双索引：表格块带结构化摘要。"""
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D1")
    table = next(b for b in result.blocks if b.strategy is ChunkStrategy.TABLE)
    assert table.meta["table_summary"]
    assert "扭矩" in table.meta["table_summary"]


def test_table_header_is_not_duplicated() -> None:
    """回归防线：表头不得在分片里出现两次。"""
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D1")
    table_chunk = next(c for c in result.chunks if "45 N·m" in c.text)
    assert table_chunk.text.count("序号 | 部位 | 扭矩") == 1


def test_table_needs_human_review() -> None:
    """FR-2：表格/数值区置信度 < 0.9 → 强制人工复核。"""
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D1")
    assert result.needs_review, "表格块必须进入人工复核队列"


def test_table_review_threshold_is_nine() -> None:
    assert PARSE_REVIEW_THRESHOLD == 0.9


# ============================ 步骤专道 ============================
STEP_TEXT = """维修步骤
1. 断开高压连接器。
2. 拆下配电盒上盖。
3. 检查内部熔断器。
4. 按扭矩值紧固并复装。
"""


def test_steps_are_recognized() -> None:
    parser = DocumentParser()
    result = parser.parse(STEP_TEXT, doc_id="D2")
    step_blocks = [b for b in result.blocks if b.strategy is ChunkStrategy.STEP]
    assert step_blocks, "步骤块必须被识别"


def test_step_seq_is_preserved() -> None:
    """步骤专道：保留序列完整性标记 step_seq。"""
    parser = DocumentParser()
    result = parser.parse(STEP_TEXT, doc_id="D2")
    seqs = [b.meta["step_seq"] for b in result.blocks if b.strategy is ChunkStrategy.STEP]
    assert seqs == [1, 2, 3, 4]


def test_step_chunks_carry_step_seq() -> None:
    parser = DocumentParser()
    result = parser.parse(STEP_TEXT, doc_id="D2")
    step_chunks = [c for c in result.chunks if c.strategy.endswith("S5_step")]
    assert step_chunks
    assert all(c.step_seq is not None for c in step_chunks)


def test_step_content_is_not_split() -> None:
    """步骤不得被切成碎片（序列完整性）。"""
    parser = DocumentParser()
    result = parser.parse(STEP_TEXT, doc_id="D2")
    step_text = "".join(c.text for c in result.chunks if c.strategy.endswith("S5_step"))
    assert "断开高压连接器" in step_text
    assert "按扭矩值紧固并复装" in step_text


# ============================ 通用策略 ============================
def test_heading_strategy_detected() -> None:
    parser = DocumentParser()
    result = parser.parse("# 第一章 概述\n\n正文内容。\n", doc_id="D3")
    assert any(b.strategy is ChunkStrategy.HEADING for b in result.blocks)


def test_chapter_strategy_detected() -> None:
    parser = DocumentParser()
    result = parser.parse("第 3 章 电气系统\n\n正文内容。\n", doc_id="D4")
    assert any(b.strategy is ChunkStrategy.CHAPTER for b in result.blocks)


def test_paragraph_fallback() -> None:
    parser = DocumentParser()
    result = parser.parse("这是一段普通正文，没有任何结构标记。\n", doc_id="D5")
    assert any(b.strategy is ChunkStrategy.PARAGRAPH for b in result.blocks)


def test_long_block_uses_fixed_window() -> None:
    """超长通用块 → S6 定长窗口兜底。"""
    parser = DocumentParser(max_chunk_chars=100)
    result = parser.parse("A" * 500 + "\n", doc_id="D6")
    assert len(result.chunks) > 1


def test_dedicated_lanes_are_not_windowed() -> None:
    """专道**不**走定长窗口（否则表格会被切碎）。"""
    parser = DocumentParser(max_chunk_chars=20)
    result = parser.parse(TABLE_TEXT, doc_id="D7")
    table_chunks = [c for c in result.chunks if "45 N·m" in c.text]
    assert len(table_chunks) == 1


# ============================ 产出结构 ============================
def test_chunk_uid_is_stable_and_ordered() -> None:
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D8", version=3)
    assert result.chunks[0].chunk_uid.startswith("D8-v3-")
    ordinals = [c.ordinal for c in result.chunks]
    assert ordinals == list(range(1, len(ordinals) + 1))


def test_chunk_carries_doc_and_version() -> None:
    parser = DocumentParser()
    result = parser.parse("正文。", doc_id="D9", version=2)
    assert all(c.doc_id == "D9" and c.version == 2 for c in result.chunks)


def test_blocks_cover_original_offsets() -> None:
    """切分前后左右对照 → 块保留原文偏移。"""
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D10")
    for b in result.blocks:
        assert b.start >= 0
        assert b.end >= b.start


def test_dtc_chunks_use_normalized_code() -> None:
    """DTC 专道：码值确定性纠正后才建分片（否则 BM25 会分裂）。"""
    parser = DocumentParser()
    chunks = parser.extract_dtc_chunks("PO300 发动机失火\n", doc_id="D11")
    assert chunks
    assert chunks[0].chunk_uid.endswith("P0300")
    assert chunks[0].strategy == "dtc_lane"


def test_parse_dtc_table_key_includes_brand_and_year() -> None:
    """DTC 码表主键 (brand+model_year+code+sub_code)。"""
    parser = DocumentParser()
    chunks = parser.parse_dtc_table(
        "P0300 发动机失火\n", doc_id="D12", brand="星河", model_year=2022
    )
    assert "星河" in chunks[0].chunk_uid
    assert "2022" in chunks[0].chunk_uid
    assert "P0300" in chunks[0].chunk_uid


def test_dtc_code_not_tokenized() -> None:
    """码值不参与分词 —— 分片文本里码值保持原样且不被拆散。"""
    parser = DocumentParser()
    chunks = parser.extract_dtc_chunks("P0300 发动机失火\n", doc_id="D13")
    assert chunks[0].text.startswith("P0300")


def test_empty_document_produces_no_chunks() -> None:
    parser = DocumentParser()
    result = parser.parse("", doc_id="D14")
    assert result.chunks == []


def test_whitespace_only_document_produces_no_chunks() -> None:
    parser = DocumentParser()
    result = parser.parse("   \n\n  \n", doc_id="D15")
    assert result.chunks == []


def test_ok_flag_reflects_review_queue() -> None:
    parser = DocumentParser()
    assert parser.parse("纯正文一段。", doc_id="D16").ok
    assert not parser.parse(TABLE_TEXT, doc_id="D17").ok


def test_review_warning_message_is_actionable() -> None:
    parser = DocumentParser()
    result = parser.parse(TABLE_TEXT, doc_id="D18")
    assert result.warnings
    assert "人工复核" in result.warnings[0]
