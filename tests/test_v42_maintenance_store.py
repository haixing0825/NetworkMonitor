"""Tables for maintenance and for the notification log (V4.2 R3.2, R3.3)."""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.maintenance import to_utc_text
from app.utils.database import SCHEMA_VERSION, MonitorDatabase

TABLES = ("maintenance_spans", "maintenance_follow_ups", "notification_log")


def note(minutes_ago: float = 0, **more: Any) -> dict[str, Any]:
    sent = (datetime.now() - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
    return {"sent_at": sent, "kind": "alert", "subject": "SW1", "channel": "钉钉", "ok": True, "error": "", **more}


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "monitor.db"
        self.db = MonitorDatabase(self.path)

    def _sql(self, *statements: str) -> list[Any]:
        connection = sqlite3.connect(self.path)
        try:
            rows = [connection.execute(text).fetchall() for text in statements]
            connection.commit()
            return rows
        finally:
            connection.close()

    def test_tables_are_added_to_a_v4_database(self) -> None:
        self.db.save_app_state("probe", "kept")
        identity = self.db.load_app_state()["database_identity"]
        self._sql(*(f"DROP TABLE {name}" for name in TABLES))
        again = MonitorDatabase(self.path)
        for name in TABLES:
            self.assertEqual(self._sql(f"SELECT * FROM {name}"), [[]])
        self.assertEqual((again.get_schema_version(), SCHEMA_VERSION), (4, 4))
        self.assertEqual((again.load_app_state()["database_identity"], again.load_app_state()["probe"]), (identity, "kept"))

    def test_spans_are_updated_in_place(self) -> None:
        self.db.save_maintenance([("a", "2026-12-23T10:00:00Z", "2026-12-23T12:00:00Z", True),
                                  ("b", "2026-12-23T10:00:00Z", "2026-12-23T11:00:00Z", False)], [], [])
        self.assertEqual(self.db.load_running_maintenance(), {"a": ("2026-12-23T10:00:00Z", "2026-12-23T12:00:00Z")})
        self.db.save_maintenance([("a", "2026-12-23T10:00:00Z", "2026-12-23T10:30:00Z", False)], [], [])
        self.assertEqual(self.db.load_running_maintenance(), {})
        load = self.db.load_maintenance_spans
        self.assertEqual(load("2026-12-23T00:00:00Z", "2026-12-24T00:00:00Z"),
                         {"a": [("2026-12-23T10:00:00Z", "2026-12-23T10:30:00Z")],
                          "b": [("2026-12-23T10:00:00Z", "2026-12-23T11:00:00Z")]})
        self.assertEqual(list(load("2026-12-23T10:30:00Z", "2026-12-24T00:00:00Z")), ["b"])
        self.assertEqual(load("2026-12-23T09:00:00Z", "2026-12-23T10:00:00Z"), {})

    def test_follow_ups(self) -> None:
        self.db.save_maintenance([], [("a", "2026-12-23T10:00:00Z", "2026-12-23T10:01:30Z"), ("b", "x", "y")], [])
        self.db.save_maintenance([], [("a", "2026-12-23T11:00:00Z", "2026-12-23T11:01:30Z")], ["b", "unknown"])
        self.assertEqual(self.db.load_maintenance_follow_ups(), {"a": ("2026-12-23T11:00:00Z", "2026-12-23T11:01:30Z")})

    def test_all_or_nothing(self) -> None:
        with self.assertRaises(sqlite3.Error):
            self.db.save_maintenance([("a", "2026-12-23T10:00:00Z", None, True)], [("a", "x", "y")], [])
        self.assertEqual((self.db.load_running_maintenance(), self.db.load_maintenance_follow_ups()), ({}, {}))

    def test_a_window_over_1000_targets(self) -> None:
        spans = [(f"sw{n}|10.0.0.1|ping", "2026-12-23T10:00:00Z", "2026-12-23T12:00:00Z", True) for n in range(1000)]
        began = time.perf_counter()
        self.db.save_maintenance(spans, [], [])
        self.assertLess(time.perf_counter() - began, 0.5)
        self.assertEqual(len(self.db.load_running_maintenance()), 1000)

    def test_notification_log(self) -> None:
        self.db.add_notifications([note(5), note(4, channel="飞书", ok=False, error="timed out")])
        self.db.add_notifications([note(1, kind="recovery")])
        self.db.add_notifications([])
        rows = self.db.list_notifications()
        self.assertEqual([(r["kind"], r["channel"], r["ok"]) for r in rows],
                         [("recovery", "钉钉", True), ("alert", "飞书", False), ("alert", "钉钉", True)])
        self.assertEqual([r["error"] for r in self.db.list_notifications(failed_only=True)], ["timed out"])
        self.assertEqual(len(self.db.list_notifications(limit=1)), 1)

    def test_failures_of_a_day(self) -> None:
        self.assertEqual(self.db.notification_failures(), (0, None))
        self.db.add_notifications([note(25 * 60, ok=False, error="old"), note(20, ok=False, error="new"), note(1)])
        count, last = self.db.notification_failures()
        self.assertEqual((count, last["error"], last["channel"]), (1, "new", "钉钉"))

    def test_cleanup_keeps_what_is_running(self) -> None:
        def utc(days: float) -> str:
            return to_utc_text(datetime.now(timezone.utc) - timedelta(days=days))

        self.db.save_maintenance([("old", utc(50), utc(40), False), ("running", utc(50), utc(40), True),
                                  ("new", utc(50), utc(1), False)], [], [])
        self.db.add_notifications([note(60 * 24 * 40), note(5)])
        self.db.cleanup_history(30)
        self.assertEqual([row[0] for row in self._sql("SELECT target_key FROM maintenance_spans ORDER BY 1")[0]], ["new", "running"])
        self.assertEqual(len(self.db.list_notifications()), 1)


if __name__ == "__main__":
    unittest.main()
