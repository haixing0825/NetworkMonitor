"""History, figures and the dashboard go by the check, not by its present name (V4.2 R4.1)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any

from app.core.identity import reconcile
from app.utils.database import MonitorDatabase
from tests.test_v42_identity import IdentityCase

SW = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "interval": 60, "enabled": True}


class CacheTests(IdentityCase):
    def test_read_while_it_changes(self) -> None:
        (sw,) = reconcile([dict(SW)], self.db.load_identity(), "2026-12-23T10:00:00").targets
        self.db.apply_identity(reconcile([sw], self.db.load_identity(), "2026-12-23T10:00:00"))
        real = self.db.load_identity

        def slow() -> Any:
            known = real()
            self.db.load_identity = real  # type: ignore[method-assign]
            self.db.apply_identity(reconcile([{**sw, "name": "X"}], known, "2026-12-23T11:00:00"))
            return known
        self.db.load_identity = slow  # type: ignore[method-assign]
        self.db.keys_now()
        self.assertEqual(self.db.keys_now(), {sw["check_id"]: "X|10.0.0.1|ping"})


class HistoryTests(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.end = datetime.now().replace(second=0, microsecond=0)
        self.start = self.end - timedelta(minutes=60)

    def _at(self, minute: float) -> str:
        return (self.start + timedelta(minutes=minute)).isoformat(timespec="seconds")

    def _set(self, minute: float, *targets: dict[str, Any]) -> list[dict[str, Any]]:
        """The configuration as it is saved at that minute."""
        plan = reconcile(list(targets), self.db.load_identity(), self._at(minute))
        self.db.apply_identity(plan)
        return plan.targets

    def _run(self, target: dict[str, Any], first: int, last: int, status: str = "up", *, ids: bool = True) -> None:
        if not ids:
            target = {key: value for key, value in target.items() if key != "check_id"}
        for minute in range(first, last):
            self.db.save_result(target, {"status": status, "check_time": self._at(minute), "latency": 1.0, "error_msg": "x"})

    def _figures(self, target: dict[str, Any]) -> tuple[int, int, int, int]:
        """Seconds up and down, results in the history and in the trend of the overview."""
        key = MonitorDatabase.target_key(target)
        stats, shares = self.db.get_report_stats([target], start=self.start, end=self.end)
        self.assertEqual(self.db.get_time_shares([target], start=self.start, end=self.end), shares)
        history = self.db.get_target_history(target, hours=2, limit=None)
        self.assertEqual(stats[key]["total"], len(history))
        self.assertEqual([row["check_time"] for row in history], sorted(row["check_time"] for row in history))
        trend = {row["key"]: row for row in self.db.get_dashboard_snapshot([target], now=self.end)["trends"]}
        self.assertLessEqual(set(trend), {key})
        return round(shares[key].up), round(shares[key].down), len(history), trend[key]["total"] if key in trend else 0

    def _status(self, target: dict[str, Any]) -> tuple[str, str]:
        (row,) = self.db.get_dashboard_snapshot([target], now=self.end)["targets"]
        return row["name"], row["status"]

    def test_over_new_names_and_addresses(self) -> None:
        (sw,) = self._set(0, SW)
        self._run(sw, 0, 20, ids=False)  # from before there were ids
        (renamed,) = self._set(20, {**sw, "name": "核心"})
        self._run(renamed, 20, 40, "down")
        self.assertEqual(self._figures(renamed), (1200, 1200 + 60, 40, 40))
        (moved,) = self._set(40, {**renamed, "address": "10.0.0.2"})
        self._run(moved, 40, 60)
        self.assertEqual(self._figures(moved), (2400, 1200, 60, 60))
        (back,) = self._set(60, {**moved, "name": "SW1", "address": "10.0.0.1"})  # a key it had before
        self.assertEqual(self._figures(back), (2400, 1200, 60, 60))

    def test_status_after_a_change(self) -> None:
        (sw,) = self._set(0, SW)
        self._run(sw, 50, 60)
        (renamed,) = self._set(60, {**sw, "name": "核心"})
        self.assertEqual(self._status(renamed), ("核心", "up"))
        (moved,) = self._set(60, {**renamed, "address": "10.0.0.2"})
        self.assertEqual(self._status(moved), ("核心", "unknown"))  # nothing is known about that address

    def test_overview_follows_at_once(self) -> None:
        (sw,) = self._set(0, SW)
        self._run(sw, 0, 30)
        self.assertEqual(self._figures(sw)[3], 30)
        (renamed,) = self._set(30, {**sw, "name": "核心"})
        self.assertEqual(self._figures(renamed)[3], 30)

    def test_swapped(self) -> None:
        one, two = self._set(0, SW, {**SW, "name": "SW2", "address": "10.0.0.2"})
        self._run(one, 0, 30, ids=False)
        self._run(two, 0, 30, "down", ids=False)
        one, two = self._set(30, {**one, "name": two["name"], "address": two["address"]},
                             {**two, "name": one["name"], "address": one["address"]})
        self._run(one, 30, 60)
        self._run(two, 30, 60, "down")
        self.assertEqual((self._figures(one), self._figures(two)), ((3600, 0, 60, 60), (0, 3600, 60, 60)))

    def test_another_device_under_the_same_key(self) -> None:
        for ids in (False, True):
            with self.subTest(ids=ids):
                (sw,) = self._set(0, SW)
                self._run(sw, 0, 30, "down", ids=ids)
                self._set(30)
                (new,) = self._set(31, SW)
                self.assertNotEqual(new["check_id"], sw["check_id"])
                self.assertEqual((self._figures(new), self._status(new)), ((0, 0, 0, 0), ("SW1", "unknown")))
                self._run(new, 31, 60)
                self.assertEqual(self._figures(new), (29 * 60, 0, 29, 29))
                connection = sqlite3.connect(self.path)
                for table in ("check_history", "assets", "checks", "identity_aliases"):
                    connection.execute(f"DELETE FROM {table}")
                connection.commit()
                connection.close()
                self.db = MonitorDatabase(self.path)

    def test_first_failures_of_the_day(self) -> None:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        (sw,) = self._set(0, SW)
        for minute, target in ((1, sw), (2, self._set(1, {**sw, "name": "核心"})[0])):
            self.db.save_result(target, {"status": "down", "check_time": (today + timedelta(minutes=minute)).isoformat()})
        self.assertEqual(self.db.get_first_failures(today.date()), {"核心|10.0.0.1|ping": (today + timedelta(minutes=1)).isoformat()})

    def test_targets_without_ids_read_as_before(self) -> None:
        self._run(SW, 0, 60, ids=False)
        self.assertEqual(self._figures(SW), (3600, 0, 60, 60))

    def test_a_new_name_makes_the_figures_no_slower(self) -> None:
        """The whole history of a renamed target was read for its first and for its last result."""
        (sw,) = self._set(-1, SW)
        self._run(sw, 0, 3)
        for name in ("X", "Y"):
            (sw,) = self._set(5, {**sw, "name": name})
        real, plans = self.db._connect, []

        def connect() -> sqlite3.Connection:
            connection = real()
            connection.set_trace_callback(lambda sql: plans.append(sql) if ("MIN(check_time)" in sql or "MAX(check_time)" in sql) else None)
            return connection
        self.db._connect = connect  # type: ignore[method-assign]
        self.db.get_time_shares([sw], start=self.start, end=self.end)
        self.assertGreaterEqual(len(plans), 6)
        self.assertEqual([sql for sql in plans if "UNION" in sql], [])

    def test_first_failure_of_the_day(self) -> None:
        self.start = datetime.combine(datetime.now().date(), datetime.min.time())
        self._run(SW, 1, 2, "down", ids=False)  # before the upgrade
        (sw,) = self._set(5, SW)
        (sw,) = self._set(10, {**sw, "name": "Z"})
        self.assertEqual(self.db.get_first_failures(), {"Z|10.0.0.1|ping": self._at(1)})
        (other,) = self._set(20, {**SW, "name": "neu", "address": "n"})
        (other,) = self._set(30, {**other, "name": "Z", "address": "10.0.0.1"})
        self._run(other, 40, 41, "down")
        self.assertEqual(self.db.get_first_failures(), {"Z|10.0.0.1|ping": self._at(40)})
