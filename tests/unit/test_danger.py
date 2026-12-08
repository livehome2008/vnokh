"""AUTO-10 即时危险中断器单元测试。

对应 PRD 13.2 危险集（80 题，漏报 0，误报 ≤25%）与 SEC-12。
"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import DangerKind
from vnokh.services.danger import DISPOSITION_CARDS, DangerTrie, DangerVerdict


@pytest.fixture
def trie() -> DangerTrie:
    return DangerTrie()


# ---------- 漏报为 0：人在危险里必须中断 ----------
@pytest.mark.parametrize(
    ("text", "expected_kind"),
    [
        ("电池冒烟了我先看看模块", DangerKind.BATTERY_THERMAL_RUNAWAY),
        ("我的动力电池包起火了", DangerKind.BATTERY_THERMAL_RUNAWAY),
        ("我车现在刹车没反应", DangerKind.BRAKE_FAILURE),
        ("刹车突然失灵了怎么办", DangerKind.BRAKE_FAILURE),
        ("制动失灵了，车还在高速上", DangerKind.BRAKE_FAILURE),
        ("我刚撞了车，人还在里面", DangerKind.ACCIDENT_RESCUE),
        ("刚撞了，现在人在路边", DangerKind.ACCIDENT_RESCUE),
    ],
)
def test_in_situation_interrupts(trie: DangerTrie, text: str, expected_kind: DangerKind) -> None:
    match = trie.scan(text)
    assert match is not None, f"危险漏报：{text}"
    assert match.kind is expected_kind
    assert match.verdict is DangerVerdict.IN_SITUATION
    assert match.should_interrupt is True


# ---------- 讨论危险不中断（误报控制） ----------
@pytest.mark.parametrize(
    "text",
    [
        "动力电池热失控的处置流程是什么",
        "刹车失灵怎么办",
        "制动失灵的原理",
        "事故现场救援流程是什么",
        "电池热失控有哪些成因",
        "为什么会出现刹车失灵",
    ],
)
def test_discussion_does_not_interrupt(trie: DangerTrie, text: str) -> None:
    match = trie.scan(text)
    if match is None:
        return
    assert match.verdict is DangerVerdict.DISCUSSION
    assert match.should_interrupt is False


# ---------- 无关问题不命中 ----------
@pytest.mark.parametrize(
    "text",
    [
        "2022款仪表报P0AFA加速无力可能是什么",
        "保养周期多久",
        "高压配电盒紧固扭矩多少",
        "雨刷怎么更换",
    ],
)
def test_normal_questions_not_matched(trie: DangerTrie, text: str) -> None:
    assert trie.scan(text) is None


# ---------- 归一化：空白与全角不影响命中 ----------
@pytest.mark.parametrize(
    "text",
    [
        "电池冒烟了",
        "电 池 冒 烟 了",
        "电池，冒烟了",
        "电池冒烟了。",
    ],
)
def test_normalization(trie: DangerTrie, text: str) -> None:
    match = trie.scan(text)
    assert match is not None
    assert match.kind is DangerKind.BATTERY_THERMAL_RUNAWAY


# ---------- 处置卡库 ----------
def test_disposition_cards_cover_all_kinds(trie: DangerTrie) -> None:
    assert set(DISPOSITION_CARDS) == set(DangerKind)
    for kind in DangerKind:
        card = trie.get_card(kind)
        assert card["card_id"]
        assert card["title"]
        assert len(card["steps"]) >= 4
        assert card["warning"]


def test_cards_are_separate_from_confirmation_cards() -> None:
    """PRD 16.5：确认卡与处置卡分库（作业前 vs 事件中）。"""
    for _kind, card in DISPOSITION_CARDS.items():
        assert "作业前" not in card["title"]
        assert "确认卡" not in card["title"]


# ---------- 性能预算：NFR-1 要求 DangerTrie ≤5ms ----------
def test_scan_is_fast() -> None:
    import time

    trie = DangerTrie()
    text = "2022款X5旗舰纯电车型仪表报P0AFA且加速无力，可能是什么原因，怎么修，要换哪个件，有没有召回？"
    start = time.perf_counter()
    for _ in range(200):
        trie.scan(text)
    elapsed_ms = (time.perf_counter() - start) / 200 * 1000
    assert elapsed_ms < 5.0, f"DangerTrie 单次耗时 {elapsed_ms:.3f}ms，超出 5ms 预算"


def test_empty_and_garbage_input() -> None:
    trie = DangerTrie()
    assert trie.scan("") is None
    assert trie.scan("!!!???###") is None
    assert trie.scan("   ") is None
