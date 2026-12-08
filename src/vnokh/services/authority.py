"""AUTO-8 / FR-15 效力链仲裁器。

四条仲裁规则（PRD 6.12）：
- 规则 A 层级优先：``authority_rank`` 小者为准，并呈现被覆盖方数值与理由。
- 规则 B 更严优先：同族中更严要求优先，并说明从严执行。
- 规则 C OEM 专属优先：涉及 OEM 专属领域（拆装/件号/工具/DTC 释义）采信厂家；安全措施仍取高 rank。
- 规则 D 同层同 rank 矛盾：并列呈现不取舍 + 生成冲突工单。

对应 O-5 决议：安全措施取高 rank，OEM 专属领域取厂家。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from vnokh.domain.enums import OEM_EXCLUSIVE_DOMAINS, AuthorityRank
from vnokh.domain.models import AuthorityMember


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    """仲裁结果。"""

    #: 采纳的成员（规则 D 冲突时为 None）
    winner: AuthorityMember | None
    #: 被覆盖/并列的成员
    overridden: tuple[AuthorityMember, ...]
    #: 是否存在未裁决冲突（规则 D）
    conflict: bool
    #: 适用规则：A / B / C / D
    rule: str
    #: 出口效力声明（AUTO-8 出口硬校验要求必须存在）
    statement: str
    #: 需要生成冲突工单
    needs_ticket: bool = False
    #: 涉及安全措施时是否取更高 rank
    safety_first: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


#: 安全措施相关领域 —— 这些领域一律取高 rank（更严），无论 OEM 规则。
SAFETY_CRITICAL_DOMAINS: frozenset[str] = frozenset(
    {"safety_measure", "high_voltage", "airbag", "srs", "brake", "fuel_system", "warning"}
)


class AuthorityArbiter:
    """同题族效力仲裁。"""

    def resolve(self, members: list[AuthorityMember]) -> AuthorityDecision | None:
        """对同一 ``authority_family`` 的成员集合做仲裁。"""
        if not members:
            return None
        if len(members) == 1:
            only = members[0]
            return AuthorityDecision(
                winner=only,
                overridden=(),
                conflict=False,
                rule="A",
                statement=self._statement(only, ()),
                notes=("单一权威来源，直接采信。",),
            )

        # 规则 A：层级优先
        min_rank = min(m.authority_rank for m in members)
        top = [m for m in members if m.authority_rank == min_rank]

        if len(top) > 1:
            # 同层：先看安全措施（取更严 / 更高 rank 者）
            safety = [m for m in top if m.domain in SAFETY_CRITICAL_DOMAINS]
            if safety:
                return self._resolve_safety(top, safety)

            # 规则 C：OEM 专属领域优先
            oem = [m for m in top if m.domain in OEM_EXCLUSIVE_DOMAINS]
            if oem and len(oem) != len(top):
                winner = oem[0]
                overridden = tuple(m for m in members if m is not winner)
                return AuthorityDecision(
                    winner=winner,
                    overridden=overridden,
                    conflict=False,
                    rule="C",
                    statement=self._statement(winner, overridden, rule="C"),
                    notes=("OEM 专属领域（拆装/件号/专用工具/DTC 释义）采信厂家。",),
                )

            # 规则 B：更严优先
            stricter = [m for m in top if m.stricter]
            if stricter and len(stricter) == 1:
                winner = stricter[0]
                overridden = tuple(m for m in members if m is not winner)
                return AuthorityDecision(
                    winner=winner,
                    overridden=overridden,
                    conflict=False,
                    rule="B",
                    statement=self._statement(winner, overridden, rule="B", safety=True),
                    safety_first=True,
                    notes=("存在更严要求，从严执行。",),
                )

            # 规则 D：同层同 rank 矛盾 —— 并列呈现不取舍
            values = {m.value for m in top}
            if len(values) > 1:
                return AuthorityDecision(
                    winner=None,
                    overridden=tuple(top),
                    conflict=True,
                    rule="D",
                    statement=self._conflict_statement(top),
                    needs_ticket=True,
                    notes=("同层同 rank 结论矛盾，已并列呈现并生成冲突工单（5 工作日）。",),
                )
            # 同层同值：取任一
            winner = top[0]
            overridden = tuple(m for m in members if m is not winner)
            return AuthorityDecision(
                winner=winner,
                overridden=overridden,
                conflict=False,
                rule="A",
                statement=self._statement(winner, overridden),
            )

        # 唯一最高 rank —— 规则 A
        winner = top[0]
        overridden = tuple(m for m in members if m is not winner)
        safety_involved = any(m.domain in SAFETY_CRITICAL_DOMAINS for m in members)
        return AuthorityDecision(
            winner=winner,
            overridden=overridden,
            conflict=False,
            rule="A",
            statement=self._statement(winner, overridden, safety=safety_involved),
            safety_first=safety_involved,
            notes=(f"按 authority_rank 取最高权威（{winner.authority_rank.label}）。",),
        )

    def _resolve_safety(self, top: list[AuthorityMember], safety: list[AuthorityMember]) -> AuthorityDecision:
        """安全措施取更高 rank（O-5 决议）；同 rank 时从严。"""
        strictest = [m for m in safety if m.stricter]
        pool = strictest or safety
        winner = pool[0]
        overridden = tuple(m for m in top if m is not winner)
        return AuthorityDecision(
            winner=winner,
            overridden=overridden,
            conflict=False,
            rule="B",
            statement=self._statement(winner, overridden, rule="B", safety=True),
            safety_first=True,
            notes=("涉及安全措施，取更高 rank / 从严执行。",),
        )

    @staticmethod
    def _statement(
        winner: AuthorityMember,
        overridden: tuple[AuthorityMember, ...],
        rule: str = "A",
        safety: bool = False,
    ) -> str:
        """生成出口效力声明（AUTO-8 要求 100% 完备）。"""
        base = f"本答案依据 {winner.authority_rank.label} 文件（{winner.doc_id} v{winner.version}）"
        if overridden:
            names = "、".join(f"{m.authority_rank.label}（{m.doc_id}）" for m in overridden)
            base += f"；{names} 见注；如有冲突以 {winner.authority_rank.label} 为准"
        else:
            base += "；该结论在本题族内无冲突来源"
        if rule == "C":
            base += "（OEM 专属领域采信厂家）"
        if rule == "B":
            base += "（从严执行）"
        if safety:
            base += "（安全措施从严执行）"
        return base + "。"

    @staticmethod
    def _statement_stricter(
        winner: AuthorityMember,
        overridden: tuple[AuthorityMember, ...],
    ) -> str:
        return AuthorityArbiter._statement(winner, overridden, rule="B")

    @staticmethod
    def _conflict_statement(members: list[AuthorityMember]) -> str:
        parts = "、".join(f"{m.authority_rank.label}（{m.doc_id}）结论：{m.value or '（见原文）'}" for m in members)
        return (
            f"本答案存在同层级效力冲突，已并列呈现不取舍：{parts}；"
            "已生成冲突工单，5 个工作日内裁决。"
        )

    def build_conflict_ticket(self, decision: AuthorityDecision) -> dict[str, object]:
        """冲突工单（PRD 6.12 / API-7）。"""
        return {
            "type": "authority_conflict",
            "rule": decision.rule,
            "members": [
                {
                    "member_id": m.member_id,
                    "doc_id": m.doc_id,
                    "version": m.version,
                    "authority_rank": int(m.authority_rank),
                    "topic_key": m.topic_key,
                    "domain": m.domain,
                    "value": m.value,
                }
                for m in decision.overridden
            ],
            "sla_days": 5,
            "requires_dual_confirmation": True,
        }


def group_by_family(members: list[AuthorityMember]) -> dict[str, list[AuthorityMember]]:
    """按 ``authority_family`` 归并同题族（AUTO-8 第一步）。"""
    grouped: dict[str, list[AuthorityMember]] = {}
    for member in members:
        grouped.setdefault(member.family_id, []).append(member)
    return grouped


def resolve_all(members: list[AuthorityMember]) -> dict[str, AuthorityDecision]:
    """对所有同题族分别仲裁。"""
    return {
        family_id: decision
        for family_id, group in group_by_family(members).items()
        if (decision := AuthorityArbiter().resolve(group)) is not None
    }


#: 供出口网关使用的权威等级排序辅助
def rank_order(rank: AuthorityRank) -> int:
    return int(rank)
