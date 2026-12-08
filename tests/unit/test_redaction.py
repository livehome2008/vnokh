"""SEC-3 出口脱敏 / 不可见水印 / 复制尾注。"""

from __future__ import annotations

import datetime as dt

from vnokh.domain.enums import SecLevel
from vnokh.services.redaction import (
    OutputRedactor,
    WatermarkInfo,
    WatermarkStamper,
    build_copy_footer,
)

VIN_A = "LSVAU2180N2123456"
VIN_B = "LSVAU2180N2123457"
PHONE = "13800138000"
ID_CARD = "11010119900307123X"
PLATE_A = "京A12345"
PLATE_B = "粤BD12345"


def test_redact_masks_every_identifier() -> None:
    text = (
        f"车主 VIN {VIN_A} 与另一台 {VIN_B}，"
        f"手机 {PHONE}，身份证 {ID_CARD}，车牌 {PLATE_A} 与 {PLATE_B}"
    )
    result = OutputRedactor().redact(text)
    assert VIN_A not in result.text
    assert VIN_B not in result.text
    assert PHONE not in result.text
    assert ID_CARD not in result.text
    assert PLATE_A not in result.text
    assert PLATE_B not in result.text
    assert result.text.count("[VIN已脱敏]") == 2
    assert "[手机号已脱敏]" in result.text
    assert "[身份证已脱敏]" in result.text
    assert result.text.count("[车牌已脱敏]") == 2
    assert result.kinds == ("id_card", "vin", "plate", "phone")
    assert result.count == 6
    assert result.detail == {"id_card": 1, "vin": 2, "plate": 2, "phone": 1}


def test_redact_is_idempotent() -> None:
    redactor = OutputRedactor()
    once = redactor.redact(f"联系 {PHONE}，车架 {VIN_A}")
    twice = redactor.redact(once.text)
    assert twice.text == once.text
    assert twice.count == 0


def test_redact_answer_covers_quotes() -> None:
    answer, quotes, result = OutputRedactor().redact_answer(
        f"请核对 {VIN_A}",
        [f"原文含手机 {PHONE}", "无敏感信息"],
    )
    assert VIN_A not in answer
    assert PHONE not in quotes[0]
    assert quotes[1] == "无敏感信息"
    assert set(result.kinds) == {"vin", "phone"}


def test_redact_empty_text() -> None:
    result = OutputRedactor().redact("")
    assert result.text == ""
    assert result.redacted is False


def test_watermark_roundtrip_and_level_gate() -> None:
    stamper = WatermarkStamper()
    assert stamper.needs_watermark(int(SecLevel.L2_RESTRICTED))
    assert stamper.needs_watermark(int(SecLevel.L3_SECRET))
    assert not stamper.needs_watermark(int(SecLevel.L0_PUBLIC))
    assert not stamper.needs_watermark(int(SecLevel.L1_INTERNAL))

    info = WatermarkInfo(
        user_id="kgadmin_1",
        timestamp=dt.datetime(2026, 12, 7, 19, 30, tzinfo=dt.UTC),
        trace_id="trace-9",
    )
    stamped = stamper.stamp("紧固扭矩 120 N·m。", info)
    assert "紧固扭矩 120 N·m。" in stamped
    assert stamped != "紧固扭矩 120 N·m。"
    # 肉眼不可见：去掉零宽字符后正文不变
    visible = stamped.replace("\u200b", "").replace("\u200c", "")
    assert visible == "紧固扭矩 120 N·m。"
    assert WatermarkStamper.extract(stamped) == "kgadmin_1|20261207193000|trace-9"


def test_watermark_empty_text_unchanged() -> None:
    info = WatermarkInfo(user_id="u", timestamp=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    assert WatermarkStamper().stamp("", info) == ""
    assert WatermarkStamper.extract("") == ""


def test_copy_footer_joins_context() -> None:
    footer = build_copy_footer(
        variant_text="星河-X5-2022-旗舰版-纯电-CN",
        authority_statement="以维修手册为准",
        disclaimer="不构成维修工单",
    )
    assert footer.startswith("\n— ")
    assert "适用构型：星河-X5-2022-旗舰版-纯电-CN" in footer
    assert "依据效力：以维修手册为准" in footer
    assert "声明：不构成维修工单" in footer


def test_copy_footer_empty_when_nothing_to_carry() -> None:
    assert build_copy_footer() == ""
