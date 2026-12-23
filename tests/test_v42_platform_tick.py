"""R2.1/R2.2: waits and notification retries of platform events run on time without new results.

The scheduler loop ticks the platform events every few seconds on its own single worker.
Everything about time here uses a virtual clock.
"""
from __future__ import annotations

import logging
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from app.core import monitor as monitor_module
from app.core.alert import AlertEngine
from app.core.monitor import MonitorEngine
from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import _LOG, SETTINGS, FakeClock, _Recorder, _res, _target

A, B, C = WEB = [_target(name) for name in ("A", "B", "C")]


class _Timeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = MonitorDatabase(Path(self._tmp.name) / "monitor.db")
        self.targets = list(WEB)
        self._start()

    def _start(self, at: float = 0) -> None:
        """One process start over the same database; ``at`` continues the timeline."""
        self.notifier, self.clock, self.events = _Recorder(), FakeClock(), queue.Queue()
        self.clock.now = 1000.0 + at
        self.engine = AlertEngine(dict(SETTINGS), self.notifier, _LOG, state_store=self.db,
                                  event_queue=self.events, platform_clock=self.clock)
        self.engine.update_targets_topology(self.targets)
        self.sent_at: list[float] = []
        send = self.notifier.send_markdown

        def timed(content: str) -> bool:
            ok = send(content)
            if ok:
                self.sent_at.append(self.clock.now - 1000.0)
            return ok

        self.notifier.send_markdown = timed

    def _run(self, until: float, results: dict[float, list[tuple[dict[str, Any], str]]] | None = None,
             step: float = 5) -> None:
        """Advance to ``until``; at every step the results due come in, then the timed check runs."""
        due = sorted((results or {}).items())
        while self.clock.now - 1000.0 < until:
            self.clock.now += step
            while due and due[0][0] <= self.clock.now - 1000.0:
                for target, kind in due.pop(0)[1]:
                    self.engine.process(target, _res(kind))
            self.engine.tick_platform_events()

    def _rules(self) -> list[str]:
        return [e.rule_key for e in self.engine.platform_events.open_events()]

    def _opens(self) -> list[str]:
        return [m for m in self.notifier.messages if m.startswith("【平台事件】")]

    def _closes(self) -> list[str]:
        return [m for m in self.notifier.messages if m.startswith("【平台恢复】")]


