"""R2.2: what happened to each check of an open platform event survives a restart, and results
from before a pause, a sleep or a restart never open an event on their own."""
from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from datetime import datetime, timedelta
from typing import Any
from unittest import mock

from app.core import alert as alert_module
from app.core import monitor as monitor_module
from app.core.monitor import MonitorEngine
from tests.test_v42_platform_events import _res, _target
from tests.test_v42_platform_merge import COMMON, P1, P2, _Merge, _single
from tests.test_v42_platform_tick import WEB, A, B, C

D = _target("D")
FOUR = [*WEB, D]


class _Walls(_Merge):
    """The wall clock follows the virtual clock, plus an offset a test may change."""

    def setUp(self) -> None:
        self.offset = timedelta(0)
        case = self

        class Wall(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return datetime(2026, 12, 22) + timedelta(seconds=case.clock.now) + case.offset

        patcher = mock.patch.object(alert_module, "datetime", Wall)
        super().setUp()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.targets = list(FOUR)
        self.engine.update_targets_topology(FOUR)
        self.opened = 0

    def _restart(self) -> None:
        self.opened += len(self._opens())
        self._start(at=self.clock.now - 1000.0)

    def _total(self) -> int:
        return self.opened + len(self._opens())

    def _cycles(self, start: float, end: float, *kinds: str, step: float = 60) -> None:
        t = start
        while t <= end:
            self._at(t, *zip(FOUR, kinds, strict=True))
            t += step


DOWN = ("dns_fail",) * 4
PARTLY = ("dns_fail", "ok", "ok", "ok")


class MemberLifecycleTests(_Walls):
    def _hour(self, *restart_at: float) -> int:
        """The reported timeline, restarted at the given times; returns the open notifications sent."""
        self._at(0, *zip(FOUR, DOWN, strict=True))
        for t in range(60, 3600, 60):
            for moment in restart_at:
                if t - 60 < moment <= t:
                    self.clock.now = 1000.0 + moment
                    self._restart()
            self._at(t, *zip(FOUR, PARTLY, strict=True))
        for moment in restart_at:
            if moment > 3540:
                self.clock.now = 1000.0 + moment
                self._restart()
        self._cycles(3600, 4200, *DOWN)
        return self._total()

    def test_new_outage_after_a_long_partial_recovery_is_notified_with_and_without_restarts(self) -> None:
        for restarts in ((), (3590,), (200, 3590), (30, 90, 400, 1000, 3585, 3590), tuple(range(90, 3600, 100))):
            with self.subTest(restarts=restarts):
                self.setUp()
                self.assertEqual(self._hour(*restarts), 2)  # the first outage and the new one
                self.assertEqual(self._rules(), [COMMON])

    def test_wall_clock_jumps_do_not_hide_it(self) -> None:
        for jump in (-7200, -3590, 86400):
            with self.subTest(jump=jump):
                self.setUp()
                self._at(0, *zip(FOUR, DOWN, strict=True))
                self._cycles(60, 3540, *PARTLY)
                self.offset = timedelta(seconds=jump)
                self._restart()
                self._cycles(3600, 4200, *DOWN)
                self.assertEqual(self._total(), 2)

    def test_clock_set_back_does_not_let_other_checks_join_silently(self) -> None:
        for jump in (-3500, -7200):
            with self.subTest(jump=jump):
                self.setUp()
                others = [_target(name) for name in ("E", "F", "G")]
                self._use(*WEB, *others)
                for t in range(0, 3600, 60):
                    self._at(t, *[(x, "dns_fail") for x in WEB], *[(x, "ok") for x in others])
                self.offset = timedelta(seconds=jump)
                self._restart()
                for t in range(3610, 4200, 60):
                    self._at(t, *[(x, "dns_fail") for x in (*WEB, *others)])
                self.assertEqual(self._total(), 2)

    def test_time_paused_is_no_recovery(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._at(60, *zip(FOUR, PARTLY, strict=True))
        self.engine.restart_platform_wait()
        self._at(3600, *zip(FOUR, PARTLY, strict=True))
        self._cycles(3660, 4000, *DOWN)
        self.assertEqual(self._total(), 1)

    def test_check_first_seen_failing_after_a_pause_is_news(self) -> None:
        self._use(*WEB, D)
        self._at(0, *[(x, "dns_fail") for x in WEB], (D, "ok"))
        self.clock.now += 7190
        self.engine.restart_platform_wait()  # resumed; nobody knows how D did meanwhile
        for t in range(7200, 8000, 60):
            self._at(t, *[(x, "dns_fail") for x in FOUR])
        self.assertTrue(any("受影响检查项**：D" in m for m in self._opens()), self._opens())

    def test_progress_is_stored_on_exit(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        for t in (60, 120, 170):
            self._at(t, *zip(FOUR, PARTLY, strict=True))
        self.clock.now = 1190.0
        for x in (B, C, D):  # results after the last timed check
            self.engine.process(x, _res("ok"))
        self.engine.stop_platform_events()
        state = self.db.list_platform_events(open_only=True)[0]["state"]
        self.assertEqual(sorted(state["left"].values()), ["B", "C", "D"])

    def test_restart_after_the_new_outage_repeats_nothing(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._cycles(60, 3540, *PARTLY)
        self._cycles(3600, 3660, *DOWN)
        for start in (3720, 4320, 4920):
            self._restart()
            self._cycles(start, start + 540, *DOWN)
        self.assertEqual((self._total(), self._rules()), (2, [COMMON]))

    def test_a_fault_that_never_ended_stays_one_through_restarts(self) -> None:
        for jump in (0, -7200, 86400):
            with self.subTest(jump=jump):
                self.setUp()
                self._at(0, *zip(FOUR, DOWN, strict=True))
                for start in range(60, 6000, 600):
                    self._cycles(start, start + 540, *DOWN)
                    self.offset += timedelta(seconds=jump)
                    self._restart()
                self._cycles(6060, 6600, *DOWN)
                self.assertEqual((self._total(), self._rules(), self._closes()), (1, [COMMON], []))

    def test_restart_before_the_recovery_has_lasted(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._cycles(60, 120, *PARTLY)  # only 60 s of working results: may still be flapping
        self._restart()
        self.clock.now += 3000  # being off is not being well
        self._cycles(3180, 3600, *DOWN)
        self.assertEqual((self._total(), self._rules()), (1, [COMMON]))

    def test_short_flapping_is_silent_with_and_without_restarts(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self._at(0, *zip(FOUR, DOWN, strict=True))
                for n, t in enumerate(range(60, 3600, 60)):
                    self._at(t, *[(x, "ok" if (n + i) % 4 == 0 else "dns_fail") for i, x in enumerate(FOUR)])
                    if restart and n % 7 == 3:
                        self._restart()
                self.assertEqual((self._total(), self._rules()), (1, [COMMON]))

    def test_all_recovered_after_a_restart_names_everyone(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._cycles(60, 600, *PARTLY)
        self._restart()
        self._cycles(660, 900, "ok", "ok", "ok", "ok")
        self.assertEqual((self._rules(), len(self._closes())), ([], 1))
        self.assertIn("A、B、C、D", self._closes()[0])

    def test_member_that_left_no_longer_keeps_the_event_open(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._cycles(60, 600, *PARTLY)
        self._at(660, (B, "dns_fail"), (A, "ok"))
        self.assertEqual(self._rules(), [])
        self.assertIn("仍无法采集**：B", self._closes()[0])

    def test_disabled_check_is_no_member_when_it_comes_back(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._use(A)
        self._cycles_of(A, 60, 3540)
        self._use(*FOUR)
        self._cycles(3600, 4200, *DOWN)
        self.assertEqual(self._total(), 2)

    def _cycles_of(self, target: dict[str, Any], start: float, end: float) -> None:
        for t in range(int(start), int(end) + 1, 60):
            self._at(t, (target, "dns_fail"))

    def test_rows_without_member_state_keep_their_members(self) -> None:
        for strip in (("left", "recovering"), ("left", "recovering", "keys", "causes", "since", "age")):
            with self.subTest(strip=strip):
                self.setUp()
                self._at(0, *zip(FOUR, DOWN, strict=True))
                con = sqlite3.connect(self.db.db_path)
                row_id, detail = con.execute("SELECT id, detail_json FROM platform_events WHERE closed_at IS NULL").fetchone()
                stored = {k: v for k, v in json.loads(detail).items() if k not in strip}
                con.execute("UPDATE platform_events SET detail_json = ? WHERE id = ?", (json.dumps(stored), row_id))
                con.commit()
                con.close()
                self._restart()
                self._cycles(60, 600, *DOWN)
                self.assertEqual((self._total(), self._rules()), (1, [COMMON]))
                self._cycles(660, 900, "ok", "ok", "ok", "ok")
                self.assertEqual(self._rules(), [])

    def test_writes_stay_few(self) -> None:
        writes = []
        for name in ("open_platform_event", "update_platform_event", "close_platform_event"):
            real = getattr(self.db, name)
            setattr(self.db, name, lambda *a, _r=real, **k: (writes.append(1), _r(*a, **k))[1])
        self._start()
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._cycles(60, 7200, *PARTLY)
        self.assertLess(len(writes), 12)


class PauseTests(_Walls):
    def _b_waiting(self) -> None:
        self._use(*WEB, P1, P2)
        for t in range(0, 50, 10):
            self._at(t, (A, "dns_fail"))
        for t in range(50, 100, 10):
            self._at(t, (B, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))

    def _pause(self, start: float, end: float) -> None:
        t = start
        while t < end:
            self.clock.now = 1000.0 + t
            self.engine.tick_platform_events(evaluate=False)
            t += 5

    def test_nothing_new_is_opened_from_results_before_the_pause(self) -> None:
        self._b_waiting()
        self._pause(100, 600)
        self._at(600)
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))
        self._at(601, (A, "ok"), (B, "ok"))
        self.assertEqual((self._rules(), len(self._opens()), len(self._closes())), ([], 1, 1))
        self.assertIn("A", self._closes()[0])

    def test_still_failing_after_the_pause_is_reported(self) -> None:
        self._b_waiting()
        self._pause(100, 600)
        for t in range(601, 760, 10):
            self._at(t, (B, "dns_fail"))
        self.assertIn(_single(B), self._rules())
        self.assertEqual(len(self._opens()), 2)

    def test_check_without_a_new_result_stays_silent(self) -> None:
        self._b_waiting()
        self._pause(100, 600)
        for t in range(601, 900, 10):
            self._at(t, (C, "ok"))
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))

    def test_common_cause_is_not_completed_by_results_from_before(self) -> None:
        self._at(0, (A, "dns_fail"), (B, "dns_fail"))
        self._pause(5, 20)
        self._at(20, (C, "dns_fail"))
        self.assertEqual(self._rules(), [])
        self._at(30, (A, "dns_fail"), (B, "dns_fail"))
        self.assertEqual(self._rules(), [COMMON])

    def test_repeated_short_pauses(self) -> None:
        self._b_waiting()
        for t in range(100, 400, 20):
            self._pause(t, t + 15)
            self._at(t + 15)
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))

    def test_open_event_and_its_undelivered_notification_live_on(self) -> None:
        self.notifier.fail = True
        self._at(0, *[(x, "dns_fail") for x in WEB])
        self.notifier.fail = False
        self._pause(5, 70)
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))
        self._at(70)
        self._at(80, *[(x, "dns_fail") for x in WEB])
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))

    def test_baselines_are_not_all_down_by_an_old_result(self) -> None:
        b1, b2 = ({**_target(f"G{i}", "ping", f"192.168.1.{i}"), "baseline": True} for i in (1, 2))
        self._use(b1, b2)
        self._at(0, (b1, "timeout"))
        self._pause(5, 600)
        self._at(600, (b2, "timeout"))
        self.assertEqual(self._rules(), [])
        self._at(610, (b1, "timeout"))
        self.assertEqual(self._rules(), ["baseline:all"])

    def test_result_collected_before_the_pause_and_arriving_after_it_is_ignored(self) -> None:
        self._b_waiting()
        old = self.engine.platform_epoch()
        self.engine.restart_platform_wait()
        self.clock.now += 600
        self.engine.process(B, _res("dns_fail"), epoch=old)
        self.engine.process(A, _res("ok"), epoch=old)
        self.engine.tick_platform_events()
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))
        self.engine.process(A, _res("ok"), epoch=self.engine.platform_epoch())
        self.assertEqual(self._rules(), [])


