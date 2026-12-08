"""AUTO-9 / FR-16 构型批次一致性引擎单元测试。"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.domain.models import ParamCard, Variant, VariantBatch
from vnokh.services.batch import VariantBatchEngine

VID_2022 = "星河-X5-2022-旗舰-纯电-中国"
VID_2023 = "星河-X5-2023-旗舰-纯电-中国"


@pytest.fixture
def engine() -> VariantBatchEngine:
    return VariantBatchEngine(
        [
            VariantBatch(
                batch_id="b-2022",
                variant_id=VID_2022,
                change_type="model_year",
                effective_date=dt.date(2022, 1, 1),
                supersedes_from=dt.date(2022, 1, 1),
            ),
            VariantBatch(
                batch_id="b-2023",
                variant_id=VID_2023,
                change_type="model_year",
                effective_date=dt.date(2023, 1, 1),
                supersedes_from=dt.date(2023, 1, 1),
            ),
        ]
    )


def card(
    param_id: str,
    variant_id: str,
    *,
    batch_from: dt.date | None = None,
    batch_to: dt.date | None = None,
    name: str = "紧固扭矩",
) -> ParamCard:
    return ParamCard(
        param_id=param_id,
        name=name,
        value="25",
        unit="N·m",
        variant_id=variant_id,
        batch_from=batch_from,
        batch_to=batch_to,
        source_chunk="chunk-1",
        source_doc_id="doc-1",
    )


# ---------- 匹配 ----------
def test_matching_card_passes(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check(
        [card("p1", VID_2022, batch_from=dt.date(2021, 1, 1), batch_to=dt.date(2022, 12, 31))],
        variant,
        as_of=dt.date(2022, 6, 1),
    )
    assert result.ok is True
    assert len(result.matched) == 1
    assert result.out_of_scope == ()


def test_card_from_other_variant_is_out_of_scope(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check(
        [card("p1", VID_2023, batch_from=dt.date(2023, 1, 1))],
        variant,
        as_of=dt.date(2022, 6, 1),
    )
    assert result.ok is False
    assert len(result.out_of_scope) == 1
    assert result.matched == ()


def test_card_outside_batch_window_is_out_of_scope(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check(
        [card("p1", VID_2022, batch_from=dt.date(2021, 1, 1), batch_to=dt.date(2021, 12, 31))],
        variant,
        as_of=dt.date(2022, 6, 1),
    )
    assert result.ok is False
    assert len(result.out_of_scope) == 1


def test_card_before_batch_start_is_out_of_scope(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check(
        [card("p1", VID_2022, batch_from=dt.date(2022, 6, 1))],
        variant,
        as_of=dt.date(2022, 1, 1),
    )
    assert result.ok is False
    assert len(result.out_of_scope) == 1


# ---------- 构型未锁定 ----------
def test_no_variant_makes_everything_indeterminate(engine: VariantBatchEngine) -> None:
    result = engine.check([card("p1", VID_2022)], None)
    assert result.ok is False
    assert len(result.indeterminate) == 1
    assert result.matched == ()
    assert result.out_of_scope == ()


# ---------- 批次信息缺失 ----------
def test_missing_batch_info_is_indeterminate_when_multiple_batches(
    engine: VariantBatchEngine, variant: Variant
) -> None:
    engine.register_batch(
        VariantBatch(
            batch_id="b-2022-rev",
            variant_id=VID_2022,
            change_type="part_supersede",
            effective_date=dt.date(2022, 7, 1),
        )
    )
    result = engine.check([card("p1", VID_2022)], variant, as_of=dt.date(2022, 6, 1))
    assert result.ok is False
    assert len(result.indeterminate) == 1


def test_missing_batch_info_is_accepted_with_single_batch(
    engine: VariantBatchEngine, variant: Variant
) -> None:
    result = engine.check([card("p1", VID_2022)], variant, as_of=dt.date(2022, 6, 1))
    assert result.ok is True
    assert len(result.matched) == 1


# ---------- 变更提示（旧批次降权不删除） ----------
def test_change_notice_mentions_out_of_scope_cards(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check(
        [card("p1", VID_2022, batch_from=dt.date(2021, 1, 1), batch_to=dt.date(2021, 12, 31))],
        variant,
        as_of=dt.date(2022, 6, 1),
    )
    assert result.change_notice is not None
    assert "批次" in result.change_notice
    assert "未删除" in result.change_notice


def test_no_change_notice_for_single_batch(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check(
        [card("p1", VID_2022, batch_from=dt.date(2021, 1, 1), batch_to=dt.date(2022, 12, 31))],
        variant,
        as_of=dt.date(2022, 6, 1),
    )
    assert result.change_notice is None


# ---------- 固定拒答 ----------
def test_fixed_refusal_for_out_of_scope(engine: VariantBatchEngine, variant: Variant) -> None:
    result = engine.check([card("p1", VID_2023)], variant)
    refusal = engine.fixed_refusal(result)
    assert "批次" in refusal
    assert "阻断" in refusal


def test_fixed_refusal_for_indeterminate(engine: VariantBatchEngine) -> None:
    result = engine.check([card("p1", VID_2022)], None)
    refusal = engine.fixed_refusal(result)
    assert "批次" in refusal
    assert "阻断" in refusal


# ---------- 生效批次查询 ----------
def test_effective_batch(engine: VariantBatchEngine) -> None:
    batch = engine.effective_batch(VID_2022, dt.date(2022, 6, 1))
    assert batch is not None
    assert batch.batch_id == "b-2022"


def test_effective_batch_before_any_batch(engine: VariantBatchEngine) -> None:
    assert engine.effective_batch(VID_2022, dt.date(2019, 1, 1)) is None


def test_effective_batch_unknown_variant(engine: VariantBatchEngine) -> None:
    assert engine.effective_batch("v-unknown", dt.date(2022, 6, 1)) is None
