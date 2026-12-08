"""AUTO-8 / FR-15 效力链仲裁单元测试。"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import AuthorityRank
from vnokh.domain.models import AuthorityMember
from vnokh.services.authority import (
    AuthorityArbiter,
    group_by_family,
    resolve_all,
)


def member(
    member_id: str,
    rank: AuthorityRank,
    *,
    family: str = "fam-1",
    domain: str = "general",
    stricter: bool = False,
    value: str | None = None,
    doc_id: str | None = None,
) -> AuthorityMember:
    return AuthorityMember(
        member_id=member_id,
        family_id=family,
        doc_id=doc_id or f"doc-{member_id}",
        version=1,
        authority_rank=rank,
        topic_key="torque-pdu",
        domain=domain,
        stricter=stricter,
        value=value,
    )


@pytest.fixture
def arbiter() -> AuthorityArbiter:
    return AuthorityArbiter()


# ---------- 规则 A：层级优先 ----------
def test_rule_a_higher_rank_wins(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-law", AuthorityRank.LAW),
        member("m-manual", AuthorityRank.OEM_REPAIR_MANUAL),
        member("m-exp", AuthorityRank.EXPERIENCE),
    ])
    assert decision is not None
    assert decision.rule == "A"
    assert decision.winner is not None
    assert decision.winner.member_id == "m-law"
    assert len(decision.overridden) == 2
    assert decision.conflict is False


def test_rule_a_statement_mentions_overridden_sources(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-law", AuthorityRank.LAW),
        member("m-manual", AuthorityRank.OEM_REPAIR_MANUAL),
    ])
    assert decision is not None
    assert "以" in decision.statement and "为准" in decision.statement
    assert "厂家维修手册" in decision.statement


def test_single_member_is_accepted_directly(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([member("m-only", AuthorityRank.TSB)])
    assert decision is not None
    assert decision.winner is not None
    assert decision.winner.member_id == "m-only"
    assert decision.overridden == ()


# ---------- 规则 B：更严优先 ----------
def test_rule_b_stricter_wins_at_same_rank(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-loose", AuthorityRank.ENTERPRISE_STD, stricter=False, value="10"),
        member("m-tight", AuthorityRank.ENTERPRISE_STD, stricter=True, value="5"),
    ])
    assert decision is not None
    assert decision.rule == "B"
    assert decision.winner is not None
    assert decision.winner.member_id == "m-tight"
    assert "从严" in decision.statement or "更严" in decision.statement


# ---------- 规则 C：OEM 专属领域优先 ----------
def test_rule_c_oem_exclusive_domain_wins(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-oem", AuthorityRank.OEM_REPAIR_MANUAL, domain="torque"),
        member("m-other", AuthorityRank.OEM_REPAIR_MANUAL, domain="general"),
    ])
    assert decision is not None
    assert decision.rule == "C"
    assert decision.winner is not None
    assert decision.winner.member_id == "m-oem"
    assert "OEM 专属领域" in decision.statement


# ---------- 规则 D：同层矛盾并列 + 工单 ----------
def test_rule_d_conflict_is_presented_in_parallel(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-a", AuthorityRank.OEM_REPAIR_MANUAL, value="25 N·m"),
        member("m-b", AuthorityRank.OEM_REPAIR_MANUAL, value="30 N·m"),
    ])
    assert decision is not None
    assert decision.rule == "D"
    assert decision.winner is None
    assert decision.conflict is True
    assert decision.needs_ticket is True
    assert len(decision.overridden) == 2
    assert "并列呈现" in decision.statement


def test_conflict_ticket_has_sla_and_dual_confirmation(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-a", AuthorityRank.OEM_REPAIR_MANUAL, value="25"),
        member("m-b", AuthorityRank.OEM_REPAIR_MANUAL, value="30"),
    ])
    assert decision is not None
    ticket = arbiter.build_conflict_ticket(decision)
    assert ticket["type"] == "authority_conflict"
    assert ticket["sla_days"] == 5
    assert ticket["requires_dual_confirmation"] is True
    assert len(ticket["members"]) == 2


# ---------- O-5 决议：安全措施取高 rank ----------
def test_safety_measure_takes_highest_rank(arbiter: AuthorityArbiter) -> None:
    decision = arbiter.resolve([
        member("m-safety-low", AuthorityRank.EXPERIENCE, domain="safety_measure", value="注意"),
        member("m-safety-high", AuthorityRank.LAW, domain="safety_measure", value="强制"),
    ])
    assert decision is not None
    assert decision.winner is not None
    assert decision.winner.authority_rank is AuthorityRank.LAW
    assert decision.safety_first is True


def test_oem_exclusive_does_not_override_safety_at_same_rank(arbiter: AuthorityArbiter) -> None:
    """O-5：安全措施取高 rank，OEM 专属领域取厂家 —— 安全优先。"""
    decision = arbiter.resolve([
        member("m-oem-torque", AuthorityRank.OEM_REPAIR_MANUAL, domain="torque", value="25"),
        member("m-safety", AuthorityRank.OEM_REPAIR_MANUAL, domain="safety_measure",
               stricter=True, value="必须断电"),
    ])
    assert decision is not None
    assert decision.safety_first is True
    assert decision.winner is not None
    assert decision.winner.domain == "safety_measure"


# ---------- 同族归并 ----------
def test_group_by_family() -> None:
    members = [
        member("m1", AuthorityRank.LAW, family="fam-a"),
        member("m2", AuthorityRank.TSB, family="fam-a"),
        member("m3", AuthorityRank.TSB, family="fam-b"),
    ]
    grouped = group_by_family(members)
    assert set(grouped) == {"fam-a", "fam-b"}
    assert len(grouped["fam-a"]) == 2


def test_resolve_all_resolves_each_family() -> None:
    members = [
        member("m1", AuthorityRank.LAW, family="fam-a"),
        member("m2", AuthorityRank.EXPERIENCE, family="fam-a"),
        member("m3", AuthorityRank.TSB, family="fam-b"),
    ]
    decisions = resolve_all(members)
    assert set(decisions) == {"fam-a", "fam-b"}
    assert decisions["fam-a"].winner is not None
    assert decisions["fam-a"].winner.member_id == "m1"


def test_resolve_empty_returns_none(arbiter: AuthorityArbiter) -> None:
    assert arbiter.resolve([]) is None


# ---------- 效力声明完备性（NFR-3：100%） ----------
def test_every_decision_produces_non_empty_statement(arbiter: AuthorityArbiter) -> None:
    cases = [
        [member("a", AuthorityRank.LAW)],
        [member("a", AuthorityRank.LAW), member("b", AuthorityRank.TSB)],
        [member("a", AuthorityRank.ENTERPRISE_STD, stricter=True),
         member("b", AuthorityRank.ENTERPRISE_STD)],
        [member("a", AuthorityRank.OEM_REPAIR_MANUAL, domain="torque"),
         member("b", AuthorityRank.OEM_REPAIR_MANUAL, domain="general")],
        [member("a", AuthorityRank.OEM_REPAIR_MANUAL, value="1"),
         member("b", AuthorityRank.OEM_REPAIR_MANUAL, value="2")],
    ]
    for case in cases:
        decision = arbiter.resolve(case)
        assert decision is not None
        assert decision.statement.strip()
        assert decision.statement.endswith("。")
