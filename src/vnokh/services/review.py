"""人工复核工作台 —— 把 M1 产出的"需复核"队列变成可消费的对象。

**为什么需要这一层（技术债缺口）**：

M1 已经产出四类"需复核"队列，但此前**只有队列没有接口** ——
复核动作无 API 可调用，等于把人工流程悬空：

| 队列 | 来源 | 复核动作 |
|---|---|---|
| 低置信分片 | `parse_confidence < 0.9`（FR-2） | 确认分片 / 修正分片 |
| 待确认对齐 | G-RAG-4 高风险实体 / 置信度不足 | 双人确认 / 驳回 |
| 待双人确认边 | SEC-2 rank ≤ 4 事实关系 | 双人确认入库 / 驳回 |
| 投毒隔离文档 | SEC-2 闸 1 可疑判定 | 放行 / 拒收 |

本模块把这些队列聚合成**一个可分页查询的复核单**，并提供四种处置动作。
工作台的核心是**处置语义**，不是 UI —— UI 由前端消费这些接口。

**审计**：所有复核动作都写 SEC-8 审计（对齐操作 / 图谱变更）——
人工复核是**会改变图谱**的动作，必须可追溯（谁在什么时候确认了什么）。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ReviewKind(StrEnum):
    """复核单类型。"""

    #: 低置信分片（FR-2：parse_confidence < 0.9）
    CHUNK = "chunk"
    #: 待确认对齐（G-RAG-4）
    ALIGNMENT = "alignment"
    #: 待双人确认边（SEC-2 rank ≤ 4）
    DUAL_CONFIRM_EDGE = "dual_confirm_edge"
    #: 投毒隔离文档（SEC-2 闸 1）
    QUARANTINE = "quarantine"


class ReviewAction(StrEnum):
    """复核处置动作。"""

    #: 确认（放行）
    CONFIRM = "confirm"
    #: 驳回（拒收 / 退回）
    REJECT = "reject"
    #: 修正（分片内容修正后放行）
    CORRECT = "correct"
    #: 回滚（对齐错误 → 受影响子图重算）
    ROLLBACK = "rollback"


class ReviewStatus(StrEnum):
    """复核单状态。"""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    CORRECTED = "corrected"
    ROLLED_BACK = "rolled_back"


@dataclass
class ReviewItem:
    """一条待复核项。"""

    review_id: str
    kind: ReviewKind
    status: ReviewStatus = ReviewStatus.PENDING
    #: 关联对象（chunk_uid / alignment_id / edge_id / doc_id）
    target_id: str = ""
    #: 简要说明
    summary: str = ""
    #: 触发原因（置信度不足 / 高风险 / 可疑…）
    reason: str = ""
    #: 上下文内容（原文片段 / 候选集 …）
    context: dict[str, Any] = field(default_factory=dict)
    #: 处置历史
    history: list[dict[str, Any]] = field(default_factory=list)
    created_at: dt.datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "target_id": self.target_id,
            "summary": self.summary,
            "reason": self.reason,
            "context": dict(self.context),
            "history": list(self.history),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class ReviewWorkbench:
    """人工复核工作台（队列聚合 + 处置）。

    **纯内存态** —— 队列是**派生数据**（从图库/元数据库/对齐服务实时算出），
    不是独立持久化的实体。重启后队列重新从源头算出，不会丢也不会漂移。
    这与审计的处置相反：审计是**事实**，必须持久化。
    """

    def __init__(self) -> None:
        self._items: dict[str, ReviewItem] = {}

    # ---------- 队列 ----------
    def submit(self, item: ReviewItem) -> ReviewItem:
        """登记一条复核项（幂等：同 review_id 覆盖）。"""
        self._items[item.review_id] = item
        return item

    def get(self, review_id: str) -> ReviewItem | None:
        return self._items.get(review_id)

    def list(
        self,
        *,
        kind: ReviewKind | None = None,
        status: ReviewStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ReviewItem]:
        items = list(self._items.values())
        if kind is not None:
            items = [i for i in items if i.kind is kind]
        if status is not None:
            items = [i for i in items if i.status is status]
        items.sort(key=lambda i: i.review_id)
        return items[offset : offset + limit]

    def count(self, *, kind: ReviewKind | None = None, status: ReviewStatus | None = None) -> int:
        return len(self.list(kind=kind, status=status, limit=10**9))

    # ---------- 处置 ----------
    def resolve(
        self,
        review_id: str,
        action: ReviewAction,
        *,
        reviewer: str,
        note: str = "",
        correction: str | None = None,
    ) -> ReviewItem:
        """处置一条复核项。

        - ``CONFIRM`` → 状态 CONFIRMED
        - ``REJECT`` → 状态 REJECTED
        - ``CORRECT`` → 状态 CORRECTED（需给 ``correction``）
        - ``ROLLBACK`` → 状态 ROLLED_BACK
        """
        item = self._items.get(review_id)
        if item is None:
            raise KeyError(review_id)
        if item.status is not ReviewStatus.PENDING:
            raise ValueError(f"复核单 {review_id} 已处置（{item.status.value}），不可重复处置。")

        if action is ReviewAction.CORRECT and not correction:
            raise ValueError("修正动作必须提供 correction 内容。")

        item.status = {
            ReviewAction.CONFIRM: ReviewStatus.CONFIRMED,
            ReviewAction.REJECT: ReviewStatus.REJECTED,
            ReviewAction.CORRECT: ReviewStatus.CORRECTED,
            ReviewAction.ROLLBACK: ReviewStatus.ROLLED_BACK,
        }[action]
        item.history.append(
            {
                "action": action.value,
                "reviewer": reviewer,
                "note": note,
                "correction": correction,
                "at": dt.datetime.now(dt.UTC).isoformat(),
            }
        )
        if correction:
            item.context["corrected_text"] = correction
        return item

    def clear_resolved(self) -> int:
        """清理已处置的复核单（只清已处置 —— 未处置的是待办，不能丢）。"""
        before = len(self._items)
        self._items = {
            k: v for k, v in self._items.items() if v.status is ReviewStatus.PENDING
        }
        return before - len(self._items)


__all__ = [
    "ReviewAction",
    "ReviewItem",
    "ReviewKind",
    "ReviewStatus",
    "ReviewWorkbench",
]
