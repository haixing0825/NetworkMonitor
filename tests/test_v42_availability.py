"""Availability by time: what was observed, what is unknown, what was maintenance (V4.2 R3.3)."""
from __future__ import annotations

import csv
import io
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.availability import NO_DATA, Shares, describe, mean_summary, percent_text
from app.core.daily_report import build_daily_report
from app.core.maintenance import to_utc_text
from app.core.ops_reports import build_ops_report_data, render_html_ops_report
from app.utils import database as database_module
from app.utils.database import MonitorDatabase
from tests.test_local_tools_and_data_api import ToolsDataHarness

SW1 = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "interval": 60}
KEY = MonitorDatabase.target_key(SW1)


class ShareCase(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime.now().replace(microsecond=0)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "monitor.db"
        self.db = MonitorDatabase(self.path)

    def _at(self, minute: float) -> datetime:
        """Minutes from the start of a period of 100 minutes that ends now."""
        return self.now - timedelta(minutes=100 - minute)

    def _results(self, *parts: tuple[float, float, str], target: dict[str, Any] = SW1, step: float = 1) -> None:
        connection = sqlite3.connect(self.path)
        for start, end, status in parts:
            minute = start
            while minute < end:
                connection.execute(
                    "INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) VALUES (?, ?, ?, ?, ?)",
                    (target["name"], target["address"], target["check_type"], status, self._at(minute).isoformat()))
                minute += step
        connection.commit()
        connection.close()

    def _saved(self, target: dict[str, Any], *results: tuple[float, str]) -> None:
        """Through the real writer, with the interval the target has then."""
        for minute, status in results:
            self.db.save_result(target, {"status": status, "check_time": self._at(minute).isoformat()})

    def test_a_new_interval_leaves_the_past_alone(self) -> None:
        self._saved(SW1, *((minute, "up") for minute in range(10)), (10, "down"))  # then the program was off
        before = self.db.get_time_shares([SW1], start=self._at(0), end=self._at(100))[KEY]
        slow = {**SW1, "interval": 3600}
        after = self.db.get_time_shares([slow], start=self._at(0), end=self._at(100))[KEY]
        self.assertEqual((before.up, before.down, after), (600, 120, before))
        self._saved(slow, (30, "up"))
        for target in (slow, {**SW1, "interval": 5}):
            shares = self.db.get_time_shares([target], start=self._at(0), end=self._at(100))[KEY]
            self.assertEqual((shares.up, shares.down), (600 + 70 * 60, 120))
        # A period, and a report, that begin in the middle of a long cycle
        for shares in (self.db.get_time_shares([SW1], start=self._at(90), end=self._at(100)),
                       self.db.get_report_stats([SW1], start=self._at(90), end=self._at(100))[1]):
            self.assertEqual((shares[KEY].up, shares[KEY].total), (600, 600))

    def _maintenance(self, *spans: tuple[float, float], key: str = KEY) -> None:
        self.db.save_maintenance([(key, to_utc_text(self._at(a).astimezone()), to_utc_text(self._at(b).astimezone()), False)
                                  for a, b in spans], [], [])

    def _shares(self, target: dict[str, Any] = SW1, start: float = 0, end: float = 100) -> Shares:
        return self.db.get_time_shares([target], start=self._at(start), end=self._at(end))[MonitorDatabase.target_key(target)]

    def _percent(self, shares: Shares) -> tuple[Any, ...]:
        return (shares.coverage, shares.observed_availability, shares.clear_availability, shares.unknown_share, shares.maintenance_share)


class ShareTests(ShareCase):
    def test_contract_example(self) -> None:
        self._results((0, 40, "up"), (40, 50, "down"), (50, 100, "unknown"))
        self.assertEqual(self._percent(self._shares()), (50.0, 80.0, 80.0, 50.0, 0.0))

    def test_a_result_counts_for_two_cycles_at_most(self) -> None:
        self._results((0, 1, "up"), (50, 51, "down"))
        shares = self._shares()
        self.assertEqual((shares.up, shares.down, shares.unknown, shares.total), (120, 120, 5760, 6000))

    def test_slow_cycles_have_no_gap(self) -> None:
        slow = {**SW1, "interval": 600}
        self._results((0, 100, "up"), step=10, target=slow)
        self.assertEqual(self._percent(self._shares(slow))[:2], (100.0, 100.0))

    def test_period_borders(self) -> None:
        self._results((0, 60, "up"), (60, 100, "down"))
        shares = self._shares(start=30.5, end=90.5)
        self.assertEqual((shares.up, shares.down, shares.total), (29.5 * 60, 30.5 * 60, 3600))

    def test_maintenance_is_a_union(self) -> None:
        self._results((0, 60, "up"), (60, 100, "down"))
        self._maintenance((50, 80), (70, 90), (90, 95))
        shares = self._shares()
        self.assertEqual((shares.maintenance, shares.up_clear, shares.down_clear), (45 * 60, 50 * 60, 5 * 60))
        self.assertEqual(self._percent(shares), (100.0, 60.0, 90.91, 0.0, 45.0))

    def test_all_in_maintenance_is_no_data(self) -> None:
        self._results((0, 100, "down"))
        self._maintenance((0, 100))
        shares = self._shares()
        self.assertEqual((shares.observed_availability, shares.clear_availability), (0.0, None))
        self.assertIn(f"扣除维护后 {NO_DATA}", describe(shares))

    def test_never_checked(self) -> None:
        self._maintenance((0, 50))
        self.assertEqual(self._percent(self._shares()), (None,) * 5)

    def test_new_target_counts_from_its_first_result(self) -> None:
        self._results((90, 100, "up"))
        self._maintenance((80, 95))
        shares = self._shares()
        self.assertEqual((shares.total, shares.coverage, shares.maintenance), (600, 100.0, 300))

    def test_only_unknown(self) -> None:
        self._results((0, 100, "unknown"))
        self.assertEqual(self._percent(self._shares()), (0.0, None, None, 100.0, 0.0))

    def test_clock_set_back(self) -> None:
        self._results((0, 100, "up"), (40, 50, "up"))
        self.assertEqual(self._shares().up, 6000)

    def test_fallback_gives_the_same(self) -> None:
        self._results((0, 30, "up"), (31.5, 60, "down"), (64, 80, "unknown"), (80, 97, "up"))
        self._maintenance((20, 33), (70, 85))
        expected = self._shares()
        with mock.patch.object(database_module, "_HAS_WINDOW_FUNCTIONS", False):
            self.assertEqual(self._shares(), expected)

    def test_disabled_targets_do_not_count_in_the_mean(self) -> None:
        off = {**SW1, "name": "旧SW", "enabled": False}
        self._results((0, 100, "up"))
        self._results((0, 10, "up"), target=off)
        data = build_ops_report_data(self.db, [SW1, off], days=7)
        self.assertEqual((data["overall"]["coverage"], [t["enabled"] for t in data["targets"]]), (100.0, [True, False]))
        self.assertIn("旧SW（已停用）", render_html_ops_report(data))

    def test_an_outage_does_not_disappear_in_the_mean(self) -> None:
        rows = [{"availability": 99.99}, *({"availability": 100.0} for _ in range(99))]
        self.assertEqual(mean_summary(rows)["availability"], 99.99)
        self.assertEqual(mean_summary(rows[1:])["availability"], 100.0)

    def test_window_stats_do_not_load_rows(self) -> None:
        self._results((0, 100, "up"))
        self._maintenance((10, 20))
        fetched: list[int] = []
        real = self.db._connect

        def connect() -> sqlite3.Connection:
            connection = real()
            connection.row_factory = lambda _cursor, row: (fetched.append(1), row)[1]
            return connection

        with mock.patch.object(self.db, "_connect", connect):
            self._shares()
        self.assertLess(len(fetched), 12)

    def test_percent_text(self) -> None:
        self.assertEqual([percent_text(v) for v in (None, 0.0, 99.5, 100.0)], [NO_DATA, "0.00%", "99.50%", "100.00%"])

    def test_an_outage_never_rounds_to_100(self) -> None:
        shares = Shares(total=10_000_000, up=9_999_999, down=1, maintenance=0, up_clear=9_999_999, down_clear=1)
        self.assertEqual((shares.observed_availability, shares.unknown_share), (99.99, 0.0))


class ReportTests(ShareCase):
    def test_monthly_report(self) -> None:
        silent = {**SW1, "name": "SW2"}
        self._results((0, 40, "up"), (40, 50, "down"), (50, 100, "unknown"))
        self._maintenance((40, 50))
        data = build_ops_report_data(self.db, [SW1, silent], days=1)
        row, empty = (next(r for r in data["targets"] if r["name"] == name) for name in ("SW1", "SW2"))
        self.assertAlmostEqual(row["availability"], 80, delta=0.7)
        self.assertAlmostEqual(row["coverage"], 50, delta=1.1)
        self.assertEqual((row["clear_availability"], empty["availability"], empty["coverage"]), (100.0, None, None))
        self.assertEqual(data["overall_availability"], row["availability"])
        self.assertEqual(data["overall"]["clear_availability"], 100.0)
        page = render_html_ops_report(data)
        self.assertIn(NO_DATA, page)
        self.assertNotIn("None", page)
        for word in ("覆盖率", "未知占比", "维护占比", "扣除维护后"):
            self.assertIn(word, page)

    def test_daily_report(self) -> None:
        self._results((0, 40, "up"), (40, 50, "down"), (50, 100, "unknown"))
        text = build_daily_report({"status_counts": {"total": 1, "up": 1}}, {}, {}, shares=[self._shares()], in_maintenance=3)
        self.assertIn("覆盖率 50.00%｜未知 50.00%｜维护 0.00%｜可用率 80.00%｜扣除维护后 80.00%", text)
        self.assertIn("**维护中**：3 个", text)
        self.assertNotIn("维护中", build_daily_report({}, {}, {}))
        self.assertIn(NO_DATA, build_daily_report({}, {}, {}, shares=[]))


class ExportTests(ToolsDataHarness):
    def _csv(self, path: str) -> list[list[str]]:
        answer = self.client.get(f"/api/local/data/{path}")
        self.assertEqual(answer.status_code, 200, answer.text)
        return list(csv.reader(io.StringIO(answer.text.lstrip("\ufeff"))))

    def setUp(self) -> None:
        super().setUp()
        now = datetime.now().replace(microsecond=0) - timedelta(seconds=30)
        self.core = self.target("核心SW")
        self.db.save_result(self.core, {"status": "up", "check_time": (now - timedelta(minutes=2)).isoformat()})
        self.db.save_result(self.core, {"status": "up", "check_time": (now - timedelta(minutes=1)).isoformat()})
        self.db.save_maintenance([(MonitorDatabase.target_key(self.core), to_utc_text((now - timedelta(seconds=90)).astimezone()),
                                   "9999-12-31T23:59:59Z", True)], [], [])

    def test_availability_csv(self) -> None:
        header, *rows = self._csv("export-availability.csv?days=1")
        self.assertEqual(header, ["名称", "地址", "类型", "分组", "统计起点", "覆盖率(%)", "未知占比(%)", "维护占比(%)",
                                  "已观测可用率(%)", "扣除维护后可用率(%)", "检查项标识"])
        by_name = {row[0]: row for row in rows}
        self.assertEqual((by_name["核心SW"][8], by_name["接入SW"][5:10]), ("100.00", [NO_DATA] * 5))

    def test_history_csv_says_what_was_maintenance(self) -> None:
        header, *rows = self._csv("export-history.csv")
        self.assertEqual((header[-1], [row[-1] for row in rows]), ("维护期间", ["是", ""]))

    def test_detail(self) -> None:
        summary = self.client.get(f"/api/local/targets/{MonitorDatabase.target_key(self.core)}/detail?hours=1").json()["summary"]
        self.assertEqual((summary["availability"], summary["coverage"]), (100.0, 100.0))
        self.assertGreater(summary["maintenance_share"], 40)


if __name__ == "__main__":
    unittest.main()
