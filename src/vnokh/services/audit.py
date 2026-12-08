"""审计服务 —— SEC-8 必记字段的统一落笔入口。

**为什么需要这一层**：SEC-8 的必记字段有 14 项，其中 3 项
（对齐操作 / 图谱变更 / 效力裁决）来自**非问答路径** —— 对齐审核、
建图写入、效力仲裁。如果每个调用点各自拼 :class:`AuditRecord`，
字段口径必然漂移（有的写 ``action``、有的不写；有的填 ``query``、有的留空）。

本服务把"语义 → 字段"的映射收敛到一处：

    10|| 语义 | category | 关键字段 |
|---|---|---|
| 问答 | ``query`` | query / answer / intent / hit_docs / hit_paths / edge_types / permission_decisions / redactions / danger_hit / cost_cny |
| 对齐操作 | ``alignment`` | action（register/dual_confirm/rollback/reject）+ target（alignment_id）+ details（候选集/审核人/置信度） |
| 图谱变更 | ``graph_change`` | action（ingest/rebuild/invalidate/upsert）+ target（doc_id）+ details（节点数/边数/边 id/失效边 id） |
| 效力裁决 | ``authority`` | action（resolve）+ target（authority_family）+ details（规则/采纳者/被覆盖者/是否冲突） |
| 脱敏 | ``redaction`` | action（redact）+ target（字段名）+ details（类型/数量） |
| 导出审批 | ``export`` | action（request/approve/reject/consume）+ target（export_id） |

**只读保证**：本服务只调 ``store.append()`` —— 审计记录一旦写入不可改。
删除只有两条显式通道：``purge_user``（个保法可删除）与 ``purge_expired``
（保留期到期）。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

from vnokh.domain.audit import AUDIT_RETENTION_DAYS, AuditCategory, AuditRecord


class AuditService:
    """审计落笔服务（SEC-8）。"""

    def __init__(self, log, *, clock=None) -> None:
        """
        Parameters
        ----------
        log:
            ``AuditLog`` 实例（持有内存态 + 可选的持久化后端）。
        clock:
            时间源（默认 ``now(UTC)``）；测试可注入固定时钟。
        """
        self._log = log
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))

    # ---------- 通用 ----------
    def _emit(self, record: AuditRecord) -> AuditRecord:
        self._log.record(record)
        return record

    def _base(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        category: str,
        action: str = "",
        target: str = "",
        query: str = "",
        answer: str = "",
        intent: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditRecord:
        return AuditRecord(
            trace_id=trace_id,
            timestamp=self._clock(),
            user_id=user_id,
            role=role,
            ip=ip,
            query=query,
            answer=answer,
            intent=intent,
            category=category,
            action=action,
            target=target,
            details=dict(details or {}),
        )

    # ---------- 问答 ----------
    def record_query(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        query: str,
        answer: str,
        intent: str | None = None,
        hit_docs: Sequence[str] = (),
        hit_paths: Sequence[Sequence[str]] = (),
        edge_types: Sequence[str] = (),
        permission_decisions: Sequence[str] = (),
        redactions: Sequence[str] = (),
        danger_hit: bool = False,
        cost_cny: float = 0.0,
        degraded: bool = False,
        degrade_reason: str | None = None,
    ) -> AuditRecord:
        """记录一次问答（SEC-8 问答类必记字段）。"""
        return self._emit(
            AuditRecord(
                trace_id=trace_id,
                timestamp=self._clock(),
                user_id=user_id,
                role=role,
                ip=ip,
                query=query,
                answer=answer,
                intent=intent,
                hit_docs=tuple(hit_docs),
                hit_paths=tuple(tuple(p) for p in hit_paths),
                edge_types=tuple(edge_types),
                permission_decisions=tuple(permission_decisions),
                redactions=tuple(redactions),
                danger_hit=danger_hit,
                cost_cny=cost_cny,
                degraded=degraded,
                degrade_reason=degrade_reason,
                category=AuditCategory.QUERY,
            )
        )

    # ---------- 对齐操作 ----------
    def record_alignment(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        action: str,
        alignment_id: str,
        mention: str = "",
        target_node_id: str = "",
        confidence: float = 0.0,
        status: str = "",
        high_risk: bool = False,
        candidate_set: Sequence[str] = (),
        reviewers: Sequence[str] = (),
    ) -> AuditRecord:
        """记录一次对齐操作（登记 / 双人确认 / 回滚 / 驳回）。"""
        return self._emit(
            self._base(
                trace_id=trace_id,
                user_id=user_id,
                role=role,
                ip=ip,
                category=AuditCategory.ALIGNMENT,
                action=action,
                target=alignment_id,
                query=mention,
                details={
                    "mention": mention,
                    "target_node_id": target_node_id,
                    "confidence": confidence,
                    "status": status,
                    "high_risk": high_risk,
                    "candidate_set": list(candidate_set),
                    "reviewers": list(reviewers),
                },
            )
        )

    # ---------- 图谱变更 ----------
    def record_graph_change(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        action: str,
        doc_id: str,
        version: int = 1,
        node_count: int = 0,
        edge_count: int = 0,
        node_ids: Sequence[str] = (),
        edge_ids: Sequence[str] = (),
        invalidated_edge_ids: Sequence[str] = (),
        anchoring_rate: float | None = None,
        extra: dict[str, Any] | None = None,
    ) -> AuditRecord:
        """记录一次图谱变更（入库 / 增量重建 / 边失效）。"""
        details: dict[str, Any] = {
            "doc_id": doc_id,
            "version": version,
            "node_count": node_count,
            "edge_count": edge_count,
            "node_ids": list(node_ids),
            "edge_ids": list(edge_ids),
            "invalidated_edge_ids": list(invalidated_edge_ids),
        }
        if anchoring_rate is not None:
            details["anchoring_rate"] = anchoring_rate
        if extra:
            details.update(extra)
        return self._emit(
            self._base(
                trace_id=trace_id,
                user_id=user_id,
                role=role,
                ip=ip,
                category=AuditCategory.GRAPH_CHANGE,
                action=action,
                target=doc_id,
                details=details,
            )
        )

    # ---------- 效力裁决 ----------
    def record_authority(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        action: str,
        authority_family: str,
        rule: str = "",
        winner: str = "",
        overridden: Sequence[str] = (),
        conflict: bool = False,
        statement: str = "",
        needs_ticket: bool = False,
        safety_first: bool = False,
    ) -> AuditRecord:
        """记录一次效力链裁决。"""
        return self._emit(
            self._base(
                trace_id=trace_id,
                user_id=user_id,
                role=role,
                ip=ip,
                category=AuditCategory.AUTHORITY,
                action=action,
                target=authority_family,
                details={
                    "rule": rule,
                    "winner": winner,
                    "overridden": list(overridden),
                    "conflict": conflict,
                    "statement": statement,
                    "needs_ticket": needs_ticket,
                    "safety_first": safety_first,
                },
            )
        )

    # ---------- 脱敏 ----------
    def record_redaction(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        action: str = "redact",
        field: str = "",
        kind: str = "",
        count: int = 0,
        detail: str = "",
    ) -> AuditRecord:
        """记录一次脱敏动作（SEC-3）。"""
        return self._emit(
            self._base(
                trace_id=trace_id,
                user_id=user_id,
                role=role,
                ip=ip,
                category=AuditCategory.REDACTION,
                action=action,
                target=field,
                details={"kind": kind, "count": count, "detail": detail},
            )
        )

    # ---------- 导出审批（VA-18） ----------
    def record_export(
        self,
        *,
        trace_id: str,
        user_id: str,
        role: str,
        ip: str,
        action: str,
        export_id: str,
        sec_level: int = 0,
        status: str = "",
        requester_id: str = "",
        approver_id: str = "",
        note: str = "",
    ) -> AuditRecord:
        """记录一次导出审批动作（申请 / 批准 / 驳回 / 取载荷）。"""
        return self._emit(
            self._base(
                trace_id=trace_id,
                user_id=user_id,
                role=role,
                ip=ip,
                category=AuditCategory.EXPORT,
                action=action,
                target=export_id,
                details={
                    "sec_level": sec_level,
                    "status": status,
                    "requester_id": requester_id,
                    "approver_id": approver_id,
                    "note": note,
                },
            )
        )

    # ---------- 读取 / 合规 ----------
    def query(self, **kwargs: Any) -> list[AuditRecord]:
        """按条件查询审计记录。"""
        return self._log.query(**kwargs)

    def export_jsonl(self, **kwargs: Any) -> str:
        """导出 JSONL。"""
        if kwargs:
            records = self.query(**kwargs)
            return "\n".join(r.to_json() for r in records)
        return self._log.export_jsonl()

    def purge_user(self, user_id: str) -> int:
        """个保法可删除：整用户删除。"""
        return self._log.purge_user(user_id)

    def purge_expired(self, *, retention_days: int = AUDIT_RETENTION_DAYS) -> int:
        """保留期到期清理（SEC-8：180 天）。"""
        return self._log.purge_expired(retention_days=retention_days)

    def count(self) -> int:
        return len(self._log)

    @property
    def persistent(self) -> bool:
        """是否已接独立存储（SEC-8 合规前提）。"""
        return bool(getattr(self._log, "persistent", False))


__all__ = ["AuditService"]
