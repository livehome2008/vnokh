"""SEC-8 审计领域模型。

**SEC-8 原文**：

> 必记字段：提问/答案原文、意图、命中文档 ID、**命中图谱路径与边型**、
> 用户、时间、IP、trace_id、权限判定、脱敏记录、**对齐操作**、**图谱变更**、
> **效力裁决**。独立存储只读保留 180 天，业务日志 90 天；个保法可导出可删除。

**五类审计事件**（``category``）：

| category | 触发时机 | 必记字段重点 |
|---|---|---|
| ``query`` | 每次问答（含拒答/中断） | 提问/答案原文、意图、命中路径与边型、权限判定、脱敏记录 |
| ``alignment`` | 实体对齐操作（登记/双人确认/回滚） | 操作类型、目标、候选人集、审核人 |
| ``graph_change`` | 图谱写入/置失效/增量重建 | 变更类型、节点数、边数、边 id 列表 |
| ``authority`` | 效力链仲裁 | 适用规则、采纳者、被覆盖者、是否冲突 |
| ``redaction`` | 脱敏动作 | 被脱敏的标识符类型与数量 |
| ``export`` | L2/L3 导出审批（VA-18） | 申请 / 批准 / 驳回 / 取载荷 |

**只读结构约束**：审计存储端口（``ports.protocols.AuditStore``）**不提供 update** ——
审计记录一旦写入即不可修改（append-only），这是 SEC-8"独立存储只读"的技术保证。
唯一的例外是**个保法删除**（``purge_user``），由合规流程显式触发。

**保留期**：审计 180 天，业务日志 90 天（见 ``AUDIT_RETENTION_DAYS`` /
``BUSINESS_LOG_RETENTION_DAYS``）。保留期属**运营参数**（可按合规要求调整），
但"到期必须清理"的行为属铁律。
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any

#: 审计保留期（SEC-8：独立存储只读保留 180 天）
AUDIT_RETENTION_DAYS = 180

#: 业务日志保留期（SEC-8：业务日志 90 天）
BUSINESS_LOG_RETENTION_DAYS = 90


class AuditCategory:
    """审计事件分类（常量，避免 StrEnum 依赖被误当业务枚举）。"""

    QUERY = "query"
    ALIGNMENT = "alignment"
    GRAPH_CHANGE = "graph_change"
    AUTHORITY = "authority"
    REDACTION = "redaction"
    EXPORT = "export"

    ALL: tuple[str, ...] = (QUERY, ALIGNMENT, GRAPH_CHANGE, AUTHORITY, REDACTION)


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """SEC-8 审计记录。

    **字段与 SEC-8 必记字段一一对应**：

    | SEC-8 必记字段 | 本记录字段 |
    |---|---|
    | 提问原文 | ``query`` |
    | 答案原文 | ``answer`` |
    | 意图 | ``intent`` |
    | 命中文档 ID | ``hit_docs`` |
    | 命中图谱路径与边型 | ``hit_paths`` / ``edge_types`` |
    | 用户 | ``user_id`` / ``role`` |
    | 时间 | ``timestamp`` |
    | IP | ``ip`` |
    | trace_id | ``trace_id`` |
    | 权限判定 | ``permission_decisions`` |
    | 脱敏记录 | ``redactions`` |
    | 对齐操作 | ``category="alignment"`` + ``action`` / ``target`` / ``details`` |
    | 图谱变更 | ``category="graph_change"`` + ``action`` / ``target`` / ``details`` |
    | 效力裁决 | ``category="authority"`` + ``action`` / ``target`` / ``details`` |

    ``details`` 承载分类特有的结构化详情（JSON 可序列化）。
    """

    trace_id: str
    timestamp: dt.datetime
    user_id: str
    role: str
    ip: str
    query: str
    answer: str
    intent: str | None
    #: 命中的文档 id + 版本
    hit_docs: tuple[str, ...] = ()
    #: 命中的图谱路径（节点序列）
    hit_paths: tuple[tuple[str, ...], ...] = ()
    #: 命中路径上的边型
    edge_types: tuple[str, ...] = ()
    #: 权限判定记录
    permission_decisions: tuple[str, ...] = ()
    #: 脱敏记录（SEC-3）
    redactions: tuple[str, ...] = ()
    #: 是否触发危险中断
    danger_hit: bool = False
    #: 成本（CNY）
    cost_cny: float = 0.0
    #: 降级标记
    degraded: bool = False
    degrade_reason: str | None = None
    #: 事件分类（``AuditCategory``）
    category: str = AuditCategory.QUERY
    #: 动作描述（如 ``dual_confirm`` / ``invalidate_edges`` / ``resolve``）
    action: str = ""
    #: 操作目标（对齐 id / 边 id / 效力族 id）
    target: str = ""
    #: 分类特有的结构化详情
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "trace_id": self.trace_id,
            "timestamp": self.timestamp.isoformat(),
            "user_id": self.user_id,
            "role": self.role,
            "ip": self.ip,
            "query": self.query,
            "answer": self.answer,
            "intent": self.intent,
            "hit_docs": list(self.hit_docs),
            "hit_paths": [list(p) for p in self.hit_paths],
            "edge_types": list(self.edge_types),
            "permission_decisions": list(self.permission_decisions),
            "redactions": list(self.redactions),
            "danger_hit": self.danger_hit,
            "cost_cny": self.cost_cny,
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "category": self.category,
            "action": self.action,
            "target": self.target,
            "details": dict(self.details),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AuditRecord:
        """从字典还原（用于从存储读回）。"""
        raw_ts = payload.get("timestamp")
        timestamp = (
            dt.datetime.fromisoformat(raw_ts)
            if isinstance(raw_ts, str)
            else dt.datetime.now(dt.UTC)
        )
        return cls(
            trace_id=str(payload.get("trace_id", "")),
            timestamp=timestamp,
            user_id=str(payload.get("user_id", "")),
            role=str(payload.get("role", "")),
            ip=str(payload.get("ip", "")),
            query=str(payload.get("query", "")),
            answer=str(payload.get("answer", "")),
            intent=payload.get("intent"),
            hit_docs=tuple(payload.get("hit_docs", ()) or ()),
            hit_paths=tuple(tuple(p) for p in (payload.get("hit_paths", ()) or ())),
            edge_types=tuple(payload.get("edge_types", ()) or ()),
            permission_decisions=tuple(payload.get("permission_decisions", ()) or ()),
            redactions=tuple(payload.get("redactions", ()) or ()),
            danger_hit=bool(payload.get("danger_hit", False)),
            cost_cny=float(payload.get("cost_cny", 0.0) or 0.0),
            degraded=bool(payload.get("degraded", False)),
            degrade_reason=payload.get("degrade_reason"),
            category=str(payload.get("category", AuditCategory.QUERY)),
            action=str(payload.get("action", "")),
            target=str(payload.get("target", "")),
            details=dict(payload.get("details", {}) or {}),
        )

    @classmethod
    def from_json(cls, raw: str) -> AuditRecord:
        return cls.from_dict(json.loads(raw))


__all__ = [
    "AUDIT_RETENTION_DAYS",
    "BUSINESS_LOG_RETENTION_DAYS",
    "AuditCategory",
    "AuditRecord",
]
