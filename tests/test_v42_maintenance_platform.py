"""Checks in maintenance take no part in platform events (V4.2 R2.1 with R3.1)."""
from __future__ import annotations

import logging
import queue
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from app.core.alert import AlertEngine
from app.core.maintenance import parse_window, to_utc_text
from app.core.maintenance_keeper import MaintenanceKeeper
from tests.test_v42_platform_events import SETTINGS, FakeClock, _Recorder, _res, _target

T0 = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
A, B, C, D = (_target(name) for name in "ABCD")
ALL = [A, B, C, D]
OPEN, CLOSE = "【平台事件】", "【平台恢复】"


class PlatformCase(unittest.TestCase):
    """Time is in minutes from T0; every target is checked once a minute."""

    def setUp(self) -> None:
        store = mock.Mock()
        store.load_running_maintenance.return_value = store.load_maintenance_follow_ups.return_value = {}
        self.clock, self.channel, self.minute = FakeClock(), _Recorder(), 0.0
        self.keeper = MaintenanceKeeper(store, logging.getLogger("test"), now=lambda: T0 + timedelta(minutes=self.minute))
        self.engine = AlertEngine(dict(SETTINGS), self.channel, mock.Mock(), event_queue=queue.Queue(),
                                  platform_clock=self.clock, maintenance=self.keeper)
        self.targets, self.windows = [dict(t) for t in ALL], []
        self._apply()

    def _apply(self) -> None:
        self.keeper.configure(self.targets, self.windows, 90)
        self.engine.update_targets_topology(self.targets)

    def _window(self, start: float, end: float, *targets: dict[str, Any]) -> None:
        for number, scope in enumerate(targets or [None]):
            self.windows.append(parse_window({
                "id": f"w{len(self.windows)}-{number}", "scope": "target" if scope else "global",
                "ref": "|".join(scope[k] for k in ("name", "address", "check_type")) if scope else "",
                "start_utc": to_utc_text(T0 + timedelta(minutes=start)), "end_utc": to_utc_text(T0 + timedelta(minutes=end))}))
        self._apply()

    def _run(self, until: float, kinds: str | dict[str, str]) -> None:
        """``kinds``: the result of every check, or by target name (else "ok")."""
        while self.minute < until:
            for target in self.targets:
                kind = kinds if isinstance(kinds, str) else kinds.get(target["name"], "ok")
                self.engine.process(target, _res(kind))
            for _ in range(4):
                self.minute += 0.25
                self.clock.advance(15)
                self.keeper.tick()
                self.engine.tick_platform_events()

    def _sent(self) -> list[str]:
        return [text.split("\n")[0] for text in self.channel.messages]

    def _named(self, message: str) -> str:
        return next(line for line in message.split("\n") if "受影响检查项" in line).split("：")[1]