class WaitExpiryTests(_Timeline):
    def test_mixed_intervals_alert_when_the_wait_ends(self) -> None:
        self.engine.process(A, _res("dns_fail"))  # t=0; B and C report every 300 s
        self._run(330, {90: [(A, "dns_fail")], 180: [(A, "dns_fail")], 270: [(A, "ok")], 299: [(B, "ok"), (C, "ok")]})
        self.assertEqual(len(self._opens()), 1)
        self.assertEqual(self.sent_at[0], 210)  # 120 s after the condition first held at t=90
        self.assertEqual(self.sent_at[1:], [270])
        self.assertEqual(self._rules(), [])

    def test_expiry_needs_no_result_at_all(self) -> None:
        self.engine.process(A, _res("dns_fail"))
        self.engine.process(A, _res("dns_fail"))
        self._run(115)
        self.assertEqual(self.notifier.messages, [])
        self._run(600)
        self.assertEqual((self.sent_at, self._rules()), ([120], ["unknown:global"]))

    def test_condition_gone_during_the_wait_cancels_it(self) -> None:
        self.engine.process(A, _res("dns_fail"))
        self.engine.process(A, _res("dns_fail"))
        self._run(600, {100: [(A, "ok")]})
        self.assertEqual(self.notifier.messages, [])
        self.engine.process(A, _res("dns_fail"))  # a new failure waits from the start again
        self.engine.process(A, _res("dns_fail"))
        self._run(715)
        self.assertEqual(self.notifier.messages, [])

    def test_real_device_fault_is_not_delayed_by_the_wait(self) -> None:
        device = _target("Core", "ping", "10.0.0.1")
        self.targets.append(device)
        self.engine.update_targets_topology(self.targets)
        self.engine.process(A, _res("dns_fail"))
        self.engine.process(A, _res("dns_fail"))
        self.assertEqual([self.engine.process(device, _res("timeout")) for _ in range(3)], [None, None, "alert"])


    def test_real_device_fault_goes_out_before_platform_notifications(self) -> None:
        device = _target("Core", "ping", "10.0.0.1")
        others = [_target(f"X{i}", kind, f"x{i}") for i in range(6) for kind in ("http", "tcp", "ping")]
        self.engine.settings = {**SETTINGS, "failure_threshold": 1, "aggregate_min_checks": 50,
                                "unknown_escalate_cycles": 2, "unknown_escalate_percent": 100}
        self.engine.update_targets_topology([*others, device])
        self.notifier.fail = True
        for target in others * 2:
            self.engine.process(target, _res("dns_fail"))
        self._run(130)
        self.assertGreater(len(self._rules()), 10)
        self.clock.advance(60)
        self.notifier.fail = False
        self.assertEqual(self.engine.process(device, _res("timeout")), "alert")
        self.assertIn("Core", self.notifier.messages[0])
        self.assertLessEqual(len(self.notifier.messages), 2)  # the backlog is the timer's job
        self.engine.tick_platform_events()
        self.assertEqual(len(self._opens()), len(self._rules()))

    def test_restart_during_a_baseline_outage_stays_silent(self) -> None:
        b1, b2 = ({**_target(f"B{i}", "ping", f"192.168.1.{i}"), "baseline": True} for i in (1, 2))
        device = _target("D", "ping", "10.0.0.50")
        self.targets = [b1, b2, device]
        self.engine.update_targets_topology(self.targets)
        for target in (b1, b2):
            self.engine.process(target, _res("timeout"))
        self._start(at=20)
        self.engine.tick_platform_events()
        for _ in range(4):
            self.assertIsNone(self.engine.process(device, _res("timeout")))
        self.engine.process(b1, _res("timeout"))
        self.engine.process(b2, _res("timeout"))
        self._run(300)
        self.assertEqual((self.notifier.messages, self._rules()), ([], ["baseline:all"]))
        self.engine.process(b1, _res("ok"))
        self.assertEqual((len(self._closes()), self._rules()), (1, []))


class RetryTests(_Timeline):
    def _outage(self) -> None:
        for target in WEB:
            self.engine.process(target, _res("dns_fail"))

    def test_failed_notification_is_retried_after_a_minute_without_results(self) -> None:
        self.notifier.fail = True
        self._outage()
        self._run(55)
        self.assertEqual(self.notifier.attempts, 1)
        self.notifier.fail = False
        self._run(600)
        self.assertEqual((self.sent_at, self.notifier.attempts), ([60], 2))

    def test_undelivered_event_is_retried_after_a_restart_without_results(self) -> None:
        self.notifier.fail = True
        self._outage()
        self._start(at=20)
        self._run(600)
        self.assertEqual(self.sent_at, [80])  # one retry interval after the restart
        self._start(at=600)  # delivered: a further restart stays silent
        self._run(1200)
        self.assertEqual(self.notifier.attempts, 0)

    def test_delivery_that_could_not_be_saved_is_saved_later(self) -> None:
        with mock.patch.object(self.db, "mark_platform_event_notified", side_effect=OSError("locked")):
            self._outage()
        self.assertEqual([r["open_notified"] for r in self.db.list_platform_events()], [False])
        self.engine.tick_platform_events()
        self.assertEqual([r["open_notified"] for r in self.db.list_platform_events()], [True])

    def test_event_that_could_not_be_saved_is_saved_later(self) -> None:
        with mock.patch.object(self.db, "open_platform_event", side_effect=OSError("locked")):
            self._outage()
        self.assertEqual(self.db.list_platform_events(), [])
        self.engine.tick_platform_events()
        self.assertEqual([(r["rule_key"], r["open_notified"]) for r in self.db.list_platform_events()],
                         [("common:dns_fail:http", True)])

    def test_paused_monitoring_retries_but_does_not_judge(self) -> None:
        self.engine.process(A, _res("dns_fail"))
        self.engine.process(A, _res("dns_fail"))
        for _ in range(60):
            self.clock.advance(5)
            self.engine.tick_platform_events(evaluate=False)
        self.assertEqual(self._rules(), [])
        self._run(400)
        self.assertEqual(self._rules(), [])  # results from before the pause prove nothing now
        self._run(515, {405: [(A, "dns_fail")]})  # still failing: the wait starts over
        self.assertEqual(self._rules(), [])
        self._run(530)
        self.assertEqual((self._rules(), self.sent_at), (["unknown:global"], [525]))