class EpochTests(_Walls):
    """The scheduler tells the platform rules when a check began."""

    def _monitor(self) -> MonitorEngine:
        monitor = MonitorEngine(list(WEB), self.db, self.engine, self.events, mock.Mock())
        self.addCleanup(monitor.shutdown)
        return monitor

    def _late(self, between) -> None:
        """A check of A that is under way while ``between`` happens."""
        monitor = self._monitor()
        entered, leave = threading.Event(), threading.Event()

        def check(*_args, **_kwargs):
            entered.set()
            leave.wait(10)
            return _res("dns_fail")

        with mock.patch.object(monitor_module.http_check, "check", check):
            thread = threading.Thread(target=monitor._check_target, args=(A, None))
            thread.start()
            self.assertTrue(entered.wait(5))
            between(monitor)
            leave.set()
            thread.join(10)

    def test_check_under_way_across_a_pause_or_a_sleep_does_not_count(self) -> None:
        def slept(monitor: MonitorEngine) -> None:
            monitor._heartbeat = monitor.clock() - 3600  # the scheduler has not noticed the wake-up yet

        for between in (lambda m: m.pause(), lambda m: (m.pause(), m.resume()), slept):
            self._late(between)
            self.assertEqual(self.engine.platform_events._latest, {})
        self._late(lambda m: None)
        self.assertEqual(list(self.engine.platform_events._latest.values()), ["dns_fail"])

    def test_scheduler_restarts_the_wait_when_it_wakes_up(self) -> None:
        monitor, before = self._monitor(), self.engine.platform_epoch()
        stop = threading.Event()
        walls = iter([0.0, 0.0, 4000.0])

        def wall() -> float:
            value = next(walls, None)
            if value is None:
                stop.set()
                return 4000.0
            return value

        monitor.clock = lambda: 0.0
        with mock.patch.object(monitor_module.time, "time", wall), mock.patch.object(monitor, "_queue_checks", return_value=[]):
            monitor._run(stop)
        self.assertGreater(self.engine.platform_epoch(), before)

    def test_starting_again_after_a_stop_is_a_new_stretch(self) -> None:
        monitor = self._monitor()
        with mock.patch.object(monitor, "_run"):
            monitor.start()
            monitor._thread.join(5)
            monitor.stop()
            before = self.engine.platform_epoch()
            monitor.start()
        self.assertGreater(self.engine.platform_epoch(), before)

    def test_epoch_changes_before_checks_are_dispatched_again(self) -> None:
        monitor, seen = self._monitor(), []
        monitor.pause()
        real = self.engine.restart_platform_wait
        with mock.patch.object(self.engine, "restart_platform_wait", lambda: (seen.append(monitor.is_paused), real())):
            monitor.resume()
        self.assertEqual((seen, monitor.is_paused), ([True], False))


