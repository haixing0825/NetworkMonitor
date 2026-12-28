"""One device, asked by one of us at a time: the inspection borrows it from the regular checks (Task 4)."""
from __future__ import annotations

import logging
import queue
import threading
import time
import unittest
from unittest import mock

from app.core import monitor as monitor_module
from app.core.monitor import MonitorEngine
from app.utils.database import MonitorDatabase


def device(name: str = "核心", address: str = "10.0.0.1", port: int = 161, **changes):
    return {"name": name, "address": address, "check_type": "snmp", "snmp_port": port, "enabled": True, "interval": 3600, **changes}


CORE, OTHER = device(), device("接入", "10.0.0.2")
KEY = MonitorDatabase.target_key(CORE)


class LeaseCase(unittest.TestCase):
    targets = [CORE, OTHER]

    def setUp(self):
        self.database = mock.Mock()
        self.database.load_app_state.return_value = {}
        alerts = mock.Mock(settings={"failure_threshold": 3})
        self.engine = MonitorEngine(list(self.targets), self.database, alerts, queue.Queue(), logging.getLogger("test.lease"))
        self.addCleanup(self.engine.shutdown)

    def lease(self, target=CORE, timeout_s=0.0, **options):
        return self.engine.lease_target(target, timeout_s=timeout_s, **options)

    def can_lease(self, target=CORE) -> bool:
        with self.lease(target) as got:
            return got

    def assert_free(self):
        self.assertEqual((self.engine._leased, self.engine._leased_endpoints), (set(), set()))


