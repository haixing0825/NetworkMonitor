"""Dashboard snapshot correctness at scale and with the finished-hour cache."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.utils.database import MonitorDatabase


def _targets(count: int) -> list[dict[str, object]]:
    return [
        {"name": f"t{i}", "address": f"10.0.{i // 250}.{i % 250}", "check_type": "ping", "interval": 60}
        for i in range(count)
    ]


def _insert(db: MonitorDatabase, rows: list[tuple[object, ...]]) -> None:
    connection = sqlite3.connect(db.db_path)
    try:
        connection.executemany(
            """INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, check_time)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        connection.commit()
    finally:
        connection.close()


def _uncached_hourly(db: MonitorDatabase, snapshot: dict) -> list[tuple]:
    """Reference aggregate computed straight from SQL, bypassing the cache."""
    connection = sqlite3.connect(db.db_path)
    try:
        rows = connection.execute(
            """SELECT target_name || '|' || target_addr || '|' || check_type,
                substr(check_time, 1, 13) || ':00:00',
                SUM(CASE WHEN status = 'up' THEN 1 ELSE 0 END),
                SUM(CASE WHEN status = 'down' THEN 1 ELSE 0 END), COUNT(*)
            FROM check_history WHERE check_time >= ? AND check_time < ?
            GROUP BY 1, 2""",
            (snapshot["hourly_history"]["window_start"], snapshot["hourly_history"]["window_end_exclusive"]),
        ).fetchall()
    finally:
        connection.close()
    return sorted(rows)


def _snapshot_hourly(snapshot: dict) -> list[tuple]:
    return sorted(
        (b["key"], b["hour_start"], b["up"], b["down"], b["total"]) for b in snapshot["hourly_history"]["buckets"]
    )


class SnapshotScalingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = MonitorDatabase(Path(self._tmp.name) / "monitor.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_snapshot_handles_more_than_a_thousand_targets(self) -> None:
        # Previously a generated OR-chain overflowed SQLite's expression depth
        # limit ("Expression tree is too large (maximum depth 1000)").
        targets = _targets(1500)
        now = datetime(2026, 11, 30, 12, 30, 0)
        _insert(self.db, [
            (t["name"], t["address"], "ping", "up", 1.0, "", (now - timedelta(seconds=30)).isoformat(timespec="seconds"))
            for t in targets
        ])

        snapshot = self.db.get_dashboard_snapshot(targets, now=now)

        self.assertEqual(snapshot["status_counts"], {"total": 1500, "up": 1500, "down": 0, "unknown": 0})
        self.assertEqual(len(snapshot["trends"]), 1500)

    def test_latest_row_wins_per_target(self) -> None:
        targets = _targets(2)
        now = datetime(2026, 11, 30, 12, 30, 0)
        _insert(self.db, [
            ("t0", "10.0.0.0", "ping", "up", 1.0, "", "2026-11-30T12:28:00"),
            ("t0", "10.0.0.0", "ping", "down", None, "timeout", "2026-11-30T12:29:30"),
            ("t1", "10.0.0.1", "ping", "down", None, "x", "2026-11-30T12:28:00"),
            ("t1", "10.0.0.1", "ping", "up", 2.0, "", "2026-11-30T12:29:30"),
        ])

        rows = {row["name"]: row for row in self.db.get_dashboard_snapshot(targets, now=now)["targets"]}

        self.assertEqual(rows["t0"]["status"], "down")
        self.assertEqual(rows["t0"]["error_msg"], "timeout")
        self.assertEqual(rows["t1"]["status"], "up")

    def test_cached_hours_match_uncached_aggregate_across_refreshes(self) -> None:
        targets = _targets(5)
        now = datetime(2026, 11, 30, 12, 30, 0)
        _insert(self.db, [
            (t["name"], t["address"], "ping", "up" if j % 4 else "down", 1.0, "",
             (now - timedelta(minutes=10 * j)).isoformat(timespec="seconds"))
            for t in targets for j in range(150)
        ])

        first = self.db.get_dashboard_snapshot(targets, now=now)
        self.assertEqual(_snapshot_hourly(first), _uncached_hourly(self.db, first))

        # New result in the current hour: cached past hours stay valid and the
        # live hour must pick up the new row.
        _insert(self.db, [("t0", "10.0.0.0", "ping", "down", None, "", "2026-11-30T12:31:00")])
        second = self.db.get_dashboard_snapshot(targets, now=now + timedelta(minutes=2))
        self.assertEqual(_snapshot_hourly(second), _uncached_hourly(self.db, second))

    def test_back_dated_row_invalidates_cached_hour(self) -> None:
        targets = _targets(1)
        now = datetime(2026, 11, 30, 12, 30, 0)
        _insert(self.db, [("t0", "10.0.0.0", "ping", "up", 1.0, "", "2026-11-30T09:15:00")])
        before = self.db.get_dashboard_snapshot(targets, now=now)
        self.assertEqual(_snapshot_hourly(before), [("t0|10.0.0.0|ping", "2026-11-30T09:00:00", 1, 0, 1)])

        _insert(self.db, [("t0", "10.0.0.0", "ping", "down", None, "", "2026-11-30T09:20:00")])
        after = self.db.get_dashboard_snapshot(targets, now=now)

        self.assertEqual(_snapshot_hourly(after), [("t0|10.0.0.0|ping", "2026-11-30T09:00:00", 1, 1, 2)])

    def test_target_set_change_rebuilds_cache(self) -> None:
        now = datetime(2026, 11, 30, 12, 30, 0)
        _insert(self.db, [
            ("t0", "10.0.0.0", "ping", "up", 1.0, "", "2026-11-30T10:10:00"),
            ("t1", "10.0.0.1", "ping", "up", 1.0, "", "2026-11-30T10:10:00"),
        ])
        only_first = self.db.get_dashboard_snapshot(_targets(1), now=now)
        self.assertEqual(len(only_first["hourly_history"]["buckets"]), 1)

        both = self.db.get_dashboard_snapshot(_targets(2), now=now)
        self.assertEqual(len(both["hourly_history"]["buckets"]), 2)


if __name__ == "__main__":
    unittest.main()
