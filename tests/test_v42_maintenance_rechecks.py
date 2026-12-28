"""Checks that do not wait for their turn: after maintenance, and below a device that came back (V4.2 R3.2)."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest import mock

from app.core import monitor as monitor_module
from app.core.maintenance import target_ref
from tests.test_v42_maintenance_alerts import T0, MaintenanceLive
from tests.test_v42_platform_events import _res
from tests.test_v42_stale_results import A, B

KEY_A, KEY_B = target_ref(A), target_ref(B)


class RecheckTests(MaintenanceLive):
    """With the real scheduler thread; the clock of the windows is moved by hand."""

    def setUp(self) -> None:
        super().setUp()
        self.monitor.use_maintenance(self.keeper)
        self.checked: list[str] = []
        checker = mock.patch.object(monitor_module.http_check, "check", self._checker)
        checker.start()
        self.addCleanup(checker.stop)
        self.slow = threading.Event()
        self.slow.set()
        self.addCleanup(self.slow.set)
        self.runtime.update_targets([{**A, "interval": 3600}, {**B, "interval": 3600}])

    def _checker(self, address: str, **_kw: Any) -> dict[str, Any]:
        self.checked.append(address)
        self.slow.wait(10)
        return _res(self._answer())

    def _until(self, what: Callable[[], bool]) -> None:
        end = time.monotonic() + 8
        while not what():
            self.assertLess(time.monotonic(), end, self.checked)
            time.sleep(0.01)

    def _idle(self) -> None:
        self._until(lambda: not self.monitor._inflight)

    def _start(self) -> None:
        self.monitor.start()
        self.addCleanup(self.monitor.stop)
        self._until(lambda: len(self.checked) == 2)
        self._idle()

    def _move(self, minute: float) -> None:
        self.now = T0 + timedelta(minutes=minute)
        self.monitor._wake_event.set()

    def test_recheck_at_the_end_and_at_the_deadline(self) -> None:
        self._windows((0, 60))
        self._answer = lambda: "timeout"
        self._start()
        self._move(60)
        self._until(lambda: len(self.checked) == 4)
        self._idle()
        time.sleep(0.4)
        self.assertEqual((len(self.checked), self.channel.sent), (4, []))
        self._move(119)  # one cycle is an hour here
        time.sleep(0.4)
        self.assertEqual(len(self.checked), 4)
        self._move(120)
        self._until(lambda: len(self.channel.sent) == 2)
        self.assertEqual(len(self.checked), 6)
        self._until(lambda: self.db.load_maintenance_follow_ups() == {})

    def test_in_flight_check_is_followed_by_another(self) -> None:
        self._windows((0, 60))
        self._start()
        self.slow.clear()
        self.monitor.recheck([KEY_A])
        self._until(lambda: len(self.checked) == 3)
        self._move(60)
        self._until(lambda: len(self.checked) == 4)  # B; A is still busy
        self.slow.set()
        self._until(lambda: len(self.checked) == 5)
        self.assertEqual(self.checked.count(A["address"]), 3)

    def test_children_are_checked_when_the_parent_returns(self) -> None:
        self.runtime.update_targets([{**A, "interval": 3600}, {**B, "interval": 3600, "parent": "A"}])
        self._answer = lambda: "timeout"
        self._start()
        for recovered, checks in (("unknown first", 2), ("directly", 2)):
            with self.subTest(recovered):
                self._answer = lambda: "timeout"
                self.monitor.recheck([KEY_A, KEY_B])
                before = len(self.checked)
                self._until(lambda n=before: len(self.checked) == n + 2)
                self._idle()
                if recovered == "unknown first":
                    self._answer = lambda: "dns_fail"
                    self.monitor.recheck([KEY_A])
                    self._until(lambda n=before: len(self.checked) == n + 3)
                    self._idle()
                self._answer = lambda: "ok"
                before = len(self.checked)
                self.monitor.recheck([KEY_A])
                self._until(lambda n=before, more=checks: len(self.checked) == n + more)
                self._idle()
                time.sleep(0.4)
                self.assertEqual(self.checked[before:], [A["address"], B["address"]])

    def test_paused_means_no_recheck(self) -> None:
        self._windows((0, 60))
        self._start()
        self.monitor.pause()
        self._move(70)
        time.sleep(0.5)
        self.assertEqual((len(self.checked), self.keeper.phase(A).name), (2, "grace"))
        self._move(300)
        self._answer = lambda: "timeout"
        self.monitor.resume()
        self._until(lambda: len(self.checked) >= 4)
        self._idle()
        self.assertEqual((self.keeper.phase(A).name, self.channel.sent), ("grace", []))
        self._move(361)
        self._until(lambda: len(self.channel.sent) == 2)

    def test_unknown_keys_are_ignored(self) -> None:
        self._start()
        self.monitor.recheck(["gone|x|ping"])
        time.sleep(0.4)
        self.assertEqual(len(self.checked), 2)

    def test_a_slow_disk_does_not_hold_the_scheduler(self) -> None:
        self._start()
        release, real = threading.Event(), self.db.save_maintenance
        self.addCleanup(release.set)
        with mock.patch.object(self.db, "save_maintenance", side_effect=lambda *a: (release.wait(10), real(*a))[1]) as save:
            self._windows((0, 60))
            self._until(lambda: save.call_count == 1)
            before = self.monitor._heartbeat
            self._until(lambda: self.monitor._heartbeat > before + 0.6)
            self.assertEqual(save.call_count, 1)
            release.set()
            self._until(lambda: len(self.db.load_running_maintenance()) == 2)

    def test_shutdown_stores_what_is_left(self) -> None:
        self._windows((0, 60))
        self.keeper.run_save = lambda job: None
        self.keeper.tick()
        self.assertEqual(self.db.load_running_maintenance(), {})
        self.monitor.shutdown()
        self.assertEqual(len(self.db.load_running_maintenance()), 2)