class LeaseTests(LeaseCase):
    def test_regular_check_skipped_during_lease_requeues_immediately_on_release(self):
        for label, ask in (("scheduler", lambda: self.engine._reserve_targets([CORE.copy()])),
                           ("check_now", lambda: self.engine.check_now("核心"))):
            with self.subTest(label):
                self.engine._next_run[KEY] = time.monotonic() + 3600
                with self.lease() as got:
                    self.assertTrue(got)
                    self.assertFalse(ask())
                    self.assertIn(KEY, self.engine._recheck)
                    self.assertIn(KEY, self.engine._regular_waiting)
                    self.assertEqual(self.engine._inflight, set())
                    self.engine._wake_event.clear()
                self.assertNotIn(KEY, self.engine._next_run)
                self.assertNotIn(KEY, self.engine._recheck)
                self.assertTrue(self.engine._wake_event.is_set())
                self.assert_free()
                self.engine._release_targets(self.engine._reserve_targets([CORE.copy()]))

    def test_nothing_is_made_due_when_nobody_waited(self):
        due = time.monotonic() + 3600
        self.engine._next_run[KEY] = due
        self.assertTrue(self.can_lease())
        self.assertEqual(self.engine._next_run[KEY], due)

    def test_inspection_cannot_reacquire_while_regular_waiting(self):
        with self.lease():
            self.engine._reserve_targets([CORE.copy()])
        self.assertFalse(self.can_lease())
        reserved = self.engine._reserve_targets([CORE.copy()])
        self.assertEqual(self.engine._regular_waiting, set())
        self.assertFalse(self.can_lease())  # now it is being checked
        self.engine._release_targets(reserved)
        self.assertTrue(self.can_lease())

    def test_endpoint_mutex_blocks_two_targets_sharing_same_ip_port(self):
        twin = device("核心-备用名", " 10.0.0.1 ", "161")
        with self.lease() as first:
            self.assertTrue(first)
            self.assertFalse(self.can_lease(twin))
            self.assertFalse(self.can_lease())
            self.assertTrue(self.can_lease(device("另一端口", port=1161)))
            self.assertTrue(self.can_lease(OTHER))
        self.assertTrue(self.can_lease(twin))

    def test_the_endpoint_is_shared_with_the_regular_checks_too(self):
        twin = device("核心-备用名")
        with self.lease():
            self.assertEqual(self.engine._reserve_targets([twin]), [])
        self.assertFalse(self.can_lease())  # the twin waits for the same device
        reserved = self.engine._reserve_targets([twin])
        self.assertFalse(self.can_lease())
        self.engine._release_targets(reserved)
        self.assertTrue(self.can_lease())

    def test_other_kinds_of_checks_of_the_same_address_are_not_held_up(self):
        ping = {"name": "核心 ping", "address": "10.0.0.1", "check_type": "ping"}
        with self.lease():
            self.assertEqual(len(self.engine._reserve_targets([ping])), 1)

    def test_a_damaged_port_does_not_end_the_scheduler(self):
        self.assertEqual(len(self.engine._reserve_targets([device("坏", "10.0.0.9", "abc")])), 1)

    def test_lease_always_releases_on_exception(self):
        with self.assertRaises(RuntimeError), self.lease():
            raise RuntimeError
        self.assert_free()

    def test_a_lease_that_was_not_given_releases_nothing(self):
        with self.lease():
            self.assertFalse(self.can_lease())
            self.assertEqual(self.engine._leased, {KEY})

    def test_the_lease_survives_a_change_of_the_callers_target(self):
        target = CORE.copy()
        with self.lease(target):
            target.update(name="改名", address="10.9.9.9")
        self.assert_free()

    def test_waiting_ends_with_the_time_or_with_the_program(self):
        reserved = self.engine._reserve_targets([CORE.copy()])
        begin = time.monotonic()
        with self.lease(timeout_s=0.2, poll_interval_s=0.02) as got:
            self.assertFalse(got)
        self.assertGreaterEqual(time.monotonic() - begin, 0.2)

        timer = threading.Timer(0.1, self.engine._release_targets, [reserved])
        timer.start()
        with self.lease(timeout_s=5, poll_interval_s=0.02) as got:
            self.assertTrue(got)

        self.engine._reserve_targets([CORE.copy()])
        begin = time.monotonic()
        threading.Timer(0.1, self.engine.shutdown).start()
        with self.lease(timeout_s=30, poll_interval_s=10) as got:
            self.assertFalse(got)
        self.assertLess(time.monotonic() - begin, 5)
        self.assertFalse(self.can_lease(OTHER))  # not after the end either

    def test_a_target_that_is_gone_or_disabled_does_not_wait_for_ever(self):
        for targets in ([OTHER], [{**CORE, "enabled": False}, OTHER]):
            with self.subTest(targets=targets):
                self.engine.update_targets([CORE, OTHER])
                with self.lease():
                    self.engine._reserve_targets([CORE.copy()])
                    self.engine.update_targets(targets)
                self.assertTrue(self.can_lease())
                self.assertEqual((self.engine._regular_waiting, self.engine._recheck), (set(), set()))

    def test_a_pause_does_not_leave_anyone_waiting(self):
        with self.lease():
            self.engine.check_now("核心")
        self.engine.pause()
        self.assertTrue(self.can_lease())

    def test_the_lock_is_never_held_while_someone_else_is_called(self):
        # runtime._lock -> monitor._lock is the order everywhere; the other way round would be a deadlock.
        with self.lease():
            self.assertFalse(self.engine._lock.locked())
            self.engine.check_now("核心")
        self.assertEqual(self.database.mock_calls, [])

    def test_only_one_of_many_gets_it(self):
        inside, most = 0, 0
        guard = threading.Lock()

        def work():
            nonlocal inside, most
            with self.lease(timeout_s=10, poll_interval_s=0.005) as got:
                self.assertTrue(got)
                with guard:
                    inside += 1
                    most = max(most, inside)
                time.sleep(0.01)
                with guard:
                    inside -= 1

        threads = [threading.Thread(target=work) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((most, inside), (1, 0))
        self.assert_free()


class WithTheSchedulerTests(LeaseCase):
    def test_the_regular_check_runs_right_after_the_lease(self):
        checked = threading.Event()

        def check(*_args, **_options):
            checked.set()
            return {"status": "up", "latency": 1.0, "check_time": "2026-12-28T08:00:00", "error_msg": "", "detail": ""}

        with mock.patch.object(monitor_module.snmp_check, "check", check):
            with self.lease():
                self.engine.start()
                limit = time.monotonic() + 5
                while KEY not in self.engine._regular_waiting and time.monotonic() < limit:
                    time.sleep(0.01)
                self.assertIn(KEY, self.engine._regular_waiting)
                while OTHER["name"] in str(self.engine._inflight) and time.monotonic() < limit:
                    time.sleep(0.01)
                checked.clear()
                self.assertFalse(checked.wait(0.5))  # its interval is an hour, and the device is lent
            self.assertTrue(checked.wait(3))
            self.engine.stop()


class WakeGraceTests(LeaseCase):
    def test_the_grace_after_a_sleep_is_visible(self):
        self.assertFalse(self.engine.is_in_wake_grace())
        self.engine._wake_grace_until = time.monotonic() + 5
        self.assertTrue(self.engine.is_in_wake_grace())
        self.engine._wake_grace_until = time.monotonic() - 1
        self.assertFalse(self.engine.is_in_wake_grace())

    def test_a_sleep_that_the_scheduler_has_not_noticed_yet_counts(self):
        self.engine._heartbeat = self.engine.clock() - 3600
        self.assertTrue(self.engine.is_in_wake_grace())

    def test_the_scheduler_opens_the_grace(self):
        with mock.patch.object(monitor_module, "detect_sleep_resume", side_effect=[True] + [False] * 10_000):
            self.engine.start()
            limit = time.monotonic() + 5
            while self.engine._wake_grace_until == 0 and time.monotonic() < limit:
                time.sleep(0.01)
            self.assertGreater(self.engine._wake_grace_until, time.monotonic() + 10)
            self.engine.stop()


if __name__ == "__main__":
    unittest.main()
