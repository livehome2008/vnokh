"""VA-18 / 第 12 章：L2/L3 答案导出审批。

PRD 原文：

> **水印与导出**：L2/L3 答案导出叠加不可见水印 + 审批；
> 复制答案强制带走构型/效力/免责尾注。

> VA-18 截图外发（维修方案/VIN 截图）→ 水印 + 导出审批 + 审计。

**分工**：
- 复制尾注 / 不可见水印：已在 :mod:`vnokh.services.redaction` 落地；
- **本模块**：L2/L3 内容的"正式导出"必须先过审批，通过后才能拿到可外发载荷。

**为什么复制 ≠ 导出**：
浏览器剪贴板复制是日常工作流（坐席念话术、技师贴进工单备注），
强制审批会把正路卡死。正式导出（下载 / 外发包）才是 VA-18 的高风险路径 ——
那才需要双人可见的审批与审计。

**铁律**：
1. L0/L1 可直接导出（仍带尾注；L2 门槛以下无需审批）；
2. L2/L3 必须 ``request → approve``，未批准拿不到载荷；
3. 审批人不得是申请人本人（双人）；
4. 每次申请 / 批准 / 驳回 / 取载荷都写审计。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets
from dataclasses import dataclass, field
from enum import StrEnum


class ExportStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CONSUMED = "consumed"


class ExportDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


@dataclass
class ExportRequest:
    """一条导出审批单。"""

    export_id: str
    status: ExportStatus = ExportStatus.PENDING
    #: 申请人
    requester_id: str = ""
    requester_role: str = ""
    #: 答案密级（≥2 才需要审批）
    sec_level: int = 0
    #: 答案摘要（前 120 字，不含完整原文 —— 队列列表用）
    answer_preview: str = ""
    #: 完整导出载荷（脱敏 + 水印 + 尾注后的正文）
    payload: str = ""
    #: 构型 / 效力 / 免责尾注（冗余一份，方便审计）
    copy_footer: str = ""
    #: 关联会话 / 问答
    session_id: str = ""
    trace_id: str = ""
    #: 审批人
    approver_id: str | None = None
    decision_note: str = ""
    created_at: dt.datetime | None = None
    decided_at: dt.datetime | None = None
    consumed_at: dt.datetime | None = None

    def to_dict(self, *, include_payload: bool = False) -> dict:
        data = {
            "export_id": self.export_id,
            "status": self.status.value,
            "requester_id": self.requester_id,
            "requester_role": self.requester_role,
            "sec_level": self.sec_level,
            "answer_preview": self.answer_preview,
            "copy_footer": self.copy_footer,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "approver_id": self.approver_id,
            "decision_note": self.decision_note,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "consumed_at": self.consumed_at.isoformat() if self.consumed_at else None,
            "needs_approval": self.sec_level >= 2,
        }
        if include_payload:
            data["payload"] = self.payload
        return data


@dataclass
class ExportGate:
    """导出审批闸门。"""

    _items: dict[str, ExportRequest] = field(default_factory=dict)
    _clock: object = field(default=None)

    def __post_init__(self) -> None:
        if self._clock is None:
            self._clock = lambda: dt.datetime.now(dt.UTC)

    def needs_approval(self, sec_level: int) -> bool:
        return int(sec_level) >= 2

    def request(
        self,
        *,
        requester_id: str,
        requester_role: str,
        sec_level: int,
        answer: str,
        copy_footer: str = "",
        session_id: str = "",
        trace_id: str = "",
    ) -> ExportRequest:
        """提交导出申请。

        L0/L1：直接 APPROVED（可立即取载荷）。
        L2/L3：进入 PENDING，等待审批。
        """
        now = self._clock()  # type: ignore[operator]
        export_id = self._new_id(requester_id, answer)
        preview = answer.replace("\u200b", "").replace("\u200c", "")[:120]
        item = ExportRequest(
            export_id=export_id,
            requester_id=requester_id,
            requester_role=requester_role,
            sec_level=int(sec_level),
            answer_preview=preview,
            payload=answer if not copy_footer else f"{answer}{copy_footer}",
            copy_footer=copy_footer,
            session_id=session_id,
            trace_id=trace_id,
            created_at=now,
        )
        if not self.needs_approval(sec_level):
            item.status = ExportStatus.APPROVED
            item.approver_id = "system"
            item.decision_note = "L0/L1 无需人工审批"
            item.decided_at = now
        self._items[export_id] = item
        return item

    def decide(
        self,
        export_id: str,
        *,
        approver_id: str,
        decision: ExportDecision,
        note: str = "",
    ) -> ExportRequest:
        """审批人批准 / 驳回。申请人本人不可审批。"""
        item = self._require(export_id)
        if item.status is not ExportStatus.PENDING:
            raise ValueError(f"导出单 {export_id} 状态为 {item.status}，不可再审批")
        if approver_id == item.requester_id:
            raise PermissionError("申请人本人不可审批自己的导出单（双人）")
        item.status = (
            ExportStatus.APPROVED
            if decision is ExportDecision.APPROVE
            else ExportStatus.REJECTED
        )
        item.approver_id = approver_id
        item.decision_note = note
        item.decided_at = self._clock()  # type: ignore[operator]
        return item

    def consume(self, export_id: str, *, requester_id: str) -> ExportRequest:
        """取导出载荷 —— 仅 APPROVED，且仅申请人可取。

        取走后标记 CONSUMED（防重复外发漂移；审计可追溯"何时被取走"）。
        """
        item = self._require(export_id)
        if item.requester_id != requester_id:
            raise PermissionError("只有申请人可以取导出载荷")
        if item.status is ExportStatus.CONSUMED:
            return item
        if item.status is not ExportStatus.APPROVED:
            raise PermissionError(
                f"导出单未批准（当前 {item.status}），不可取载荷"
            )
        item.status = ExportStatus.CONSUMED
        item.consumed_at = self._clock()  # type: ignore[operator]
        return item

    def get(self, export_id: str) -> ExportRequest | None:
        return self._items.get(export_id)

    def list(
        self,
        *,
        status: ExportStatus | None = None,
        requester_id: str | None = None,
        limit: int = 50,
    ) -> list[ExportRequest]:
        items = list(self._items.values())
        if status is not None:
            items = [i for i in items if i.status is status]
        if requester_id is not None:
            items = [i for i in items if i.requester_id == requester_id]
        items.sort(key=lambda i: i.created_at or dt.datetime.min.replace(tzinfo=dt.UTC), reverse=True)
        return items[:limit]

    def count(self, *, status: ExportStatus | None = None) -> int:
        if status is None:
            return len(self._items)
        return sum(1 for i in self._items.values() if i.status is status)

    def _require(self, export_id: str) -> ExportRequest:
        item = self._items.get(export_id)
        if item is None:
            raise KeyError(f"导出单不存在：{export_id}")
        return item

    @staticmethod
    def _new_id(requester_id: str, answer: str) -> str:
        digest = hashlib.sha256(
            f"{requester_id}|{answer[:64]}|{secrets.token_hex(4)}".encode()
        ).hexdigest()[:12]
        return f"exp-{digest}"