class CauseTests(_Walls):
    def test_new_outage_next_to_an_old_failure_is_one_event(self) -> None:
        others = [_target(f"E{i}") for i in range(4)]
        self._use(A, B, C, *others)
        for t in range(0, 7200, 60):
            self._at(t, (A, "dns_fail"), *[(x, "ok") for x in (B, C, *others)])
        self.assertEqual(len(self._opens()), 1)
        self._at(7200, (A, "dns_fail"), (B, "dns_fail"), (C, "dns_fail"))
        for t in range(7230, 8000, 60):
            self._at(t, *[(x, "dns_fail") for x in (A, B, C, *others)])
        self.assertEqual((len(self._opens()), self._rules()), (2, [COMMON]))

    def test_causes_in_turns_are_one_event_each(self) -> None:
        for interval in (60, 115, 120, 300, 600):
            with self.subTest(interval=interval):
                self.setUp()
                self._use(A, B, C)
                for n in range(20):
                    if n == 10:
                        self.clock.now += 700
                        self.engine.restart_platform_wait()
                    self._at(n * interval + 700 * (n >= 10), *[(x, ("dns_fail", "internal")[n % 2]) for x in WEB])
                self.assertEqual((len(self._opens()), self._closes()), (2, []))
                self.assertEqual(set(self._rules()), {COMMON, "common:internal:http"})
                self._at(20 * interval + 700, *[(x, "ok") for x in WEB])
                self.assertEqual((self._rules(), len(self._closes())), ([], 2))

    def test_lasting_change_of_the_cause_ends_the_first_event(self) -> None:
        self._use(A, B, C)
        self._at(0, *[(x, "dns_fail") for x in WEB])
        for t in range(60, 400, 60):
            self._at(t, *[(x, "internal") for x in WEB])
        self.assertEqual((len(self._opens()), self._rules()), (2, ["common:internal:http"]))
        self.assertIn("仍无法采集**：A、B、C", self._closes()[0])

    def test_pause_does_not_end_an_event_whose_cause_changed(self) -> None:
        self._use(A, B, C)
        self._at(0, *[(x, "dns_fail") for x in WEB])
        self._at(60, *[(x, "permission") for x in WEB])
        self.clock.now += 600
        self.engine.restart_platform_wait()
        self.engine.tick_platform_events()
        self.assertEqual(self._closes(), [])

    def _names_only(self) -> None:
        con = sqlite3.connect(self.db.db_path)
        for row_id, detail in con.execute("SELECT id, detail_json FROM platform_events").fetchall():
            stored = json.loads(detail)
            names = stored["affected"] if isinstance(stored, dict) else stored
            con.execute("UPDATE platform_events SET detail_json = ? WHERE id = ?", (json.dumps(names), row_id))
        con.commit()
        con.close()
        self._restart()

    def test_names_only_row_does_not_leave_a_second_open_row(self) -> None:
        self._at(0, *zip(FOUR, DOWN, strict=True))
        self._names_only()
        self._cycles(60, 3600, *PARTLY)
        self._cycles(3660, 3900, *DOWN)
        self.assertEqual(len(self.db.list_platform_events(open_only=True)), 1)
        self._restart()
        self._cycles(3960, 4200, *DOWN)
        self.assertEqual(self._total(), 2)
        self._cycles(4260, 4300, "ok", "ok", "ok", "ok")
        self.assertEqual((self._rules(), self.db.list_platform_events(open_only=True)), ([], []))

    def test_names_only_row_does_not_swallow_a_later_failure(self) -> None:
        for t in range(0, 7200, 60):
            if t == 60:
                self._names_only()
            self._at(t, *[(x, "dns_fail") for x in WEB], (D, "ok"))
        for t in range(7200, 8000, 60):
            self._at(t, *[(x, "dns_fail") for x in FOUR])
        self.assertTrue(any("受影响检查项**：D" in m for m in self._opens()), self._opens())


if __name__ == "__main__":
    unittest.main()
