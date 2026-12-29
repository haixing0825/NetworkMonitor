"""Tests for Wave 2 & 3: parent-dependency suppression, baseline diff, incident archive, and HTML report."""
from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.core.alert import AlertEngine
from app.core.ops_reports import (
    build_baseline_snapshot,
    build_ops_report_data,
    diff_baseline,
    find_down_ancestor,
    load_baseline,
    render_html_ops_report,
    save_baseline,
)
from app.utils.database import MonitorDatabase


class RecordingNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_markdown(self, content: str) -> bool:
        self.messages.append(content)
        return True


class ParentDependencySuppressionTests(unittest.TestCase):
    def test_walks_chain_and_handles_cycles_safely(self) -> None:
        targets = {
            "核心交换机": {"name": "核心交换机", "parent": ""},
            "汇聚交换机": {"name": "汇聚交换机", "parent": "核心交换机"},
            "办公电脑": {"name": "办公电脑", "parent": "汇聚交换机"},
            "环A": {"name": "环A", "parent": "环B"},
            "环B": {"name": "环B", "parent": "环A"},
        }
        statuses = {"核心交换机": "down", "汇聚交换机": "down", "办公电脑": "down", "环A": "down", "环B": "up"}
        self.assertEqual(find_down_ancestor(targets["办公电脑"], statuses, targets), "核心交换机")
        self.assertIsNone(find_down_ancestor(targets["核心交换机"], statuses, targets))
        self.assertIsNone(find_down_ancestor(targets["环A"], statuses, targets))

    def test_alert_engine_suppresses_child_when_parent_is_down(self) -> None:
        notifier = RecordingNotifier()
        engine = AlertEngine({"failure_threshold": 1, "cooldown_minutes": 5}, notifier, logging.getLogger("t"))
        parent = {"name": "核心交换机", "address": "10.0.0.1", "check_type": "ping"}
        child = {"name": "服务器A", "address": "10.0.0.10", "check_type": "ping", "parent": "核心交换机"}
        engine.update_targets_topology([parent, child])
        down = {"status": "down", "error_msg": "timeout", "check_time": "2026-11-24T12:00:00"}

        self.assertEqual(engine.process(parent, down), "alert")
        self.assertIsNone(engine.process(child, down))
        self.assertEqual(len(notifier.messages), 1)


class BaselineSnapshotDiffTests(unittest.TestCase):
    def test_detects_new_failures_recoveries_and_port_regressions(self) -> None:
        before = {
            "targets": [
                {
                    "key": "SW1|10.0.0.1|snmp", "name": "SW1", "address": "10.0.0.1", "check_type": "snmp",
                    "status": "up", "metrics": {"ports_up": 20, "critical_port_states": {"GE0/0/24": "UP"}},
                },
                {"key": "Web|https://a|http", "name": "Web", "address": "https://a", "check_type": "http", "status": "up"},
                {"key": "DB|10.0.0.2:3306|tcp", "name": "DB", "address": "10.0.0.2:3306", "check_type": "tcp", "status": "down"},
            ]
        }
        after = {
            "targets": [
                {
                    "key": "SW1|10.0.0.1|snmp", "name": "SW1", "address": "10.0.0.1", "check_type": "snmp",
                    "status": "up", "metrics": {"ports_up": 18, "critical_port_states": {"GE0/0/24": "DOWN"}},
                },
                {
                    "key": "Web|https://a|http", "name": "Web", "address": "https://a", "check_type": "http",
                    "status": "down", "error_msg": "HTTP 502",
                },
                {"key": "DB|10.0.0.2:3306|tcp", "name": "DB", "address": "10.0.0.2:3306", "check_type": "tcp", "status": "up"},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "m.db")
            baseline = build_baseline_snapshot(before, label="割接前")
            save_baseline(db, baseline)
            loaded = load_baseline(db)
            self.assertIsNotNone(loaded)
            diff = diff_baseline(loaded, after)
            self.assertEqual(len(diff["new_failures"]), 1)
            self.assertEqual(diff["new_failures"][0]["name"], "Web")
            self.assertEqual(len(diff["recovered"]), 1)
            self.assertEqual(diff["recovered"][0]["name"], "DB")
            self.assertEqual(len(diff["port_regressions"]), 2)


class OpsMonthlyReportTests(unittest.TestCase):
    def test_aggregates_incidents_saves_notes_and_renders_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "m.db")
            target = {"name": "核心网管", "address": "10.0.0.1", "check_type": "ping", "group": "机房"}
            t0 = (datetime.now() - timedelta(minutes=30)).isoformat(timespec="seconds")
            t1 = (datetime.now() - timedelta(minutes=20)).isoformat(timespec="seconds")
            t2 = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
            db.save_result(target, {"status": "up", "latency": 2.0, "error_msg": "", "detail": "", "check_time": t0})
            db.save_result(target, {"status": "down", "latency": None, "error_msg": "超时", "detail": "", "check_time": t1})
            db.save_result(target, {"status": "up", "latency": 3.0, "error_msg": "", "detail": "", "check_time": t2})

            key = MonitorDatabase.target_key(target)
            db.save_incident_note(f"{key}|{t1}", "光模块松动已重新插拔")
            data = build_ops_report_data(db, [target], days=30)
            self.assertEqual(data["total_incidents"], 1)
            self.assertEqual(data["incidents"][0]["duration_minutes"], 10)
            self.assertEqual(data["incidents"][0]["resolution"], "光模块松动已重新插拔")
            html_out = render_html_ops_report(data)
            self.assertIn("核心网管", html_out)
            self.assertNotIn("光模块松动已重新插拔", html_out)  # V4.4: only when asked for
            self.assertIn("光模块松动已重新插拔", render_html_ops_report(data, include_resolution=True))

    def test_ops_report_covers_the_whole_window_beyond_5000_samples(self) -> None:
        # Regression: a 60s-interval target produces ~43k samples in 30 days,
        # but the report read only the latest 5000 (~3.5 days).
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "m.db")
            target = {"name": "汇聚交换机", "address": "10.0.0.2", "check_type": "ping"}
            now = datetime.now()
            rows = []
            for minute in range(10 * 24 * 60, 0, -1):  # 14400 samples over 10 days
                when = (now - timedelta(minutes=minute)).isoformat(timespec="seconds")
                # A 30-minute outage nine days ago, far outside the last 5000 samples.
                down = 9 * 24 * 60 - 30 < minute <= 9 * 24 * 60
                rows.append(("汇聚交换机", "10.0.0.2", "ping", "down" if down else "up",
                             None if down else 2.0, "超时" if down else "", when))
            connection = sqlite3.connect(db.db_path)
            connection.executemany(
                "INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, check_time)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", rows,
            )
            connection.commit()
            connection.close()

            data = build_ops_report_data(db, [target], days=30)

            summary = data["targets"][0]
            self.assertEqual(summary["samples"], 14400)
            self.assertEqual(summary["down_samples"], 30)
            self.assertEqual(summary["outages"], 1)
            self.assertEqual(summary["avg_latency"], 2.0)
            self.assertEqual(summary["availability"], round((14400 - 30) / 14400 * 100, 2))
            self.assertEqual(data["total_incidents"], 1)
            self.assertEqual(data["incidents"][0]["duration_minutes"], 30)
            self.assertEqual(data["incidents"][0]["error_msg"], "超时")


if __name__ == "__main__":
    unittest.main()
