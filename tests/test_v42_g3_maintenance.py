"""Acceptance of maintenance: the program as it is assembled, a real database and configuration, a
virtual clock (V4.2 R3.1–R3.3).

Two windows overlap, 23:30–01:00 and 00:30–02:00, and the program restarts at 01:15.
"""
from __future__ import annotations

import logging
import queue
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import app.core.monitor as monitor_module
from app.core.assembly import MonitorCore, build_monitor_core
from app.core.maintenance import to_utc_text
from app.integrations.notifiers import DeliveryOutcome, MultiChannelNotifier
from app.utils.config import ConfigManager
from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import _res, _target

A = {**_target("A"), "interval": 60, "group": "机房"}
KEY = MonitorDatabase.target_key(A)
EVENING = datetime(2026, 12, 23, 23, 0)


def at(text: str) -> datetime:
    """A local time of that night."""
    hour, minute = map(int, text.split(":"))
    return EVENING.replace(hour=0) + timedelta(days=hour < 12, hours=hour, minutes=minute)


def window(ident: str, start: str, end: str, **more: Any) -> dict[str, Any]:
    return {"id": ident, "scope": "global", "ref": "", "repeat": "once",
            "start_utc": to_utc_text(at(start).astimezone()), "end_utc": to_utc_text(at(end).astimezone()), **more}


class NightTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(self._close_log)
        self.config = ConfigManager(Path(folder.name))
        self.config.ensure_files()
        self.config.save_targets([A])
        self.config.save_settings({
            **self.config.load_settings(), "failure_threshold": 3, "cooldown_minutes": 30,
            "maintenance_windows": [window("a", "23:30", "01:00"), window("b", "00:30", "02:00", scope="group", ref="机房")]})
        self.now, self.state = EVENING, "ok"
        self.channel = mock.Mock(**{"send_markdown_detailed.return_value": DeliveryOutcome("sent", False)})
        night = self

        class VirtualTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return night.now.astimezone(tz) if tz else night.now

        for patch in (
            mock.patch.object(monitor_module, "datetime", VirtualTime),
            mock.patch.object(MultiChannelNotifier, "_active_adapters", lambda _self: [("企业微信", self.channel)]),
            mock.patch.object(monitor_module.http_check, "check", lambda *_a, **_k: _res(self.state)),
            mock.patch("app.core.runtime.play_alert_beep"),
        ):
            self.addCleanup(patch.stop)
            started = patch.start()
        self.beep = started
        self.core = self._start()

    @staticmethod
    def _close_log() -> None:
        for name in ("network_monitor", ""):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                if isinstance(handler, logging.FileHandler):
                    logger.removeHandler(handler)
                    handler.close()

    def _start(self) -> MonitorCore:
        core = build_monitor_core(self.config)
        core.runtime.maintenance._now = lambda: self.now.astimezone()  # type: ignore[union-attr]
        self.addCleanup(core.monitor.shutdown)
        return core

    def _restart(self) -> None:
        self.core.monitor.shutdown()
        self.core.runtime.shutdown()
        self.core = self._start()

    def _until(self, end: str, state: str) -> None:
        """A check every minute, up to and including ``end``."""
        self.state = state
        while self.now < at(end):
            self.now += timedelta(minutes=1)
            self.core.runtime.maintenance.tick()  # type: ignore[union-attr]
            self.core.monitor._check_target(dict(A), None)
            while True:
                try:
                    self.core.runtime._handle_event(self.core.event_queue.get_nowait())
                except queue.Empty:
                    break

    def _sent(self) -> list[str]:
        return [row["kind"] for row in reversed(self.core.database.list_notifications())]

    def _night(self, end: str = "02:00") -> None:
        self._until("23:40", "ok")
        self._until("01:15", "timeout")
        self.assertEqual((self._sent(), self.beep.call_count), ([], 0))
        self._restart()
        self._until(end, "timeout")
        self.assertEqual((self._sent(), self.beep.call_count), ([], 0))

    def test_recovered_in_the_grace_period(self) -> None:
        self._night("02:01")
        self._until("03:00", "ok")
        self.assertEqual((self._sent(), self.beep.call_count), ([], 0))
        self._until("03:03", "timeout")  # a new outage is told as ever
        self.assertEqual((self._sent(), self.beep.call_count), (["alert"], 1))

    def test_still_down(self) -> None:
        self._night()
        self._until("02:20", "timeout")
        self.assertEqual((self._sent(), self.beep.call_count), (["follow_up"], 1))
        self._restart()
        self._until("02:25", "timeout")
        self.assertEqual(self._sent(), ["follow_up"])
        self._until("02:40", "ok")
        self.assertEqual(self._sent(), ["follow_up", "recovery"])

    def test_clock_set_back(self) -> None:
        self._night("01:40")
        self.now -= timedelta(hours=1)
        self._until("02:00", "timeout")
        self.assertEqual(self._sent(), [])
        self._until("02:10", "timeout")
        self.assertEqual(self._sent(), ["follow_up"])
        self.now -= timedelta(hours=1)  # back into the maintenance
        self._until("02:00", "timeout")
        self.assertEqual(self._sent(), ["follow_up"])

    def test_told_before_the_maintenance(self) -> None:
        self._until("23:20", "timeout")
        self.assertEqual(self._sent(), ["alert"])
        self._until("01:15", "timeout")
        self._restart()
        self._until("02:00", "timeout")
        self.assertEqual(self._sent(), ["alert"])
        self._until("02:10", "timeout")
        self.assertEqual(self._sent(), ["alert", "follow_up"])

    def test_the_night_in_numbers(self) -> None:
        self._night("02:01")
        self._until("03:00", "ok")
        shares = self.core.database.get_time_shares([A], start=at("23:01"), end=at("03:01"))[KEY]
        self.assertEqual((shares.total, shares.maintenance), (4 * 3600, 2.5 * 3600))  # the union, not 1.5 h + 1.5 h
        self.assertEqual(shares.coverage, 100.0)
        self.assertAlmostEqual(shares.down, 141 * 60)
        self.assertAlmostEqual(shares.down_clear, 2 * 60)
        self.assertEqual(shares.clear_availability, 97.78)


if __name__ == "__main__":
    unittest.main()
