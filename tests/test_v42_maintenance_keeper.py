"""What happens when maintenance begins, ends, is edited, or the program was off (V4.2 R3.1, R3.2)."""
from __future__ import annotations

import logging
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.maintenance import Window, parse_window, target_ref
from app.core.maintenance_keeper import MaintenanceKeeper
from app.utils.database import MonitorDatabase

T0 = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
SW1 = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "group": "机房", "interval": 60}
SW2 = {"name": "SW2", "address": "10.0.0.2", "check_type": "ping", "group": "办公", "interval": 300}
K1, K2 = target_ref(SW1), target_ref(SW2)


def window(start: float, end: float, ident: str = "w", **more: Any) -> Window:
    """Start and end in minutes after T0."""
    return parse_window({"id": ident, "scope": "global", "start_utc": (T0 + timedelta(minutes=start)).isoformat(),
                         "end_utc": (T0 + timedelta(minutes=end)).isoformat(), **more})


class KeeperCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = MonitorDatabase(Path(folder.name) / "monitor.db")
        self.now = T0
        self.windows: list[Window] = []
        self.targets = [SW1, SW2]
        self.asked: list[tuple[float, list[str]]] = []
        self.keeper = self._start()

    def _start(self) -> MaintenanceKeeper:
        keeper = MaintenanceKeeper(self.db, logging.getLogger("test"), now=lambda: self.now)
        keeper.recheck = lambda keys: self.asked.append((self._minute(), sorted(keys)))
        keeper.configure(self.targets, self.windows, 90)
        return keeper

    def _minute(self) -> float:
        return (self.now - T0).total_seconds() / 60

    def _set(self, *windows: Window) -> None:
        self.windows = list(windows)
        self.keeper.configure(self.targets, self.windows, 90)

    def _to(self, minute: float) -> None:
        self.now = T0 + timedelta(minutes=minute)
        self.keeper.tick()

    def _phase(self, target: dict[str, Any] = SW1, consumer: str = "webhook") -> str | None:
        phase = self.keeper.phase(target, consumer)
        return phase and phase.name

    def _spans(self, key: str = K1) -> list[tuple[str, str]]:
        spans = self.db.load_maintenance_spans("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z").get(key, [])
        return [(start[11:16], end[11:16]) for start, end in spans]


