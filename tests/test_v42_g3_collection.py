"""Acceptance of the collection: every name on the collecting computer fails to resolve for ten
minutes (V4.2 R2.1). The program as it is assembled, a real database, a virtual clock."""
from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest import mock

import app.core.monitor as monitor_module
from app.utils.database import MonitorDatabase
from tests import test_v42_g3_maintenance as night
from tests.test_v42_platform_events import _res, _target

SITES = [{**_target(f"网站{n}"), "interval": 60} for n in range(1, 6)]
SWITCH = {**_target("核心交换机", "ping", "10.0.0.1"), "interval": 60}


class ResolverTests(night.unittest.TestCase):
    setUp = night.NightTests.setUp
    _close_log = staticmethod(night.NightTests._close_log)
    _sent = night.NightTests._sent

    def _start(self) -> Any:
        self.config.save_targets([*SITES, SWITCH])
        self.config.save_settings({**self.config.load_settings(), "maintenance_windows": [], "correlation_alert_threshold": 3})
        self.kinds = {"ping": "ok", "http": "ok"}
        patch = mock.patch.object(monitor_module.ping_check, "check", lambda *_a, **_k: _res(self.kinds["ping"]))
        patch.start()
        self.addCleanup(patch.stop)
        core = night.NightTests._start(self)  # type: ignore[arg-type]

        def clock() -> float:
            return (self.now - night.EVENING).total_seconds()
        engine = core.monitor.alert_engine
        engine._clock = engine.platform_events._clock = clock
        return core

    def _minutes(self, count: int, **kinds: str) -> None:
        self.kinds.update(kinds)
        self.state = self.kinds["http"]
        for _ in range(count):
            self.now += timedelta(minutes=1)
            for target in self.core.runtime.get_state_snapshot()["targets"]:
                self.core.monitor._check_target(dict(target), None)
            while not self.core.event_queue.empty():
                self.core.runtime._handle_event(self.core.event_queue.get_nowait())
            self.core.monitor.alert_engine.tick_platform_events()

    def test_ten_minutes_without_dns(self) -> None:
        self._minutes(5)
        self._minutes(3, http="dns_fail")
        self.assertEqual(self._sent(), ["platform_open"])  # told within three minutes, once, and no site is blamed
        self._minutes(7, ping="timeout")
        self.assertEqual(self._sent(), ["platform_open", "alert"])  # a real failure meanwhile gets through
        self.assertEqual(set(self.core.runtime.get_state_snapshot()["active_alerts"]), {MonitorDatabase.target_key(SWITCH)})
        (event,) = self.core.monitor.alert_engine.platform_events.open_events()
        self.assertEqual((event.rule_key, len(event.affected)), ("common:dns_fail:http", 5))
        self._minutes(5, http="ok", ping="ok")
        self.assertEqual(sorted(self._sent()), ["alert", "platform_close", "platform_open", "recovery"])
        rows = self.core.database.list_platform_events()
        self.assertEqual([(row["rule_key"], bool(row["closed_at"])) for row in rows], [("common:dns_fail:http", True)])
        # Ten minutes nobody knows about are neither up nor down
        targets = self.core.runtime.get_state_snapshot()["targets"]
        shares = self.core.database.get_time_shares(targets, start=night.EVENING + timedelta(minutes=1), end=self.now)
        site = shares[MonitorDatabase.target_key(SITES[0])]
        self.assertEqual((site.down, 480 <= site.total - site.up <= 600), (0, True))


if __name__ == "__main__":
    night.unittest.main()
