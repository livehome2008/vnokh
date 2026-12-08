"""SEC-12 P0 危险升级通知链（1→2→3 分钟）。

本地形态：内存事件表 + 可注入时钟（单测可快进，不真睡）。
生产可替换为短信/值班系统适配器，接口保持不变。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class EscalationEvent:
    """一次升级派发记录。"""

    incident_id: str
    kind: str
    stage: int
    due_at: float
    dispatched_at: float
    channel: str
    context: dict[str, Any] = field(default_factory=dict)


class NotificationDispatcher:
    """进程内 P0 升级调度器。

    ``start_escalation`` 立即派发 stage=0（处置卡已下发），
    再按 ``escalation_minutes`` 排队后续阶段；调用 ``tick()``
    （或定时器）兑现到期事件。
    """

    #: 阶段 → 演示通道名（真实部署映射到短信/企业微信/值班电话）
    STAGE_CHANNELS: tuple[str, ...] = (
        "disposition_card",  # 0：当场处置卡
        "onsite_sms",        # 1：1 分钟 —— 现场短信
        "shift_lead",        # 2：2 分钟 —— 班组长
        "safety_desk",       # 3：3 分钟 —— 安全值班台
    )

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        auto_tick: bool = False,
    ) -> None:
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._pending: list[tuple[float, str, int, str, dict[str, Any]]] = []
        self._events: list[EscalationEvent] = []
        self._auto_tick = auto_tick
        self._timers: list[threading.Timer] = []

    def start_escalation(
        self,
        incident_id: str,
        kind: str,
        stages_minutes: tuple[int, ...] = (1, 2, 3),
        context: dict[str, Any] | None = None,
    ) -> str:
        """登记一次 P0 升级链；返回 incident_id。"""
        ctx = dict(context or {})
        now = float(self._clock())
        with self._lock:
            self._emit_locked(incident_id, kind, stage=0, due_at=now, context=ctx)
            for stage, minutes in enumerate(stages_minutes, start=1):
                due = now + max(0, int(minutes)) * 60.0
                self._pending.append((due, incident_id, stage, kind, ctx))
                if self._auto_tick and minutes > 0:
                    delay = max(0.0, due - float(self._clock()))
                    timer = threading.Timer(delay, self.tick)
                    timer.daemon = True
                    timer.start()
                    self._timers.append(timer)
        self.tick()
        return incident_id

    def tick(self) -> int:
        """兑现所有已到期的升级；返回本次派发条数。"""
        now = float(self._clock())
        due: list[tuple[float, str, int, str, dict[str, Any]]] = []
        with self._lock:
            remain: list[tuple[float, str, int, str, dict[str, Any]]] = []
            for item in self._pending:
                if item[0] <= now:
                    due.append(item)
                else:
                    remain.append(item)
            self._pending = remain
            for due_at, incident_id, stage, kind, ctx in due:
                self._emit_locked(incident_id, kind, stage=stage, due_at=due_at, context=ctx)
        return len(due)

    def _emit_locked(
        self,
        incident_id: str,
        kind: str,
        *,
        stage: int,
        due_at: float,
        context: dict[str, Any],
    ) -> None:
        channel = (
            self.STAGE_CHANNELS[stage]
            if 0 <= stage < len(self.STAGE_CHANNELS)
            else f"stage_{stage}"
        )
        self._events.append(
            EscalationEvent(
                incident_id=incident_id,
                kind=kind,
                stage=stage,
                due_at=due_at,
                dispatched_at=float(self._clock()),
                channel=channel,
                context=dict(context),
            )
        )

    def events(self, *, incident_id: str | None = None) -> list[EscalationEvent]:
        with self._lock:
            if incident_id is None:
                return list(self._events)
            return [e for e in self._events if e.incident_id == incident_id]

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "events": len(self._events),
                "pending": len(self._pending),
                "incidents": len({e.incident_id for e in self._events}),
            }

    def shutdown(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()


__all__ = ["EscalationEvent", "NotificationDispatcher"]
