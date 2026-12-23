"""R2.1: unknown results neither open nor close incidents; error_kind is persisted and exposed."""
from __future__ import annotations

import logging
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.alert import AlertEngine
from app.core.desktop_alert import DesktopAlertPolicy
from app.utils.database import MonitorDatabase


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_markdown(self, content: str) -> bool:
        self.messages.append(content)
        return True


TARGET = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "alert_enabled": True}
SETTINGS = {"failure_threshold": 3, "cooldown_minutes": 0, "send_recovery_notification": True}


def _res(status: str) -> dict:
    return {"status": status, "latency": None, "error_msg": "x", "check_time": "2026-12-21 10:00:00"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class UnknownSemanticsTests(unittest.TestCase):
    def _engine(self) -> tuple[AlertEngine, _Recorder]:
        notifier = _Recorder()
        return AlertEngine(dict(SETTINGS), notifier, logging.getLogger("t")), notifier

    def test_alert_engine_unknown_neither_counts_nor_recovers(self) -> None:
        engine, notifier = self._engine()
        actions = [engine.process(TARGET, _res("down")) for _ in range(3)]
        self.assertEqual(actions, [None, None, "alert"])
        self.assertEqual([engine.process(TARGET, _res("unknown")) for _ in range(5)], [None] * 5)
        # The fifth unknown escalates to a platform event (Task 9), never to a device incident.
        device = [m for m in notifier.messages if not m.startswith(("【平台事件】", "【平台恢复】"))]
        self.assertEqual(len(device), 1)
        self.assertEqual(engine.process(TARGET, _res("up")), "recovery")
        device = [m for m in notifier.messages if not m.startswith(("【平台事件】", "【平台恢复】"))]
        self.assertEqual(len(device), 2)

        engine, notifier = self._engine()
        seq = ["down", "down", "unknown", "unknown", "unknown", "down"]
        self.assertEqual([engine.process(TARGET, _res(s)) for s in seq], [None, None, None, None, None, "alert"])

    def test_desktop_policy_unknown_is_neutral(self) -> None:
        policy = DesktopAlertPolicy(dict(SETTINGS))
        seq = ["down"] * 3 + ["unknown"] * 5 + ["up"]
        self.assertEqual([policy.process(TARGET, _res(s)) for s in seq],
                         [None, None, "alert"] + [None] * 5 + ["recovery"])
        policy = DesktopAlertPolicy(dict(SETTINGS))
        seq = ["down", "down", "unknown", "unknown", "unknown", "down"]
        self.assertEqual([policy.process(TARGET, _res(s)) for s in seq], [None, None, None, None, None, "alert"])


class DatabaseKindTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = MonitorDatabase(Path(tmp.name) / "m.db")
        self.target = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "interval": 60}

    def _save(self, status: str, **extra: object) -> None:
        self.db.save_result(self.target, {"status": status, "latency": None, "error_msg": "", "check_time": _now(), **extra})

    def _row(self) -> dict:
        return self.db.get_dashboard_snapshot([self.target])["targets"][0]

    def test_save_result_persists_error_kind(self) -> None:
        self._save("unknown", error_kind="dns_fail")
        connection = sqlite3.connect(self.db.db_path)
        try:
            self.assertEqual(connection.execute("SELECT error_kind FROM check_history").fetchone()[0], "dns_fail")
        finally:
            connection.close()

    def test_inspection_run_finishes_when_items_are_unknown(self) -> None:
        targets = [self.target, {**self.target, "name": "SW2", "address": "10.0.0.2"}]
        run_id = self.db.create_inspection_run(targets)
        self.db.record_inspection_result(run_id, targets[0], {"status": "up", "check_time": _now()})
        summary = self.db.record_inspection_result(run_id, targets[1], {"status": "unknown", "check_time": _now()})
        self.assertEqual(summary["status"], "finished")
        self.assertEqual((summary["up"], summary["unknown"], summary["completed"]), (1, 1, 2))
        read_back = self.db.get_inspection_run(run_id)
        self.assertEqual(read_back["unknown"], 1)
        self.assertEqual(read_back["status"], "finished")

    def test_snapshot_exposes_kind_label_and_hint(self) -> None:
        self._save("unknown", error_kind="tool_missing")
        row = self._row()
        self.assertEqual(row["error_kind"], "tool_missing")
        self.assertEqual(row["error_kind_label"], "缺少系统命令")
        self.assertIn("ping", row["error_kind_hint"])

    def test_snapshot_without_result_has_empty_kind_fields(self) -> None:
        row = self._row()
        self.assertEqual((row["error_kind"], row["error_kind_label"], row["error_kind_hint"]), ("", "", ""))

    def test_snapshot_infers_kind_for_legacy_rows(self) -> None:
        connection = sqlite3.connect(self.db.db_path)
        try:
            connection.execute(
                """INSERT INTO check_history (target_name, target_addr, check_type, status, check_time, error_kind)
                VALUES ('SW1', '10.0.0.1', 'ping', 'down', ?, NULL)""", (_now(),),
            )
            connection.commit()
        finally:
            connection.close()
        row = self._row()
        self.assertEqual(row["error_kind"], "refused")
        self.assertEqual(row["error_kind_label"], "拒绝或不可达")
        for status, kind in (("up", "ok"), ("unknown", "internal")):
            self._save(status)  # error_kind absent -> stored NULL
            self.assertEqual(self._row()["error_kind"], kind)

    def test_stale_row_is_marked_expired_not_last_kind(self) -> None:
        self._save("down", error_kind="refused", check_time="2020-01-01T00:00:00")
        row = self._row()
        self.assertTrue(row["stale"])
        self.assertEqual(row["error_kind"], "")
        self.assertEqual(row["error_kind_label"], "数据过期")
        self.assertEqual(row["error_kind_hint"], "最近一次结果已超过预期检测间隔，可能是检测未运行或被阻塞")

    def test_readonly_targets_include_kind_label(self) -> None:
        from app.web.readonly_app import create_readonly_app

        self._save("unknown", error_kind="dns_fail")
        snapshot = self.db.get_dashboard_snapshot([self.target])
        state = {
            "targets": [self.target], "settings": {}, "snapshot": snapshot, "topology_positions": {},
            "monitoring_running": True, "database": None,
        }
        client = TestClient(create_readonly_app(lambda: state, password="2468"), client=("192.168.1.40", 51000))
        client.post("/login", data={"password": "2468"}, follow_redirects=False)
        rows = client.get("/api/targets").json()
        self.assertEqual(rows[0]["error_kind"], "dns_fail")
        self.assertEqual(rows[0]["error_kind_label"], "域名解析失败")
        self.assertNotIn("error_kind_hint", rows[0])


if __name__ == "__main__":
    unittest.main()