class KeeperTests(KeeperCase):
    def test_end_creates_one_follow_up_and_two_rechecks(self) -> None:
        self._set(window(10, 60))
        self._to(5)
        self.assertIsNone(self._phase())
        self._to(10)
        self.assertEqual((self._phase(), self.keeper.phase(SW1).until), ("active", T0 + timedelta(minutes=60)))
        self._to(60)
        self.assertEqual((self._phase(), self.asked), ("grace", [(60, [K1, K2])]))
        self.assertEqual(self.db.load_maintenance_follow_ups()[K1], ("2026-12-23T16:00:00Z", "2026-12-23T16:01:30Z"))
        for minute in (60.5, 61, 61.5, 62, 64, 65, 70):
            self._to(minute)
        self.assertEqual(self.asked, [(60, [K1, K2]), (61.5, [K1]), (65, [K2])])  # SW2: one cycle is 5 minutes
        self.assertEqual((self._phase(), self._phase(SW2)), ("due", "due"))
        self.assertEqual(self.keeper.phase(SW1).episode, "2026-12-23T16:00:00Z")

    def test_phase_does_not_wait_for_the_tick(self) -> None:
        self._set(window(10, 60))
        self._to(0)
        self.now = T0 + timedelta(minutes=10)
        self.assertEqual(self._phase(), "active")
        self._to(11)
        self.now = T0 + timedelta(minutes=60, seconds=1)
        self.assertEqual(self._phase(), "grace")

    def test_settled_by_each_consumer(self) -> None:
        self._set(window(0, 10))
        for minute in (0, 10, 12):
            self._to(minute)
        self.keeper.settle(K1, "webhook")
        self._to(12.1)
        self.assertEqual((self._phase(), self._phase(consumer="desktop")), (None, "due"))
        self.assertEqual(list(self.db.load_maintenance_follow_ups()), [K2])
        self.keeper.settle(K1, "desktop")
        self.assertIsNone(self._phase(consumer="desktop"))
        self.keeper.settle(K2)  # it works again: for everybody
        self._to(12.2)
        self.assertEqual((self._phase(SW2), self._phase(SW2, "desktop"), self.db.load_maintenance_follow_ups()), (None, None, {}))

    def test_settling_during_maintenance_changes_nothing(self) -> None:
        self._set(window(0, 10))
        self._to(0)
        self.keeper.settle(K1)
        self.assertEqual(self._phase(), "active")
        self._to(10)
        self.assertEqual(self._phase(), "grace")

    def test_deleting_an_active_window_ends_it_now(self) -> None:
        self._set(window(0, 60))
        self._to(0)
        self._to(20)
        self._set()
        self.assertEqual(self._phase(), "grace")
        self._to(20)
        self.assertEqual((self.asked, self._spans()), ([(20, [K1, K2])], [("15:00", "15:20")]))

    def test_shortened(self) -> None:
        self._set(window(0, 60))
        self._to(0)
        self._set(window(0, 30))
        self._to(5)
        self.assertEqual((self.keeper.phase(SW1).until, self._spans()), (T0 + timedelta(minutes=30), [("15:00", "15:30")]))
        self._to(30)
        self.assertEqual(self._phase(), "grace")

    def test_extended_during_grace_goes_back_to_active(self) -> None:
        self._set(window(0, 10))
        for minute in (0, 10, 11):
            self._to(minute)
        self._set(window(0, 10), window(11, 30, "more"))
        self._to(11)
        self.assertEqual((self._phase(), self.db.load_maintenance_follow_ups()), ("active", {}))
        self._to(30)
        self.assertEqual((self._phase(), self.keeper.phase(SW1).episode), ("grace", "2026-12-23T15:30:00Z"))

    def test_overlap_ends_once(self) -> None:
        self._set(window(0, 60), window(30, 90, "b"), window(90, 100, "c"))
        for minute in (0, 30, 60, 90, 100, 110):
            self._to(minute)
        self.assertEqual([minute for minute, keys in self.asked if len(keys) == 2 or keys == [K1]], [100, 110])
        self.assertEqual(self._spans(), [("15:00", "16:40")])

    def test_only_the_group_in_question(self) -> None:
        self._set(window(0, 10, scope="group", ref="机房"))
        self._to(5)
        self.assertEqual((self._phase(), self._phase(SW2)), ("active", None))
        self._to(10)
        self.assertEqual(self.asked, [(10, [K1])])

    def test_a_disabled_or_removed_target_is_forgotten(self) -> None:
        self._set(window(0, 10))
        for minute in (0, 10):
            self._to(minute)
        self.targets = [{**SW1, "enabled": False}]
        self._set(window(0, 10))
        self._to(11)
        self.assertEqual((self._phase(), self.db.load_maintenance_follow_ups()), (None, {}))
        self._to(20)
        self.assertEqual(self.asked, [(10, [K1, K2])])

    def test_permanent_maintenance(self) -> None:
        self._set(window(-1440, -720, repeat="daily"), window(-720, 0, "b", repeat="daily"))
        self._to(0)
        self.assertEqual((self._phase(), self.keeper.phase(SW1).until), ("active", None))
        self.assertEqual(self.db.load_running_maintenance()[K1][1], "9999-12-31T23:59:59Z")
        self._to(5)
        self._set()
        self._to(5)
        self.assertEqual((self._phase(), self._spans()), ("grace", [("15:00", "15:05")]))


