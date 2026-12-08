"""FR-5.4 / G-RAG-4 实体对齐与消歧单元测试。"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import AlignmentStatus, NodeType
from vnokh.domain.models import GraphNode
from vnokh.services.alignment import (
    AlignmentCandidate,
    EntityAlignmentService,
)


@pytest.fixture
def service() -> EntityAlignmentService:
    svc = EntityAlignmentService()
    svc.register_node(
        GraphNode(
            node_id="n-pdu",
            node_type=NodeType.PART,
            name="高压配电盒 PDU",
            props={"part_no": "P-30021"},
        )
    )
    svc.register_node(GraphNode(node_id="n-batt", node_type=NodeType.PART, name="动力电池包"))
    svc.register_node(GraphNode(node_id="n-brake", node_type=NodeType.SYMPTOM, name="制动异响"))
    svc.register_node(GraphNode(node_id="n-filter", node_type=NodeType.PART, name="空调滤芯"))
    return svc


def cand(node_id: str, score: float, name: str = "") -> AlignmentCandidate:
    return AlignmentCandidate(node_id=node_id, node_name=name, score=score)


# ---------- 自动确认 ----------
def test_high_confidence_auto_confirms(service: EntityAlignmentService) -> None:
    outcome = service.align("滤芯", [cand("n-filter", 0.96)])
    assert outcome.status is AlignmentStatus.AUTO_CONFIRMED
    assert outcome.is_confirmed is True
    assert outcome.target_node_id == "n-filter"


def test_low_confidence_forces_manual_review(service: EntityAlignmentService) -> None:
    outcome = service.align("滤芯", [cand("n-filter", 0.85)])
    assert outcome.status is AlignmentStatus.PENDING_REVIEW
    assert outcome.is_confirmed is False
    assert "强制人工" in outcome.reason


def test_exactly_at_threshold_auto_confirms(service: EntityAlignmentService) -> None:
    outcome = service.align("滤芯", [cand("n-filter", 0.90)])
    assert outcome.status is AlignmentStatus.AUTO_CONFIRMED


def test_no_candidates_is_rejected(service: EntityAlignmentService) -> None:
    outcome = service.align("不明零件", [])
    assert outcome.status is AlignmentStatus.REJECTED
    assert outcome.target_node_id is None


# ---------- 高风险实体双人确认（G-RAG-4） ----------
def test_part_number_entity_requires_dual_confirmation(service: EntityAlignmentService) -> None:
    outcome = service.align("件号 P12345", [cand("n-pdu", 0.99)])
    assert outcome.high_risk is True
    assert outcome.status is AlignmentStatus.PENDING_REVIEW
    assert "双人确认" in outcome.reason


def test_safety_part_requires_dual_confirmation(service: EntityAlignmentService) -> None:
    outcome = service.align("高压配电盒", [cand("n-pdu", 0.99)])
    assert outcome.high_risk is True
    assert outcome.status is AlignmentStatus.PENDING_REVIEW


def test_low_risk_entity_auto_confirms(service: EntityAlignmentService) -> None:
    outcome = service.align("制动异响", [cand("n-brake", 0.97)])
    assert outcome.high_risk is False
    assert outcome.status is AlignmentStatus.AUTO_CONFIRMED


# ---------- 构型强约束（TA-64） ----------
def test_variant_mismatch_forces_manual(service: EntityAlignmentService) -> None:
    svc = EntityAlignmentService()
    svc.register_node(
        GraphNode(node_id="n-pdu-2023", node_type=NodeType.PART, name="高压配电盒 PDU",
                  props={"variant_id": "星河-X5-2023-旗舰-纯电-中国"})
    )
    outcome = svc.align(
        "高压配电盒",
        [cand("n-pdu-2023", 0.99)],
        context_variant_id="星河-X5-2022-旗舰-纯电-中国",
    )
    assert outcome.status is AlignmentStatus.PENDING_REVIEW
    assert "构型" in outcome.reason


# ---------- 双人确认流程 ----------
def test_dual_confirm_requires_two_different_reviewers(service: EntityAlignmentService) -> None:
    outcome = service.align("件号 P12345", [cand("n-pdu", 0.99)])
    record = service.record(outcome, "al-001")
    assert record.status is AlignmentStatus.PENDING_REVIEW

    with pytest.raises(ValueError, match="两名不同的审核人"):
        service.dual_confirm("al-001", "reviewer-a", "reviewer-a")

    updated = service.dual_confirm("al-001", "reviewer-a", "reviewer-b")
    assert updated.status is AlignmentStatus.DUAL_CONFIRMED
    assert updated.reviewer_1 == "reviewer-a"
    assert updated.reviewer_2 == "reviewer-b"


def test_pending_review_queue(service: EntityAlignmentService) -> None:
    outcome = service.align("件号 P12345", [cand("n-pdu", 0.99)])
    service.record(outcome, "al-001")
    pending = service.pending_reviews()
    assert len(pending) == 1
    assert pending[0].alignment_id == "al-001"


# ---------- 回滚 ----------
def test_rollback_marks_record_rejected(service: EntityAlignmentService) -> None:
    outcome = service.align("件号 P12345", [cand("n-pdu", 0.99)])
    service.record(outcome, "al-001")
    service.dual_confirm("al-001", "r1", "r2")
    service.rollback("al-001")
    record = service.get_record("al-001")
    assert record is not None
    assert record.status is AlignmentStatus.REJECTED
    assert record.rolled_back is True


def test_rollback_unknown_record_returns_empty(service: EntityAlignmentService) -> None:
    assert service.rollback("nope") == []


# ---------- 候选排序 ----------
def test_candidates_are_sorted_by_score(service: EntityAlignmentService) -> None:
    outcome = service.align("大电瓶盒", [cand("n-filter", 0.93), cand("n-batt", 0.88)])
    assert outcome.candidates[0].node_id == "n-filter"
    assert outcome.target_node_id == "n-filter"


def test_candidate_set_is_recorded(service: EntityAlignmentService) -> None:
    outcome = service.align("大电瓶盒", [cand("n-batt", 0.93), cand("n-pdu", 0.88)])
    record = service.record(outcome, "al-002")
    assert set(record.candidate_set) == {"n-batt", "n-pdu"}
