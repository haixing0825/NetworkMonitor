"""Device history charts cover the whole selected window (B1)."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.utils.database import CHART_MAX_POINTS, MonitorDatabase, downsample_history


def _samples(count: int, start: datetime, down_at: set[int] = frozenset()) -> list[dict]:
    return [
        {
            "status": "down" if i in down_at else "up",
            "latency": None if i in down_at else 10.0 + (90.0 if i == 777 else 0.0),
            "check_time": (start + timedelta(minutes=i)).isoformat(timespec="seconds"),
        }
        for i in range(count)
    ]


class DownsampleHistoryTests(unittest.TestCase):
    def test_short_series_is_returned_unchanged(self) -> None:
        records = _samples(50, datetime(2026, 12, 1))
        self.assertEqual(downsample_history(records), records)

    def test_long_series_keeps_full_span_outages_and_spikes(self) -> None:
        start = datetime(2026, 12, 1)
        records = _samples(1440, start, down_at={5, 6, 900, 1439 - 3})
        reduced = downsample_history(records)

        self.assertLessEqual(len(reduced), CHART_MAX_POINTS)
        self.assertEqual(reduced[0], records[0])
        self.assertEqual(reduced[-1], records[-1])
        times = [r["check_time"] for r in reduced]
        self.assertEqual(times, sorted(times), "must stay chronological")
        # Every separate outage remains visible on the chart.
        down_minutes = {
            int((datetime.fromisoformat(r["check_time"]) - start).total_seconds() // 60)
            for r in reduced if r["status"] == "down"
        }
        self.assertTrue(down_minutes & {5, 6})
        self.assertIn(900, down_minutes)
        self.assertIn(1436, down_minutes)
        # The single latency spike is not averaged away.
        self.assertTrue(any(r.get("latency") == 100.0 for r in reduced))


class FullWindowHistoryTests(unittest.TestCase):
    def test_unlimited_history_spans_24_hours_where_limit_400_did_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "m.db")
            target = {"name": "core", "address": "10.0.0.1", "check_type": "ping"}
            start = datetime.now().replace(microsecond=0) - timedelta(hours=24) + timedelta(minutes=10)  # more than the inserts take
            for rec in _samples(1439, start):
                db.save_result(target, {**rec, "error_msg": ""})

            truncated = db.get_target_history(target, hours=24, limit=400)
            full = db.get_target_history(target, hours=24, limit=None)

        def span_hours(rows: list[dict]) -> float:
            first = datetime.fromisoformat(rows[0]["check_time"])
            last = datetime.fromisoformat(rows[-1]["check_time"])
            return (last - first).total_seconds() / 3600

        self.assertLess(span_hours(truncated), 7)  # the old dialog's view
        self.assertEqual(len(full), 1439)
        self.assertGreater(span_hours(full), 23.9)
        self.assertGreater(span_hours(downsample_history(full)), 23.9)


if __name__ == "__main__":
    unittest.main()