class ConcurrencyTests(_Timeline):
    def test_slow_delivery_is_not_sent_twice_and_holds_no_lock(self) -> None:
        entered, leave, sent = threading.Event(), threading.Event(), []

        def slow(content: str) -> bool:
            sent.append(content)
            entered.set()
            return leave.wait(10)

        self.notifier.send_markdown = slow
        worker = threading.Thread(target=lambda: [self.engine.process(t, _res("dns_fail")) for t in WEB])
        worker.start()
        self.assertTrue(entered.wait(5))
        self.clock.advance(300)
        ticker = threading.Thread(target=lambda: [self.engine.tick_platform_events() for _ in range(3)])
        ticker.start()
        ticker.join(5)
        self.assertFalse(ticker.is_alive())  # neither the state lock nor the ordering lock is held while sending
        self.assertFalse(self.engine._platform_io_lock.locked())
        leave.set()
        worker.join(5)
        self.assertEqual(len(sent), 1)
        self.assertEqual([r["open_notified"] for r in self.db.list_platform_events()], [True])

    def test_results_and_ticks_from_many_threads_make_one_event(self) -> None:
        for round_number in range(5):
            barrier = threading.Barrier(8)

            def work(index: int, gate: threading.Barrier = barrier) -> None:
                gate.wait()
                for step in range(6):
                    if index < 6:
                        self.engine.process(WEB[(index + step) % 3], _res("dns_fail"))
                    else:
                        self.engine.tick_platform_events()

            threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertEqual(self._rules(), ["common:dns_fail:http"])
            self.assertEqual(len(self._opens()), round_number + 1)
            for target in WEB:
                self.engine.process(target, _res("ok"))
            rows = self.db.list_platform_events()
            self.assertTrue(all(r["closed_at"] and r["open_notified"] for r in rows), rows)
            self.assertEqual(len(rows), round_number + 1)


