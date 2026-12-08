"""SEC-12 P0 升级通知链。"""

from __future__ import annotations

from vnokh.services.notification_dispatcher import NotificationDispatcher


def test_escalation_stages_with_fake_clock() -> None:
    now = {"t": 1000.0}

    def clock() -> float:
        return now["t"]

    d = NotificationDispatcher(clock=clock)
    d.start_escalation("inc-1", "battery_thermal_runaway", (1, 2, 3), {"user_id": "u1"})
    # stage 0 立即派发
    assert [e.stage for e in d.events()] == [0]
    assert d.pending_count() == 3

    now["t"] += 60
    assert d.tick() == 1
    assert [e.stage for e in d.events()] == [0, 1]
    assert d.events()[1].channel == "onsite_sms"

    now["t"] += 60
    d.tick()
    now["t"] += 60
    d.tick()
    stages = [e.stage for e in d.events(incident_id="inc-1")]
    assert stages == [0, 1, 2, 3]
    assert d.pending_count() == 0
    assert d.stats()["incidents"] == 1


def test_zero_minute_stages_dispatch_immediately() -> None:
    d = NotificationDispatcher(clock=lambda: 0.0)
    d.start_escalation("inc-2", "brake_failure", (0, 0), {})
    d.tick()
    assert [e.stage for e in d.events()] == [0, 1, 2]
