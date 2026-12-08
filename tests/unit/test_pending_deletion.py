"""SEC-4 注销宽限。"""

from __future__ import annotations

import datetime as dt

from vnokh.services.pending_deletion import PendingDeletionStore


def test_grace_zero_finalized_immediately() -> None:
    store = PendingDeletionStore(grace_days=0)
    item = store.schedule("u1", sessions_removed=2)
    assert item.status == "finalized"
    assert store.list_due() == []


def test_grace_thirty_lists_due_after_clock() -> None:
    store = PendingDeletionStore(grace_days=30)
    now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    item = store.schedule("u2", sessions_removed=1, now=now)
    assert item.status == "pending"
    assert store.list_due(now=now) == []
    later = now + dt.timedelta(days=30)
    due = store.list_due(now=later)
    assert len(due) == 1
    store.mark_finalized("u2")
    assert store.get("u2").status == "finalized"
