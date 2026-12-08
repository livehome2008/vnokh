"""AUTO-9 / FR-16 构型批次一致性引擎。

核心命题：**参数属于车，不属于文档**。

- ``variant_batch`` 记录改款/年款/零件替代的生效区间。
- 参数卡带 ``batch_from`` / ``batch_to``。
- 检索前按 ``current_variant`` 过滤；出口校验"答案内批次 ⊆ 当前构型"。
- 无当前批次参数 → 固定拒答（旧批次降权不删除 + 变更提示）。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from vnokh.domain.models import ParamCard, RetrievalHit, Variant, VariantBatch


@dataclass(frozen=True, slots=True)
class BatchCheckResult:
    """批次一致性校验结果。"""

    ok: bool
    #: 落在当前构型批次内的参数卡
    matched: tuple[ParamCard, ...]
    #: 落在当前构型之外的参数卡（越界）
    out_of_scope: tuple[ParamCard, ...]
    #: 因批次缺失而无法判定（→ 固定拒答）
    indeterminate: tuple[ParamCard, ...]
    #: 变更提示（旧批次降权不删除）
    change_notice: str | None = None


class VariantBatchEngine:
    """构型批次一致性引擎。"""

    def __init__(self, batches: list[VariantBatch] | None = None) -> None:
        self._batches: list[VariantBatch] = list(batches or [])

    def register_batch(self, batch: VariantBatch) -> None:
        self._batches.append(batch)

    def batches_for(self, variant_id: str) -> list[VariantBatch]:
        return [b for b in self._batches if b.variant_id == variant_id]

    def effective_batch(self, variant_id: str, as_of: dt.date) -> VariantBatch | None:
        """返回该构型在时点生效的批次（生效日期最新且 ≤ as_of）。"""
        candidates = [
            b
            for b in self._batches
            if b.variant_id == variant_id and b.effective_date <= as_of
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda b: b.effective_date)

    def check(
        self,
        cards: list[ParamCard],
        current_variant: Variant | None,
        *,
        as_of: dt.date | None = None,
    ) -> BatchCheckResult:
        """校验参数卡批次是否落在当前构型内。"""
        as_of = as_of or dt.date.today()
        if current_variant is None:
            # 构型未锁定 → 无法判定，全部标为 indeterminate
            return BatchCheckResult(
                ok=False,
                matched=(),
                out_of_scope=(),
                indeterminate=tuple(cards),
                change_notice=None,
            )

        variant_id = current_variant.variant_id
        matched: list[ParamCard] = []
        out_of_scope: list[ParamCard] = []
        indeterminate: list[ParamCard] = []

        for card in cards:
            if card.variant_id != variant_id:
                out_of_scope.append(card)
                continue
            if card.batch_from is None and card.batch_to is None:
                # 无批次信息：若该构型只有一个有效批次则视为适用，否则不可判定
                batches = self.batches_for(variant_id)
                if len(batches) <= 1:
                    matched.append(card)
                else:
                    indeterminate.append(card)
                continue
            if card.batch_from is not None and as_of < card.batch_from:
                out_of_scope.append(card)
                continue
            if card.batch_to is not None and as_of > card.batch_to:
                out_of_scope.append(card)
                continue
            matched.append(card)

        change_notice = self._change_notice(variant_id, as_of, out_of_scope)
        ok = bool(matched) and not out_of_scope and not indeterminate
        return BatchCheckResult(
            ok=ok,
            matched=tuple(matched),
            out_of_scope=tuple(out_of_scope),
            indeterminate=tuple(indeterminate),
            change_notice=change_notice,
        )

    def _change_notice(
        self,
        variant_id: str,
        as_of: dt.date,
        out_of_scope: list[ParamCard],
    ) -> str | None:
        """生成批次变更提示（旧批次降权不删除）。"""
        batches = self.batches_for(variant_id)
        if len(batches) <= 1 and not out_of_scope:
            return None
        notice = f"该构型存在 {len(batches)} 个批次记录，参数按批次区间生效，请核对当前批次。"
        if out_of_scope:
            names = "、".join(sorted({c.name for c in out_of_scope}))
            notice += f"当前构型不适用：{names}（旧批次已降权，未删除）。"
        return notice

    def fixed_refusal(self, result: BatchCheckResult) -> str:
        """无当前批次参数时的固定拒答文案（AUTO-9 / FR-16）。"""
        if result.out_of_scope:
            return (
                "未找到适用于当前构型与批次的参数。相关参数属于其他批次或构型，"
                "已按批次一致性规则阻断，请确认车型年款与配置后重试，或咨询授权售后。"
            )
        if result.indeterminate:
            return (
                "无法确认参数适用的批次区间（批次信息缺失），已按构型批次一致性规则阻断，"
                "请咨询授权售后确认。"
            )
        return "未找到适用于当前构型与批次的参数，已按构型批次一致性规则阻断。"

    def list_batches(self) -> list[VariantBatch]:
        return list(self._batches)

    def filter_hits_t0(
        self,
        hits: Sequence[RetrievalHit],
        current_variant: Variant | None,
        *,
        as_of: dt.date | None = None,
    ) -> tuple[list[RetrievalHit], int]:
        """T+0：按当前构型生效批次过滤召回命中。

        规则：
        - 无构型 / 无批次登记 → 不过滤（保持兼容）；
        - hit 无 ``batch_from``/``batch_to`` → 保留（通用件）；
        - 区间与 ``as_of`` / 生效批次冲突 → 剔除。
        返回 ``(保留列表, 剔除数)``。
        """
        as_of = as_of or dt.date.today()
        if current_variant is None:
            return list(hits), 0
        batches = self.batches_for(current_variant.variant_id)
        if not batches:
            return list(hits), 0
        effective = self.effective_batch(current_variant.variant_id, as_of)
        kept: list[RetrievalHit] = []
        dropped = 0
        for hit in hits:
            meta = hit.metadata or {}
            bf = _as_date(meta.get("batch_from") or getattr(hit, "batch_from", None))
            bt = _as_date(meta.get("batch_to") or getattr(hit, "batch_to", None))
            if bf is None and bt is None:
                kept.append(hit)
                continue
            if bf is not None and as_of < bf:
                dropped += 1
                continue
            if bt is not None and as_of > bt:
                dropped += 1
                continue
            # 有生效批次时：参数起始不得晚于生效日太离谱——已用 as_of 覆盖
            if effective is not None and bf is not None and bf > effective.effective_date:
                # 未来批次相对当前生效批次 → 剔除
                if bf > as_of:
                    dropped += 1
                    continue
            kept.append(hit)
        return kept, dropped


def _as_date(value: Any) -> dt.date | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None
