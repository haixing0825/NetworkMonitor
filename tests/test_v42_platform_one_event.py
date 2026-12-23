"""R2.1/R2.2: one DNS outage yields exactly one platform event and one 【平台事件】 message.

The global rule ("N% 的检查项无法采集") waits while a common-cause event can still
form among checks not yet heard from (at most 120 s). If a global event is open
anyway when a common cause turns up that accounts for its unknowns, the global
event is closed silently: no recovery message, the row closed with a note.
"""
from __future__ import annotations

import queue
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.core.alert import AlertEngine
from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import _LOG, SETTINGS, FakeClock, _Recorder, _res, _target

WEB = [_target(name) for name in ("Web1", "Web2", "Web3")]
PING = [_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(1, 3)]


class OneEventPerOutageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = MonitorDatabase(Path(self._tmp.name) / "monitor.db")
        self.notifier, self.clock, self.events = _Recorder(), FakeClock(), queue.Queue()
        self.engine = AlertEngine(dict(SETTINGS), self.notifier, _LOG, state_store=self.db,
                                  event_queue=self.events, platform_clock=self.clock)
        self.engine.update_targets_topology(WEB + PING)

    def _at(self, seconds: float, target: dict[str, Any], kind: str) -> None:
        self.clock.now = 1000.0 + seconds
        self.engine.process(target, _res(kind))

    def _open_messages(self) -> list[str]:
        return [m for m in self.notifier.messages if m.startswith("【平台事件】")]

    def _close_messages(self) -> list[str]:
        return [m for m in self.notifier.messages if m.startswith("【平台恢复】")]

    def _rules_open(self) -> list[str]:
        return [e.rule_key for e in self.engine.platform_events.open_events()]

    def _recover(self, at: float) -> None:
        for target in WEB:
            self._at(at, target, "ok")

    def test_global_condition_first_waits_for_the_common_cause(self) -> None:
        # Web1 is checked often and fails twice (1 of 5 checks = 20%) before Web2/Web3 report.
        for t in (0, 10):
            self._at(t, WEB[0], "dns_fail")
        for target in PING:
            self._at(15, target, "ok")
        self._at(20, WEB[0], "dns_fail")
        self.assertEqual(self._rules_open(), [])  # the global rule waits
        self._at(40, WEB[1], "dns_fail")
        self._at(41, WEB[2], "dns_fail")
        self.assertEqual(self._rules_open(), ["common:dns_fail:http"])
        for cycle in range(1, 11):  # the outage goes on for five minutes
            for target in WEB:
                self._at(41 + 30 * cycle, target, "dns_fail")
            for target in PING:
                self._at(41 + 30 * cycle, target, "ok")
        self._recover(400)
        self.assertEqual(len(self._open_messages()), 1)
        self.assertIn("域名解析失败：3 个 HTTP 检查项受影响", self._open_messages()[0])
        self.assertEqual(len(self._close_messages()), 1)
        self.assertEqual([r["rule_key"] for r in self.db.list_platform_events()], ["common:dns_fail:http"])

    def test_common_cause_first_then_global_condition(self) -> None:
        for cycle in range(10):
            for target in WEB:
                self._at(30 * cycle, target, "dns_fail")
            for target in PING:
                self._at(30 * cycle, target, "ok")
        self._recover(300)
        self.assertEqual(len(self._open_messages()), 1)
        self.assertEqual(len(self._close_messages()), 1)
        self.assertEqual([r["rule_key"] for r in self.db.list_platform_events()], ["common:dns_fail:http"])

    def test_global_is_not_delayed_when_no_common_cause_can_form(self) -> None:
        # Web2/Web3 have already reported "ok" since Web1 started failing: no common cause is forming.
        self._at(0, WEB[0], "dns_fail")
        for target in WEB[1:] + PING:
            self._at(5, target, "ok")
        self._at(10, WEB[0], "dns_fail")
        self.assertEqual(self._rules_open(), ["unknown:global"])

    def test_the_wait_is_bounded(self) -> None:
        self.engine.settings = {**SETTINGS, "unknown_escalate_cycles": 60}  # keep the single-check rule out
        for target in PING:
            self._at(0, target, "ok")
        for t in range(0, 140, 10):  # Web2/Web3 never report (a slow interval)
            self._at(t, WEB[0], "dns_fail")
            if t < 130:
                self.assertEqual(self._rules_open(), [], t)
        self.assertEqual(self._rules_open(), ["unknown:global"])  # 120 s after the condition first held

    def test_open_global_is_closed_silently_when_a_common_cause_accounts_for_it(self) -> None:
        self.test_the_wait_is_bounded()
        self.assertEqual(len(self._open_messages()), 1)
        self._at(150, WEB[1], "dns_fail")
        self._at(151, WEB[2], "dns_fail")
        self.assertEqual(self._rules_open(), ["common:dns_fail:http"])
        self.assertEqual(self._close_messages(), [])  # no recovery for the superseded global event
        rows = {r["rule_key"]: r for r in self.db.list_platform_events()}
        self.assertIsNotNone(rows["unknown:global"]["closed_at"])
        self.assertIn("common:dns_fail:http", rows["unknown:global"]["note"])
        self.assertIn("未单独发送恢复通知", rows["unknown:global"]["note"])
        self.assertEqual(rows["unknown:global"]["affected"], ["Web1"])
        actions = []
        while not self.events.empty():
            item = self.events.get_nowait()
            if item.get("event") == "platform_event":
                actions.append((item["action"], item["rule_key"]))
        self.assertEqual(actions, [("open", "unknown:global"), ("close", "unknown:global"),
                                   ("open", "common:dns_fail:http")])
        self._recover(200)
        self.assertEqual(len(self._close_messages()), 1)
        self.assertIn("域名解析失败", self._close_messages()[0])


if __name__ == "__main__":
    unittest.main()
