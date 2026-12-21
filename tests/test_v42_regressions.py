"""Regression tests pinning the reproduced V4.2 gaps.

Each case is marked ``expectedFailure`` until the task that fixes it lands;
that task then removes the decorator and names the case in its commit message.
Names that do not exist yet (``UpgradeBlocked``, ``ensure_upgrade_safe``) are
imported inside the test bodies so this module always imports and the
resulting ImportError counts as the expected failure.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app.core import ping_check
from app.core.desktop_alert import DesktopAlertPolicy
from app.utils.config import ConfigManager
from app.utils.database import MonitorDatabase

_REAL_MKDIR = Path.mkdir


def _mkdir_failing_for_backups(self: Path, *args, **kwargs):
    if "backups" in self.parts:
        raise OSError("simulated: backups directory cannot be created")
    return _REAL_MKDIR(self, *args, **kwargs)


class ReproducedGapTests(unittest.TestCase):
    def test_g1_config_backup_failure_blocks_migration(self) -> None:
        from app.utils.upgrade_guard import UpgradeBlocked

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            settings_path = root / "config" / "settings.json"
            settings_path.write_text('{"config_version": 1, "failure_threshold": 3}', encoding="utf-8")
            before = settings_path.read_bytes()

            with patch.object(Path, "mkdir", autospec=True, side_effect=_mkdir_failing_for_backups):
                with self.assertRaises(UpgradeBlocked) as cm:
                    ConfigManager(root).load_settings()

            self.assertTrue(cm.exception.reason.startswith("升级前备份失败"))
            self.assertEqual(settings_path.read_bytes(), before)
            self.assertEqual(list(root.rglob("pre-upgrade-*")), [])

    def test_g1_db_backup_failure_blocks_migration(self) -> None:
        from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "data" / "monitor.db"
            db_path.parent.mkdir(parents=True)
            conn = sqlite3.connect(db_path)
            conn.execute(
                """CREATE TABLE check_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_name TEXT NOT NULL,
                    target_addr TEXT NOT NULL,
                    check_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    latency REAL,
                    error_msg TEXT,
                    check_time TEXT NOT NULL
                )"""
            )
            conn.execute(
                "INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, check_time) "
                "VALUES ('SW1', '10.0.0.1', 'ping', 'up', 1.5, '', '2026-11-25T10:00:00')"
            )
            conn.commit()
            conn.close()

            with patch.object(Path, "mkdir", autospec=True, side_effect=_mkdir_failing_for_backups):
                with self.assertRaises(UpgradeBlocked) as cm:
                    ensure_upgrade_safe(root)

            self.assertTrue(cm.exception.reason.startswith("升级前备份失败"))
            self.assertEqual(list(root.rglob("pre-upgrade-*")), [])

            check = sqlite3.connect(db_path)
            try:
                self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], 0)
            finally:
                check.close()

    @unittest.expectedFailure
    def test_g2_desktop_policy_ignores_three_unknowns(self) -> None:
        policy = DesktopAlertPolicy({"failure_threshold": 3})
        target = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping"}
        results = [policy.process(target, {"status": "unknown"}) for _ in range(3)]
        self.assertEqual(results, [None, None, None])

    @unittest.expectedFailure  # fixed in batch 2
    def test_g2_desktop_policy_respects_mute(self) -> None:
        policy = DesktopAlertPolicy({"failure_threshold": 3})
        muted_until = (datetime.now() + timedelta(hours=1)).isoformat(timespec="seconds")
        target = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "muted_until": muted_until}
        results = [policy.process(target, {"status": "down"}) for _ in range(3)]
        self.assertEqual(results, [None, None, None])

    @unittest.expectedFailure
    def test_g3_missing_ping_is_unknown_tool_missing(self) -> None:
        with patch.object(ping_check.subprocess, "run", side_effect=FileNotFoundError("ping")):
            result = ping_check.check("10.0.0.1")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["error_kind"], "tool_missing")

    @unittest.expectedFailure  # fixed in batch 4
    def test_g5_cleanup_runs_in_short_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            old = (datetime.now() - timedelta(days=400)).isoformat(timespec="seconds")
            conn = sqlite3.connect(db.db_path)
            conn.executemany(
                "INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, check_time) "
                "VALUES ('SW1', '10.0.0.1', 'ping', 'up', 1.0, '', ?)",
                [(old,)] * 12000,
            )
            conn.commit()
            conn.close()

            statements: list[str] = []
            real_connect = db._connect

            def traced_connect() -> sqlite3.Connection:
                connection = real_connect()
                connection.set_trace_callback(statements.append)
                return connection

            with patch.object(db, "_connect", traced_connect):
                db.cleanup_history(30)

            deletes = [s for s in statements if s.lstrip().startswith("DELETE FROM check_history")]
            self.assertGreaterEqual(len(deletes), 3)


if __name__ == "__main__":
    unittest.main()
