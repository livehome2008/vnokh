"""SEC-4：会话 7 天清理。

PRD SEC-4：

> 会话 7 天清理 + 账号注销 30 天删除

会话里只存构型记忆与轮次（:class:`~vnokh.services.intent.QueryContext`），
不含答案原文。到期清理是**行为铁律**；保留天数是运营参数，默认 7。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from vnokh.services.intent import QueryContext

#: 会话默认保留天数（SEC-4）
SESSION_RETENTION_DAYS = 7


@dataclass
class SessionEntry:
    context: QueryContext
    user_id: str = ""
    touched_at: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))


class SessionStore:
    """带 TTL 的会话存储。"""

    def __init__(
        self,
        *,
        retention_days: int = SESSION_RETENTION_DAYS,
        clock=None,
    ) -> None:
        self._retention_days = max(1, int(retention_days))
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))
        self._items: dict[str, SessionEntry] = {}

    @property
    def retention_days(self) -> int:
        return self._retention_days

    def get_or_create(self, session_id: str, *, user_id: str = "") -> QueryContext:
        if not session_id:
            # 无会话 ID → 临时上下文，不入仓
            return QueryContext()
        now = self._clock()
        entry = self._items.get(session_id)
        if entry is None:
            entry = SessionEntry(context=QueryContext(), user_id=user_id, touched_at=now)
            self._items[session_id] = entry
        else:
            entry.touched_at = now
            if user_id and not entry.user_id:
                entry.user_id = user_id
        return entry.context

    def touch(self, session_id: str) -> None:
        entry = self._items.get(session_id)
        if entry is not None:
            entry.touched_at = self._clock()

    def purge_expired(self, *, retention_days: int | None = None) -> int:
        days = self._retention_days if retention_days is None else max(1, int(retention_days))
        cutoff = self._clock() - dt.timedelta(days=days)
        stale = [sid for sid, e in self._items.items() if e.touched_at < cutoff]
        for sid in stale:
            del self._items[sid]
        return len(stale)

    def purge_user(self, user_id: str) -> int:
        """账号注销：清掉该用户的会话。"""
        victims = [sid for sid, e in self._items.items() if e.user_id == user_id]
        for sid in victims:
            del self._items[sid]
        return len(victims)

    def count(self) -> int:
        return len(self._items)

    def stats(self) -> dict[str, int | str]:
        return {
            "sessions": len(self._items),
            "retention_days": self._retention_days,
        }
