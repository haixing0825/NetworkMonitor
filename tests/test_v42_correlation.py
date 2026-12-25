"""A correlation alert that reached nobody has told nobody about its devices (V4.2 R3.2)."""
from __future__ import annotations

import logging
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.alert import AlertEngine
from app.utils.database import MonitorDatabase

TARGETS = [{"name": f"SW{n}", "address": f"10.0.0.{n}", "check_type": "ping", "enabled": True} for n in range(1, 6)]
SETTINGS = {"failure_threshold": 1, "cooldown_minutes": 60, "correlation_alert_threshold": 3, "send_recovery_notification": True}


class _Notifier:
    def __init__(self) -> None:
        self.online, self.sent = True, []
        self.during: Any = None

    def send_markdown(self, content: str) -> bool:
        kind = "correlation" if "关联" in content else "recovery" if "恢复" in content else "alert"
        if self.during and kind == "correlation":
            during, self.during = self.during, None
            during()
        self.sent.append((kind, self.online))
        return self.online


class CorrelationTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = MonitorDatabase(Path(folder.name) / "monitor.db")
        self.notifier = _Notifier()
        self.engine = self._engine()

    def _engine(self) -> AlertEngine:
        engine = AlertEngine(dict(SETTINGS), self.notifier, logging.getLogger("test"), state_store=self.db)
        engine.update_targets_topology(TARGETS)
        return engine

    def _check(self, *numbers: int, status: str = "down") -> list[str | None]:
        return [self.engine.process(TARGETS[n - 1], {"status": status, "error_msg": "x", "latency": None, "detail": "",
                                                    "check_time": datetime.now().isoformat(timespec="seconds")}) for n in numbers]

    def _alerted(self) -> list[bool]:
        states = self.db.load_alert_states()
        return [bool(states.get(self.db.target_key(target), {}).get("alerted")) for target in TARGETS]

    def test_repeated_until_it_is_delivered(self) -> None:
        self.assertEqual(self._check(1, 2), ["alert", "alert"])
        self.notifier.online = False
        self.assertEqual(self._check(3, 4), [None, None])
        self.assertEqual(self._alerted(), [True, True, False, False, False])
        self.notifier.online = True
        self.assertEqual(self._check(3, 4), ["correlation", None])
        self.assertEqual(self._alerted(), [True, True, True, True, False])
        self.assertEqual(self._check(3, 4), [None, None])
        self.assertEqual(self._check(3, 4, status="up"), ["recovery", "recovery"])

    def test_one_that_works_again_has_nothing_to_recover_from(self) -> None:
        self._check(1, 2)
        self.notifier.online = False
        self._check(3)
        self.notifier.online = True
        self.notifier.sent.clear()
        self.assertEqual((self._check(3, status="up"), self.notifier.sent), ([None], []))

    def test_others_that_fail_while_it_is_being_sent(self) -> None:
        for online in (False, True):
            with self.subTest(online=online):
                self._check(1, 2, 3, 4, 5, status="up")
                self.engine = self._engine()
                self.notifier.online = True
                self._check(1, 2)
                self.notifier.online = online

                def others() -> None:
                    thread = threading.Thread(target=lambda: (self._check(4, 5), self._check(5, status="up")))
                    thread.start()
                    thread.join(10)
                self.notifier.during = others
                self._check(3)
                self.assertEqual(self._alerted(), [True, True, online, online, online])
                self.notifier.online = True
                self.assertEqual(self._check(5, status="up"), ["recovery" if online else None])
                self.notifier.sent.clear()
                self.assertEqual(self._check(4), [None if online else "correlation"])

    def test_restart_after_a_failed_one(self) -> None:
        self._check(1, 2)
        self.notifier.online = False
        self._check(3)
        self.notifier.online = True
        self.engine = self._engine()
        self.assertEqual(self._check(3), ["alert"])


if __name__ == "__main__":
    unittest.main()