class _Inline:
    """Executor stand-in: runs the job at once."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)

    def shutdown(self, **_kwargs) -> None:
        pass


class SchedulerTests(unittest.TestCase):
    def _monitor(self, alert_engine: Any = None) -> MonitorEngine:
        alert_engine = alert_engine or mock.Mock(settings={})
        monitor = MonitorEngine([], mock.Mock(load_app_state=lambda: {}), alert_engine, queue.Queue(),
                                logging.getLogger("test_v42_platform_tick"))
        self.addCleanup(monitor.shutdown)
        return monitor

    def test_ticks_on_schedule_and_tells_when_paused(self) -> None:
        monitor = self._monitor()
        monitor._platform_executor = _Inline()
        for now in range(100, 121):
            monitor._tick_platform_if_due(float(now))
        tick = monitor.alert_engine.tick_platform_events
        self.assertEqual([c.kwargs for c in tick.call_args_list], [{"evaluate": True}] * 5)
        monitor.pause()
        monitor._tick_platform_if_due(200.0)
        self.assertEqual(tick.call_args.kwargs, {"evaluate": False})
        tick.side_effect = RuntimeError("boom")  # logged; the next tick still runs
        with self.assertLogs("test_v42_platform_tick", "ERROR"):
            monitor._tick_platform_if_due(300.0)
        tick.side_effect = None
        monitor._tick_platform_if_due(400.0)
        self.assertEqual(tick.call_count, 8)

    def test_a_tick_stuck_in_delivery_blocks_nothing_and_does_not_pile_up(self) -> None:
        monitor = self._monitor()
        entered, leave = threading.Event(), threading.Event()
        monitor.alert_engine.tick_platform_events.side_effect = lambda **_: (entered.set(), leave.wait(10))
        monitor._tick_platform_if_due(100.0)
        self.assertTrue(entered.wait(5))
        started = time.monotonic()
        for now in range(110, 400, 10):
            monitor._tick_platform_if_due(float(now))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(monitor.alert_engine.tick_platform_events.call_count, 1)
        self.assertEqual(monitor._platform_executor._work_queue.qsize(), 0)
        self.assertEqual(monitor._executor._work_queue.qsize(), 0)  # the check pool is not involved
        leave.set()
        monitor._platform_executor.shutdown(wait=True)

    def _tick_threads(self) -> int:
        return sum(t.name.startswith("platform-tick") for t in threading.enumerate())

    def test_one_thread_across_start_pause_resume_stop_and_none_after_shutdown(self) -> None:
        before = self._tick_threads()
        with mock.patch.object(monitor_module, "PLATFORM_TICK_SECONDS", 0.05):
            monitor = self._monitor()
            tick = monitor.alert_engine.tick_platform_events
            for _ in range(3):
                deadline = time.monotonic() + 5
                while not monitor.start() and time.monotonic() < deadline:
                    time.sleep(0.05)
                monitor.start()  # a second start is a no-op
                monitor.pause()
                monitor.resume()
                count = tick.call_count
                while tick.call_count < count + 2 and time.monotonic() < deadline:
                    monitor._wake_event.set()
                    time.sleep(0.02)
                self.assertGreaterEqual(tick.call_count, count + 2)
                self.assertEqual(self._tick_threads(), before + 1)
                monitor.stop()
                monitor._thread.join(5)
            count = tick.call_count
            time.sleep(0.2)
            self.assertEqual(tick.call_count, count)  # stopped: no more ticks
            monitor.shutdown()
            deadline = time.monotonic() + 5
            while self._tick_threads() > before and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(self._tick_threads(), before)
        monitor._tick_platform_if_due(float("1e12"))  # after exit: ignored, no exception

    def test_waking_from_sleep_restarts_the_wait_and_skips_the_grace_period(self) -> None:
        monitor = self._monitor()
        monitor._platform_executor = _Inline()
        with mock.patch.object(monitor_module, "detect_sleep_resume", side_effect=[True] + [False] * 1000), \
                mock.patch.object(monitor_module, "PLATFORM_TICK_SECONDS", 0.01):
            monitor.start()
            deadline = time.monotonic() + 5
            while not monitor.alert_engine.restart_platform_wait.called and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)
            monitor.stop()
            monitor._thread.join(5)
        monitor.alert_engine.restart_platform_wait.assert_called_once()
        monitor.alert_engine.tick_platform_events.assert_not_called()

    def test_sleep_does_not_count_as_waiting(self) -> None:
        clock, notifier = FakeClock(), _Recorder()
        engine = AlertEngine(dict(SETTINGS), notifier, _LOG, platform_clock=clock)
        engine.update_targets_topology(WEB)
        engine.process(A, _res("dns_fail"))
        engine.process(A, _res("dns_fail"))
        clock.advance(8 * 3600)
        engine.restart_platform_wait()
        engine.tick_platform_events()
        engine.process(A, _res("dns_fail"))
        clock.advance(119)
        engine.tick_platform_events()
        self.assertEqual(notifier.messages, [])
        clock.advance(1)
        engine.tick_platform_events()
        self.assertEqual(len(notifier.messages), 1)


if __name__ == "__main__":
    unittest.main()
