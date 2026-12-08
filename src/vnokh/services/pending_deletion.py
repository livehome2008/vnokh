"""SEC-4 账号注销宽限期。

``grace_days=0``：与演示态一致，立即物理删除审计。
``grace_days>0``：会话可立即清；审计等到期后再 purge。
"""

from __future__ import annotations

import datetime as dt
import threading
from dataclasses import dataclass
from typing import Any


@dataclass
class PendingDeletion:
    user_id: str
    requested_at: dt.datetime
    delete_after: dt.datetime
    status: str = "pending"  # pending | finalized | cancelled
    sessions_removed: int = 0


class PendingDeletionStore:
    """待注销队列（进程内）。"""

    def __init__(self, *, grace_days: int = 0) -> None:
        self.grace_days = max(0, int(grace_days))
        self._lock = threading.Lock()
        self._items: dict[str, PendingDeletion] = {}

    def schedule(
        self,
        user_id: str,
        *,
        sessions_removed: int = 0,
        now: dt.datetime | None = None,
        grace_days: int | None = None,
    ) -> PendingDeletion:
        when = now or dt.datetime.now(dt.UTC)
        days = self.grace_days if grace_days is None else max(0, int(grace_days))
        item = PendingDeletion(
            user_id=user_id,
            requested_at=when,
            delete_after=when + dt.timedelta(days=days),
            sessions_removed=sessions_removed,
            status="pending" if days > 0 else "finalized",
        )
        with self._lock:
            self._items[user_id] = item
        return item

    def cancel(self, user_id: str) -> bool:
        with self._lock:
            item = self._items.get(user_id)
            if item is None or item.status != "pending":
                return False
            item.status = "cancelled"
            return True

    def list_due(self, *, now: dt.datetime | None = None) -> list[PendingDeletion]:
        when = now or dt.datetime.now(dt.UTC)
        with self._lock:
            return [
                item
                for item in self._items.values()
                if item.status == "pending" and item.delete_after <= when
            ]

    def mark_finalized(self, user_id: str) -> PendingDeletion | None:
        with self._lock:
            item = self._items.get(user_id)
            if item is None:
                return None
            item.status = "finalized"
            return item

    def get(self, user_id: str) -> PendingDeletion | None:
        with self._lock:
            return self._items.get(user_id)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            pending = sum(1 for i in self._items.values() if i.status == "pending")
            return {"total": len(self._items), "pending": pending, "grace_days": self.grace_days}


__all__ = ["PendingDeletion", "PendingDeletionStore"]