class RestartTests(KeeperCase):
    def _restart(self, minute: float) -> None:
        self.now = T0 + timedelta(minutes=minute)
        self.asked.clear()
        self.keeper = self._start()
        self.keeper.tick()

    def test_restart_inside_overlapping_windows(self) -> None:
        self._set(window(30, 120), window(90, 180, "b"))
        self._to(30)
        self._restart(135)
        self.assertEqual((self._phase(), self.keeper.phase(SW1).until), ("active", T0 + timedelta(minutes=180)))
        self._to(180)
        self.assertEqual((self._phase(), self._spans()), ("grace", [("15:30", "18:00")]))

    def test_ended_while_the_app_was_off(self) -> None:
        self._set(window(0, 30))
        self._to(0)
        self._restart(300)
        self.assertEqual((self._phase(), self.asked, self._spans()), ("grace", [(300, [K1, K2])], [("15:00", "15:30")]))
        self._to(301.5)
        self.assertEqual(self._phase(), "due")

    def test_a_window_that_passed_unseen_is_not_followed_up(self) -> None:
        self._set(window(10, 30))
        self._to(0)
        self._restart(300)
        self.assertEqual((self._phase(), self.asked), (None, []))

    def test_follow_up_survives_a_restart(self) -> None:
        self._set(window(0, 10))
        for minute in (0, 10):
            self._to(minute)
        self._restart(10.5)
        self.assertEqual(self._phase(), "grace")
        self._to(11.5)
        self.assertEqual(self._phase(), "grace")  # anew since the restart
        self._to(12)
        self.assertEqual((self._phase(), self.asked), ("due", [(12, [K1])]))
        self._restart(400)  # far too late, but nobody has been told yet; first see how things are now
        self.assertEqual((self._phase(), self.asked), ("grace", []))
        self._to(401.5)
        self.assertEqual((self._phase(), self.asked), ("due", [(401.5, [K1])]))

    def test_no_follow_up_is_due_before_the_first_tick(self) -> None:
        self._set(window(0, 10))
        for minute in (0, 10, 12):
            self._to(minute)
        self.assertEqual(self._phase(), "due")
        self.keeper.flush()
        self.keeper = self._start()
        self.assertEqual((self._phase(), K1 in self.keeper.quiet_keys()), ("grace", True))
        self.keeper.tick()
        self.assertEqual((self._phase(), K1 in self.keeper.quiet_keys()), ("grace", True))

    def test_clock_set_back(self) -> None:
        self._set(window(0, 60))
        for minute in (0, 60, 60.5):
            self._to(minute)
        self._set()
        self._to(1)  # an hour back
        self.assertEqual(self._phase(), "grace")
        self._to(2.5)
        self.assertEqual(self._phase(), "due")

    def test_clock_set_back_into_the_window(self) -> None:
        self._set(window(0, 60))
        for minute in (0, 60, 60.5, 30):
            self._to(minute)
        self.assertEqual((self._phase(), self.db.load_maintenance_follow_ups()), ("active", {}))
        self._to(60)
        self.assertEqual(self._phase(), "grace")

    def test_rebase_after_a_pause(self) -> None:
        self._set(window(0, 60))
        for minute in (0, 60):
            self._to(minute)
        self.keeper.rebase()
        self._to(200)
        self.assertEqual(self._phase(), "grace")
        self._to(201.5)
        self.assertEqual((self._phase(), self.asked), ("due", [(60, [K1, K2]), (201.5, [K1])]))

    def test_failed_write_is_tried_again(self) -> None:
        self._set(window(0, 60))
        with mock.patch.object(self.db, "save_maintenance", side_effect=OSError("full")) as save, self.assertLogs("test") as logs:
            for second in range(10):
                self._to(second / 60)
        self.assertEqual((save.call_count, len(logs.output)), (1, 1))
        self._to(1)
        self.assertEqual(self._spans(), [("15:00", "16:00")])

    def test_unreadable_store(self) -> None:
        with mock.patch.object(self.db, "load_running_maintenance", side_effect=OSError("gone")), self.assertLogs("test"):
            self.keeper = self._start()
        self._set(window(0, 60))
        self._to(0)
        self.assertEqual(self._phase(), "active")


class SpeedTests(KeeperCase):
    def test_idle_tick_is_cheap(self) -> None:
        self.targets = [{**SW1, "name": f"SW{n}"} for n in range(1000)]
        self._set(*(window(n * 60, n * 60 + 30, f"w{n}", repeat="daily") for n in range(20)),
                  *(window(0, 30, f"t{n}", scope="target", ref=f"SW{n}|10.0.0.1|ping", repeat="weekly", days=[2]) for n in range(30)))
        self._to(5)
        began = time.perf_counter()
        for _ in range(2000):
            self.keeper.tick()
        self.assertLess((time.perf_counter() - began) / 2000, 0.0001)
        began = time.perf_counter()
        for target in self.targets:
            self.keeper.phase(target)
        self.assertLess((time.perf_counter() - began) / 1000, 0.0002)


if __name__ == "__main__":
    unittest.main()
