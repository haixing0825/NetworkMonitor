"""R2.1: a result collected before monitoring stood still, or for a target that has changed since,
has no effect: not on device alerts, the local alarm, platform events, or what counts as current.

Everything runs through MonitorEngine._check_target with a real database, event queue and runtime;
only the checker and the notification channel are controlled. Threads meet at events."""
from __future__ import annotations

import queue
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from app.core import monitor as monitor_module
from app.core.alert import AlertEngine
from app.core.monitor import MonitorEngine
from app.core.runtime import MonitorRuntime
from app.utils.config import DEFAULT_SETTINGS, ConfigManager
from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import _res, _target

A, B = _target("A"), _target("B")
KEY = MonitorDatabase.target_key(A)
ALERT, RECOVERY = "网哨告警", "网哨恢复"


class _Channel:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_markdown(self, content: str) -> bool:
        self.sent.append(content)
        return True


def finish(monitor: MonitorEngine) -> None:
    """Until nothing uses the database any more: Windows does not delete an open file."""
    monitor.shutdown()
    monitor._executor.shutdown(wait=True)
    monitor._platform_executor.shutdown(wait=True)
    for thread in (monitor._thread, monitor._cleanup_thread):
        if thread is not None:
            thread.join(10)


class _Live(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = ConfigManager(root)
        config.ensure_files()
        self.db = MonitorDatabase(root / "data" / "monitor.db")
        self.settings = {**DEFAULT_SETTINGS, "failure_threshold": 3, "cooldown_minutes": 0,
                         "send_recovery_notification": True, "correlation_alert_threshold": 0,
                         "desktop_alert_enabled": True}
        self.channel, self.events = _Channel(), queue.Queue()
        self.engine = AlertEngine(self.settings, self.channel, mock.Mock(), self.db)  # type: ignore[arg-type]
        self.monitor = MonitorEngine([dict(A), dict(B)], self.db, self.engine, self.events, mock.Mock())
        self.addCleanup(finish, self.monitor)
        beep = mock.patch("app.core.runtime.play_alert_beep")
        self.beep = beep.start()
        self.addCleanup(beep.stop)
        self.tray = mock.Mock()
        self.runtime = MonitorRuntime(
            config=config, database=self.db, monitor=self.monitor, alert_engine=self.engine, notifier=mock.Mock(),
            event_queue=self.events, logger=mock.Mock(), targets=[dict(A), dict(B)], settings=self.settings,
            tray=self.tray)
        self._answer: Callable[[], str] = lambda: "ok"
        checker = mock.patch.object(monitor_module.http_check, "check", lambda *_a, **_k: _res(self._answer()))
        checker.start()
        self.addCleanup(checker.stop)

    def _drain(self) -> None:
        while True:
            try:
                self.runtime._handle_event(self.events.get_nowait())
            except queue.Empty:
                return

    def _check(self, kind: str, target: dict[str, Any] = A) -> None:
        self._answer = lambda: kind
        self.monitor._check_target(dict(target), None)
        self._drain()

    def _begin(self, kind: str, target: dict[str, Any] = A, stop: threading.Event | None = None) -> Callable[[], None]:
        """Start a check that hangs in the network; the returned call lets it end with ``kind``."""
        entered, leave = threading.Event(), threading.Event()

        def answer() -> str:
            entered.set()
            self.assertTrue(leave.wait(20))
            return kind

        self._answer = answer
        thread = threading.Thread(target=self.monitor._check_target, args=(dict(target), stop), daemon=True)
        thread.start()
        self.assertTrue(entered.wait(10))
        self._answer = lambda: "ok"

        def end() -> None:
            leave.set()
            thread.join(20)
            self.assertFalse(thread.is_alive())
            self._drain()

        self.addCleanup(leave.set)
        return end

    def _told(self, what: str) -> int:
        return sum(what in text for text in self.channel.sent)

    def _state(self) -> tuple:
        """Everything a result may change, for comparison."""
        device = {k: (s["failures"], s["alerted"]) for k, s in self.engine._states.items()}
        policy = {k: (s["failures"], s["outage_open"]) for k, s in self.runtime._policy._states.items()}
        platform = self.engine.platform_events
        shown = {(t["name"], t["status"]) for t in self.db.get_dashboard_snapshot([A, B])["targets"]}
        return (device, policy, dict(self.engine._slow_streaks), dict(self.engine._latest_status_by_name),
                dict(platform._status), dict(platform._latest), self.runtime.get_state_snapshot()["active_alerts"],
                shown, self._rows(), len(self.channel.sent), self.beep.call_count, self.tray.notify.call_count)

    def _rows(self) -> int:
        return len(self.db.get_target_history(A, hours=24 * 3650, limit=None))

    def _down(self, times: int) -> None:
        for _ in range(times):
            self._check("timeout")

    def _assert_live(self) -> None:
        """New results still open and close a device fault."""
        for _ in range(3):
            self._check("timeout")
        self.assertIn(KEY, self.runtime.get_state_snapshot()["active_alerts"])
        self.assertTrue(self.engine._states[KEY]["alerted"])
        recovered = self._told(RECOVERY)
        self._check("ok")
        self.assertEqual(self._told(RECOVERY), recovered + 1)
        self.assertEqual(self.runtime.get_state_snapshot()["active_alerts"], {})


class StandstillTests(_Live):
    """P1-03: pause, stop and sleep."""

    def _resumed(self) -> None:
        self.monitor.pause()
        self.monitor.resume()

    def _restarted(self) -> None:
        with mock.patch.object(self.monitor, "_run"):
            self.monitor.start()
            self.monitor._thread.join(5)
            self.monitor.stop()
            self.monitor.start()
            self.monitor._thread.join(5)

    def _slept(self) -> None:
        self.monitor._heartbeat = self.monitor.clock() - 3600  # the scheduler has not noticed the wake-up yet

    def _slept_and_noticed(self) -> None:
        self._slept()
        stop = threading.Event()
        walls = iter([0.0, 4000.0])
        with mock.patch.object(monitor_module.time, "time", lambda: next(walls, None) or (stop.set(), 4000.0)[1]), \
                mock.patch.object(self.monitor, "_queue_checks", return_value=[]):
            self.monitor._run(stop)

    def _standstills(self) -> list[Callable[[], None]]:
        return [self.monitor.pause, self._resumed, lambda: (self._resumed(), self._resumed(), self._resumed()),
                self._restarted, self._slept, self._slept_and_noticed]

    def test_third_failure_from_before_opens_nothing(self) -> None:
        for number in range(6):
            with self.subTest(number=number):
                self.setUp()
                self._down(2)
                end = self._begin("timeout")
                self._standstills()[number]()
                before = self._state()
                end()
                self.assertEqual(self._state(), before)
                self.assertEqual(self._told(ALERT), 0)

    def test_success_from_before_closes_nothing(self) -> None:
        for number in range(6):
            with self.subTest(number=number):
                self.setUp()
                self._down(3)
                self.assertEqual((self._told(ALERT), self.beep.call_count), (1, 1))
                end = self._begin("ok")
                self._standstills()[number]()
                before = self._state()
                end()
                self.assertEqual(self._state(), before)
                self.assertEqual(self._told(RECOVERY), 0)
                self.assertIn(KEY, self.runtime.get_state_snapshot()["active_alerts"])

    def test_late_after_a_stop(self) -> None:
        self._down(3)
        with mock.patch.object(self.monitor, "_run"):
            self.monitor.start()
            self.monitor._thread.join(5)
            end = self._begin("ok")
            self.monitor.stop()
        before = self._state()
        end()
        self.assertEqual(self._state(), before)

    def test_check_that_waited_for_a_worker_across_a_pause_counts(self) -> None:
        tasks: list[tuple] = []
        executor = mock.Mock(submit=lambda *args: tasks.append(args) or mock.Mock())
        with mock.patch.object(self.monitor, "_executor", executor):
            self.monitor.check_now("A")
        self._resumed()
        for work, *args in tasks:
            work(*args)
        self.assertEqual(self._rows(), 1)

    def test_no_warning_after_a_pause(self) -> None:
        self.engine.settings = {**self.settings, "slow_warning_threshold_ms": 1, "slow_warning_consecutive": 1}
        slow = {"status": "up", "latency": 900.0, "check_time": "2026-12-21 10:00:00"}
        with self._pause_before(self.engine, "_maybe_send_warning"):
            self.engine.process(A, slow, ticket=self.monitor.gate.issue(A))
        self.assertEqual(self.channel.sent, [])
        self.engine.process(A, slow, ticket=self.monitor.gate.issue(A))
        self.assertEqual(self._told("预警"), 1)

    def test_fault_outlives_the_pause_and_new_results_count(self) -> None:
        self._down(3)
        end = self._begin("ok")
        self._resumed()
        end()
        self._check("ok")  # the first new result is what ends it
        self.assertEqual(self._told(RECOVERY), 1)
        self._assert_live()

    def test_old_result_after_a_new_one(self) -> None:
        for old, new in (("timeout", "ok"), ("ok", "timeout")):
            with self.subTest(old=old):
                self.setUp()
                self._down(2 if old == "timeout" else 3)
                end = self._begin(old)
                self._resumed()
                self._check(new)
                before = self._state()
                end()
                self.assertEqual(self._state(), before)

    def test_several_old_results_late(self) -> None:
        self._down(2)
        ends = []
        for _ in range(3):
            ends.append(self._begin("timeout"))
            self._resumed()
        before = self._state()
        for end in reversed(ends):
            end()
        self.assertEqual(self._state(), before)

    def _pause_before(self, owner: Any, name: str) -> mock._patch:
        """Monitoring is paused at the last moment before ``owner.name`` runs for the first time."""
        real, done = getattr(owner, name), []

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not done:
                done.append(1)
                self._resumed()
            return real(*args, **kwargs)

        return mock.patch.object(owner, name, wrapped)

    def test_pause_right_before_each_step(self) -> None:
        for step in ("save", "queue", "alert", "platform", "device", "desktop"):
            for kind, failures in (("timeout", 2), ("ok", 3)):
                with self.subTest(step=step, kind=kind):
                    self.setUp()
                    self._down(failures)
                    sent, beeps = len(self.channel.sent), self.beep.call_count
                    owner, name = {
                        "save": (self.db, "save_result"), "queue": (self.events, "put"), "alert": (self.engine, "process"),
                        "platform": (self.engine.platform_events, "observe"),
                        "device": (self.engine, "_process_device"),
                        "desktop": (self.runtime, "_handle_result")}[step]
                    rows = self._rows()
                    with self._pause_before(owner, name):
                        self._check(kind)
                    alerting = KEY in self.runtime.get_state_snapshot()["active_alerts"]
                    self.assertEqual((self.beep.call_count, alerting), (beeps, failures == 3))
                    if step in ("alert", "platform") and kind == "ok":
                        self.assertEqual(self.engine.platform_events._status[KEY], "down")
                    if step != "desktop":  # there the device alert came first and rightly so
                        self.assertEqual(len(self.channel.sent), sent)
                    if step == "save":
                        self.assertEqual(self._rows(), rows)

    def test_write_that_waited_for_the_database_across_a_pause(self) -> None:
        self._down(3)
        rows = self._rows()
        blocker = self.db._connect()
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        reached, real = threading.Event(), self.db._connect

        def connect() -> Any:
            con = real()
            reached.set()
            return con

        self._answer = lambda: "ok"
        with mock.patch.object(self.db, "_connect", connect):
            thread = threading.Thread(target=self.monitor._check_target, args=(dict(A), None), daemon=True)
            thread.start()
            self.assertTrue(reached.wait(10))
            self._resumed()
            blocker.rollback()
            thread.join(20)
        self._drain()
        self.assertEqual((self._rows(), self._told(RECOVERY)), (rows, 0))

    def test_scheduled_check_still_queued_when_monitoring_is_paused_does_not_run(self) -> None:
        ran = []
        self._answer = lambda: ran.append(1) or "timeout"
        self.monitor.pause()
        self.monitor._check_target(dict(A), threading.Event())  # as submitted by the scheduler
        self.assertEqual(ran, [])
        self.monitor._check_target(dict(A), None)  # asked for by the user, while paused
        self._drain()
        self.assertEqual((ran, self._rows()), ([1], 1))

    def test_checks_go_on_after_old_ones_were_ignored(self) -> None:
        entered, leave = threading.Event(), threading.Event()

        def answer() -> str:
            entered.set()
            leave.wait(20)
            return "timeout"

        self._answer = answer
        finished = threading.Event()
        real = self.monitor._release_targets

        def release(targets: list) -> None:
            real(targets)
            finished.set()

        with mock.patch.object(self.monitor, "_release_targets", release):
            self.assertEqual(self.monitor.check_now("A"), 1)
            self.assertTrue(entered.wait(10))
            self.assertEqual(self.monitor.check_now("A"), 0)
            self._resumed()
            leave.set()
            self.assertTrue(finished.wait(10))
            self.assertEqual((self.monitor.health()["in_flight"], self._rows()), (0, 0))
            finished.clear()
            self.assertEqual(self.monitor.check_now("A"), 1)
            self.assertTrue(finished.wait(10))
        self.assertEqual(self._rows(), 1)

    def test_manual_check_while_the_scheduler_is_stopped_counts(self) -> None:
        with mock.patch.object(self.monitor, "_run"):
            self.monitor.start()
            self.monitor._thread.join(5)
        self.monitor._heartbeat = self.monitor.clock() - 3600
        self.monitor.stop()
        self._assert_live()


class InspectionTests(_Live):
    def test_old_result_ends_the_run_without_a_verdict(self) -> None:
        run = self.db.create_inspection_run([A, B])
        end = self._begin("timeout", {**A, monitor_module.INSPECTION_RUN_KEY: run})
        self.monitor.pause()
        self.monitor.resume()
        end()
        self._check("ok", {**B, monitor_module.INSPECTION_RUN_KEY: run})
        summary = self.db.get_inspection_run(run)
        self.assertEqual((summary["status"], summary["down"], summary["up"], summary["unknown"], summary["pending"]),
                         ("finished", 0, 1, 1, 0))
        self.assertEqual(self.runtime.get_state_snapshot()["inspection_state"]["status"], "finished")
        self.assertEqual(self._rows(), 0)

    def test_target_deleted_during_the_run(self) -> None:
        run = self.db.create_inspection_run([A])
        end = self._begin("ok", {**A, monitor_module.INSPECTION_RUN_KEY: run})
        self.runtime.update_targets([dict(B)])
        end()
        self.assertEqual(self.db.get_inspection_run(run)["status"], "finished")


class ChangedTargetTests(_Live):
    """P1-03: the target is no longer the one that was checked."""

    def test_target_that_changed_while_it_was_checked(self) -> None:
        changes = {
            "deleted": [B], "disabled": [{**A, "enabled": False}, B],
            "address": [{**A, "address": "https://new.example.com"}, B],
            "type": [{**A, "check_type": "tcp"}, B],
            "what is checked": [{**A, "http_expected_text": "x"}, B],
        }
        for name, targets in changes.items():
            for kind, failures in (("timeout", 2), ("ok", 3)):
                with self.subTest(change=name, kind=kind):
                    self.setUp()
                    self._down(failures)
                    end = self._begin(kind)
                    self.runtime.update_targets([dict(t) for t in targets])
                    before = self._state()
                    end()
                    self.assertEqual(self._state(), before)

    def test_deleted_and_created_again(self) -> None:
        self._down(2)
        end = self._begin("timeout")
        self.runtime.update_targets([dict(B)])
        self.runtime.update_targets([dict(A), dict(B)])
        before = self._state()
        end()
        self.assertEqual(self._state(), before)
        self._check("timeout")
        self.assertEqual(self._rows(), 3)

    def test_parent_that_is_gone_suppresses_nothing(self) -> None:
        child = {**B, "parent": "A"}
        gone = {"disabled": [{**A, "enabled": False}], "deleted": [],
                "address": [{**A, "address": "https://new.example.com"}]}
        for name, rest in gone.items():
            with self.subTest(change=name):
                self.setUp()
                self.runtime.update_targets([dict(A), dict(child)])
                self._down(3)
                self._check("timeout", child)
                self.assertEqual(self._told(ALERT), 1)  # held back: A is down
                self.runtime.update_targets([*rest, dict(child)])
                for _ in range(3):
                    self._check("timeout", child)
                self.assertEqual(self._told(ALERT), 2)

    def test_counting_starts_again_for_a_target_that_was_off(self) -> None:
        for failures, alerts in ((2, 0), (3, 1)):
            with self.subTest(failures=failures):
                self.setUp()
                self._down(failures)
                self.runtime.update_targets([{**A, "enabled": False}, dict(B)])
                self.runtime.update_targets([dict(A), dict(B)])
                self.assertEqual(self.engine._states[KEY]["alerted"], alerts == 1)  # a reported fault stays
                if failures == 2:
                    self._down(2)
                    self.assertEqual((self._told(ALERT), self.beep.call_count), (0, 0))
                    self._down(1)
                    self.assertEqual((self._told(ALERT), self.beep.call_count), (1, 1))
                else:
                    self._check("ok")
                    self.assertEqual(self._told(RECOVERY), 1)

    def test_other_changes_keep_the_result(self) -> None:
        for change in ({"interval": 5}, {"baseline": True}, {"snmp_port": 161, "device_role": "other"}, {}):
            with self.subTest(change=change):
                self.setUp()
                self._down(2)
                end = self._begin("timeout")
                self.runtime.update_targets([{**A, **change}, {**B, "address": "https://other.example.com"}])
                end()
                self.assertEqual((self._told(ALERT), self.beep.call_count), (1, 1))

    def test_alerts_switched_off_while_it_was_checked(self) -> None:
        for change in ({"alert_enabled": False}, {"muted_until": "2099-01-01T00:00:00"}):
            with self.subTest(change=change):
                self.setUp()
                self._down(2)
                end = self._begin("timeout")
                self.runtime.update_targets([{**A, **change}, dict(B)])
                end()
                self.assertEqual(self._told(ALERT), 0)

    def test_queued_check_of_a_deleted_target_does_not_run(self) -> None:
        tasks: list[tuple] = []
        executor = mock.Mock(submit=lambda *args: tasks.append(args) or mock.Mock())
        ran = []
        self._answer = lambda: ran.append(1) or "timeout"
        with mock.patch.object(self.monitor, "_executor", executor):
            self.monitor.check_now("A")
        self.runtime.update_targets([dict(B)])
        for work, *args in tasks:
            work(*args)
        self._drain()
        self.assertEqual((len(tasks), ran, self._rows(), self.channel.sent), (1, [], 0, []))


class RacingTests(_Live):
    def test_pauses_and_results_at_once(self) -> None:
        """Whatever the order, a fault is only opened by three failures that began in turn after a pause
        or before it, and never by one that had been overtaken."""
        stop, accepted = threading.Event(), []
        real = self.engine._reserve_notification

        def reserve(target: dict, result: dict, **more: Any) -> tuple:
            accepted.append((result["epoch"], self.engine.platform_epoch()))
            return real(target, result, **more)

        def check(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {**_res("timeout"), "epoch": self.engine.platform_epoch()}

        def toggle() -> None:
            while not stop.is_set():
                self._pause_and_resume()

        with mock.patch.object(self.engine, "_reserve_notification", reserve), \
                mock.patch.object(monitor_module.http_check, "check", check):
            toggler = threading.Thread(target=toggle, daemon=True)
            toggler.start()
            workers = [threading.Thread(target=lambda t=t: [self.monitor._check_target(dict(t), None) for _ in range(40)])
                       for t in (A, B, A, B)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(60)
            stop.set()
            toggler.join(10)
            for _ in range(3):
                self.monitor._check_target(dict(A), None)
        self.assertTrue(accepted)
        # The decision is made under the engine's lock: at most a pause that began right after it is newer.
        self.assertLessEqual(max(now - then for then, now in accepted), 2)

    def _pause_and_resume(self) -> None:
        self.monitor.pause()
        self.monitor.resume()


if __name__ == "__main__":
    unittest.main()
