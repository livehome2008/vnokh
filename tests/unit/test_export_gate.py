"""VA-18 / 第 12 章：L2/L3 导出审批。"""

from __future__ import annotations

import pytest

from vnokh.services.export_gate import ExportDecision, ExportGate, ExportStatus


@pytest.fixture
def gate() -> ExportGate:
    return ExportGate()


def test_l1_export_auto_approved(gate: ExportGate) -> None:
    item = gate.request(
        requester_id="tech_1",
        requester_role="tech_4s",
        sec_level=1,
        answer="扭矩 120 N·m",
        copy_footer="\n— 适用构型：星河-X5",
    )
    assert item.status is ExportStatus.APPROVED
    assert not gate.needs_approval(1)
    consumed = gate.consume(item.export_id, requester_id="tech_1")
    assert consumed.status is ExportStatus.CONSUMED
    assert "120 N·m" in consumed.payload
    assert "适用构型" in consumed.payload


def test_l2_requires_dual_approval(gate: ExportGate) -> None:
    item = gate.request(
        requester_id="aftersales_1",
        requester_role="aftersales_engineer",
        sec_level=2,
        answer="受限维修方案",
    )
    assert item.status is ExportStatus.PENDING
    assert gate.needs_approval(2)

    with pytest.raises(PermissionError):
        gate.decide(
            item.export_id,
            approver_id="aftersales_1",
            decision=ExportDecision.APPROVE,
        )

    with pytest.raises(PermissionError):
        gate.consume(item.export_id, requester_id="aftersales_1")

    decided = gate.decide(
        item.export_id,
        approver_id="kgadmin_1",
        decision=ExportDecision.APPROVE,
        note="可以外发",
    )
    assert decided.status is ExportStatus.APPROVED
    assert decided.approver_id == "kgadmin_1"

    payload = gate.consume(item.export_id, requester_id="aftersales_1")
    assert payload.status is ExportStatus.CONSUMED
    assert payload.payload == "受限维修方案"


def test_reject_blocks_consume(gate: ExportGate) -> None:
    item = gate.request(
        requester_id="tech_1",
        requester_role="tech_4s",
        sec_level=3,
        answer="机密内容",
    )
    gate.decide(
        item.export_id,
        approver_id="kgadmin_1",
        decision=ExportDecision.REJECT,
        note="不可外发",
    )
    with pytest.raises(PermissionError):
        gate.consume(item.export_id, requester_id="tech_1")


def test_queue_lists_pending(gate: ExportGate) -> None:
    gate.request(
        requester_id="a",
        requester_role="r",
        sec_level=2,
        answer="one",
    )
    gate.request(
        requester_id="b",
        requester_role="r",
        sec_level=0,
        answer="two",
    )
    pending = gate.list(status=ExportStatus.PENDING)
    assert len(pending) == 1
    assert gate.count(status=ExportStatus.PENDING) == 1
