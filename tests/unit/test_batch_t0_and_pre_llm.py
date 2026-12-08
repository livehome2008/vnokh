"""FR-16 T+0 过滤 + SEC-4 入模前脱敏。"""

from __future__ import annotations

import datetime as dt

from vnokh.domain.models import RetrievalHit, Variant, VariantBatch
from vnokh.services.batch import VariantBatchEngine
from vnokh.services.redaction import OutputRedactor


def _hit(uid: str, **meta) -> RetrievalHit:
    return RetrievalHit(
        chunk_uid=uid,
        doc_id="D1",
        version=1,
        score=1.0,
        source="vector",
        text="x",
        metadata=meta,
    )


def test_t0_drops_out_of_range_hits() -> None:
    engine = VariantBatchEngine()
    vid = "星河-X5-2022-旗舰版-纯电-CN"
    engine.register_batch(
        VariantBatch(
            batch_id="b1",
            variant_id=vid,
            change_type="facelift",
            effective_date=dt.date(2022, 1, 1),
        )
    )
    variant = Variant(
        brand="星河",
        model="X5",
        model_year=2022,
        variant="旗舰版",
        powertrain="纯电",
        market="CN",
    )
    hits = [
        _hit("keep", batch_from="2022-01-01", batch_to="2025-12-31"),
        _hit("old", batch_from="2018-01-01", batch_to="2019-12-31"),
        _hit("generic"),
    ]
    kept, dropped = engine.filter_hits_t0(hits, variant, as_of=dt.date(2023, 6, 1))
    assert dropped == 1
    assert [h.chunk_uid for h in kept] == ["keep", "generic"]


def test_pre_llm_redacts_vin_in_context() -> None:
    redactor = OutputRedactor()
    vin = "LFV2A2BXXN3400123"
    result = redactor.redact(f"车辆 VIN {vin} 召回说明")
    assert vin not in result.text
    assert "vin" in result.kinds
