"""FR-7.1 实体链接器单元测试。"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import NodeType
from vnokh.domain.models import GraphNode
from vnokh.services.entity_linker import (
    EXACT_CONFIDENCE,
    FUZZY_MIN_CONFIDENCE,
    EntityLinker,
)


@pytest.fixture
def linker() -> EntityLinker:
    return EntityLinker(
        [
            GraphNode(node_id="p-pdu", node_type=NodeType.PART, name="高压配电盒"),
            GraphNode(
                node_id="p-pdu-alias",
                node_type=NodeType.PART,
                name="电池包高压分配单元",
                props={"aliases": ["PDU"]},
            ),
            GraphNode(
                node_id="d-p0afa",
                node_type=NodeType.DTC,
                name="P0AFA 绝缘阻值低",
                props={"dtc_code": "P0AFA"},
            ),
            GraphNode(
                node_id="p-hvac",
                node_type=NodeType.PART,
                name="空调滤芯",
                props={"part_no": "AC-FLT-001"},
            ),
            GraphNode(
                node_id="v-x5-2022",
                node_type=NodeType.VARIANT,
                name="X5 2022 旗舰",
                props={"variant_id": "星河-X5-2022-旗舰-纯电-中国", "model_year": 2022},
            ),
        ]
    )


# ---------- 词典精确匹配 ----------
def test_links_by_node_name(linker: EntityLinker) -> None:
    result = linker.link("高压配电盒怎么拆")
    assert result.node_ids == ["p-pdu"]
    assert result.entities[0].confidence == EXACT_CONFIDENCE


def test_links_by_alias(linker: EntityLinker) -> None:
    result = linker.link("PDU 有异响")
    assert result.node_ids == ["p-pdu-alias"]


def test_links_by_dtc_code(linker: EntityLinker) -> None:
    result = linker.link("仪表报 P0AFA 怎么办")
    assert "d-p0afa" in result.node_ids


def test_links_by_part_no(linker: EntityLinker) -> None:
    result = linker.link("件号 AC-FLT-001 多少钱")
    assert "p-hvac" in result.node_ids


def test_longest_term_wins(linker: EntityLinker) -> None:
    """长词优先：'电池包高压分配单元' 不应被短词截断成 '电池包'。"""
    result = linker.link("电池包高压分配单元")
    assert result.node_ids == ["p-pdu-alias"]


def test_no_match_returns_empty(linker: EntityLinker) -> None:
    result = linker.link("今天天气怎么样")
    assert result.node_ids == []


# ---------- 强约束 ----------
def test_variant_mismatch_is_excluded(linker: EntityLinker) -> None:
    """节点带 variant_id 且与当前构型不符 → 排除。"""
    result = linker.link(
        "X5 2022 旗舰",
        current_variant_id="星河-X5-2023-旗舰-纯电-中国",
        current_model_year=2023,
    )
    assert "v-x5-2022" not in result.node_ids


def test_variant_match_is_kept(linker: EntityLinker) -> None:
    result = linker.link(
        "X5 2022 旗舰",
        current_variant_id="星河-X5-2022-旗舰-纯电-中国",
        current_model_year=2022,
    )
    assert "v-x5-2022" in result.node_ids


def test_model_year_mismatch_is_excluded(linker: EntityLinker) -> None:
    result = linker.link("X5 2022 旗舰", current_model_year=2023)
    assert "v-x5-2022" not in result.node_ids


# ---------- 模糊兜底 ----------
def test_fuzzy_match_gives_low_confidence(linker: EntityLinker) -> None:
    """词典未命中 → 模糊兜底，置信度低于精确匹配。"""
    result = linker.link("高压配电")
    if result.entities:
        assert result.entities[0].confidence < EXACT_CONFIDENCE
        assert result.entities[0].method == "fuzzy"


def test_fuzzy_below_threshold_is_dropped(linker: EntityLinker) -> None:
    result = linker.link("完全无关的短文本")
    assert all(e.confidence >= FUZZY_MIN_CONFIDENCE for e in result.entities)


# ---------- 结果结构 ----------
def test_node_ids_are_deduplicated(linker: EntityLinker) -> None:
    result = linker.link("高压配电盒 配电盒 PDU")
    assert len(result.node_ids) == len(set(result.node_ids))


def test_empty_text_returns_empty_result(linker: EntityLinker) -> None:
    result = linker.link("")
    assert result.node_ids == []
    assert len(result) == 0


def test_index_can_be_rebuilt(linker: EntityLinker) -> None:
    linker.index_nodes([GraphNode(node_id="n1", node_type=NodeType.PART, name="新零件")])
    result = linker.link("新零件")
    assert result.node_ids == ["n1"]