class PlatformMaintenanceTests(PlatformCase):
    def test_dns_down_in_a_global_window_sends_nothing(self) -> None:
        self._window(5, 60)
        self._run(5, "ok")
        self._run(60, "dns_fail")
        self._run(61, "dns_fail")  # the grace period
        self._run(90, "ok")
        self.assertEqual((self._sent(), self.engine.platform_events.open_events()), ([], []))

    def test_still_down_after_the_window_is_told_once(self) -> None:
        self._window(5, 60)
        self._run(5, "ok")
        self._run(61.5, "dns_fail")
        self.assertEqual(self._sent(), [])
        self._run(75, "dns_fail")
        self.assertEqual(len(self._sent()), 1)
        self.assertEqual((self._sent()[0][:6], self.engine.platform_events.open_events()[0].affected), (OPEN, ("A", "B", "C", "D")))
        self._run(90, "ok")
        self.assertEqual([text[:6] for text in self._sent()], [OPEN, CLOSE])

    def test_g3_all_dns_down_for_10_minutes(self) -> None:
        self._run(5, "ok")
        self._run(15, "dns_fail")
        self._run(30, "ok")
        self.assertEqual([text[:6] for text in self._sent()], [OPEN, CLOSE])

    def test_window_over_part_of_a_shared_event(self) -> None:
        self._window(5, 60, D)
        self._run(5, "ok")
        self._run(20, "dns_fail")
        self.assertEqual([self._named(text) for text in self.channel.messages], ["A、B、C"])
        self._run(62, "dns_fail")
        self._run(70, "dns_fail")
        self.assertEqual(len(self._sent()), 1)  # D joins what is known already
        self._run(90, "ok")
        self.assertEqual(len(self._sent()), 2)

    def test_reported_event_recovers_after_the_window(self) -> None:
        self._run(5, "dns_fail")
        self.assertEqual(len(self._sent()), 1)
        self._window(5, 60)
        self._run(30, "dns_fail")
        self._run(60, "ok")
        self.assertEqual(len(self._sent()), 1)
        self._run(75, "ok")
        self.assertEqual([text[:6] for text in self._sent()], [OPEN, CLOSE])
        self._run(200, "ok")
        self.assertEqual(len(self._sent()), 2)

    def test_reported_event_goes_on_after_the_window(self) -> None:
        self._run(5, "dns_fail")
        self._window(5, 60)
        self._run(75, "dns_fail")
        self.assertEqual([text[:6] for text in self._sent()], [OPEN, OPEN])
        self._run(90, "ok")
        self.assertEqual([text[:6] for text in self._sent()], [OPEN, OPEN, CLOSE])

    def test_undelivered_opening_waits(self) -> None:
        with mock.patch.object(self.channel, "send_markdown", return_value=False):
            self._run(5, "dns_fail")
        self._window(5, 60)
        self._run(60, "ok")
        self._run(90, "ok")
        self.assertEqual(self._sent(), [])

    def test_undelivered_recovery_waits(self) -> None:
        self._run(5, "dns_fail")
        with mock.patch.object(self.channel, "send_markdown", return_value=False):
            self._run(6, "ok")
        self._window(6, 60)
        self._run(60, "ok")
        self.assertEqual(len(self._sent()), 1)
        self._run(75, "ok")
        self.assertEqual([text[:6] for text in self._sent()], [OPEN, CLOSE])

    def test_a_single_check(self) -> None:
        self._window(5, 60, A)
        self._run(5, "ok")
        self._run(60, {"A": "dns_fail"})
        self.assertEqual(self._sent(), [])
        self._run(75, {"A": "dns_fail"})
        self.assertEqual(len(self._sent()), 1)

    def test_the_window_begins_while_the_scheduler_is_paused(self) -> None:
        with mock.patch.object(self.channel, "send_markdown", return_value=False):
            self._run(5, "dns_fail")
        self._window(6, 60)
        self.minute = 20
        self.clock.advance(900)
        self.engine.tick_platform_events(evaluate=False)  # retries only
        self.assertEqual(self._sent(), [])

    def test_different_intervals_are_still_one_fault(self) -> None:
        self.targets = [dict(A), dict(B), dict(C), {**D, "interval": 600}]
        self._window(5, 60)
        self._run(5, "ok")
        self._run(85, "dns_fail")
        self.assertEqual(len(self._sent()), 1)

    def test_baseline_in_maintenance_does_not_hold_the_others(self) -> None:
        b1, b2 = ({**_target(f"G{n}", "ping", f"10.0.0.{n}"), "baseline": True} for n in (1, 2))
        self.targets = [b1, b2, dict(A)]
        self._window(5, 60, b1)
        self._run(5, "ok")
        self._run(20, "timeout")
        alerts = [text for text in self.channel.messages if "网哨告警" in text]
        self.assertEqual({"A" if "：A\n" in text else "G2" if "：G2\n" in text else "?" for text in alerts}, {"A", "G2"})
        self.assertFalse(any(OPEN in text for text in self.channel.messages))

    def test_baselines_going_into_maintenance_release_the_others(self) -> None:
        b1, b2 = ({**_target(f"G{n}", "ping", f"10.0.0.{n}"), "baseline": True} for n in (1, 2))
        self.targets = [b1, b2, dict(A)]
        self._apply()
        self._run(5, "ok")
        self._run(20, "timeout")
        self.assertFalse(any("：A\n" in text for text in self.channel.messages))
        self._window(20, 60, b1, b2)
        self._run(30, "timeout")
        self.assertTrue(any("：A\n" in text for text in self.channel.messages))


class QuietKeysTests(PlatformCase):
    def test_without_a_tick(self) -> None:
        self._window(5, 60, A)
        self.assertEqual(self.keeper.quiet_keys(), frozenset())
        self.minute = 5
        self.assertEqual(len(self.keeper.quiet_keys()), 1)
        self.keeper.tick()
        self.assertIs(self.keeper.quiet_keys(), self.keeper.quiet_keys())
        self.minute = 60.5
        self.assertEqual(len(self.keeper.quiet_keys()), 1)  # grace, though no tick has seen the end
        self.keeper.tick()
        self.assertEqual(len(self.keeper.quiet_keys()), 1)
        self.minute = 62
        self.assertEqual(self.keeper.quiet_keys(), frozenset())

    def test_a_good_result_ends_it(self) -> None:
        self._window(0, 5, A)
        self.keeper.tick()
        self.minute = 5
        self.keeper.tick()
        self.assertEqual(len(self.keeper.quiet_keys()), 1)
        self.engine.process(A, _res("ok"))
        self.assertEqual(self.keeper.quiet_keys(), frozenset())


if __name__ == "__main__":
    unittest.main()
