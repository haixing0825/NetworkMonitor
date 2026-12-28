"""R1.2: schema upgrades run on a verified copy and swap in atomically."""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.utils import db_migration
from app.utils.database import SCHEMA_VERSION, MonitorDatabase
from app.utils.db_migration import MIGRATING_SUFFIX, migrate_database_via_copy, table_counts
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe, inspect_upgrade
from tests._v3_database import create_v3_database

REPO_ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_TABLES = ("check_history", "inspection_runs", "inspection_items", "alert_states")
FAILURE_HINT = "已保留升级前的数据库，程序未做修改。可重新启动重试，或按回退指南恢复。"

_CHILD = """
import os, sys
from pathlib import Path
from app.utils import db_migration
POINT = sys.argv[1]
db_migration.FAULT_HOOK = lambda p: os._exit(9) if p == POINT else None
db_migration.migrate_database_via_copy(Path(sys.argv[2]))
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _user_version(path: Path) -> int:
    con = _read_only(path)
    try:
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()


def _counts(path: Path) -> dict[str, int]:
    con = _read_only(path)
    try:
        return table_counts(con)
    finally:
        con.close()


class MigrateViaCopyTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db)
        self.before = _counts(self.db)

    def _migrating_files(self) -> list[str]:
        return sorted(p.name for p in self.db.parent.iterdir() if MIGRATING_SUFFIX in p.name)

    def _run_child(self, point: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        return subprocess.run(
            [sys.executable, "-c", _CHILD, point, str(self.db)],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60,
        )

    def _assert_original_counts(self):
        after = _counts(self.db)
        for table in ORIGINAL_TABLES:
            self.assertEqual(after[table], self.before[table], table)

    def test_fixture_is_a_v3_database_with_rows(self):
        self.assertEqual(_user_version(self.db), 3)
        self.assertEqual(
            {t: self.before[t] for t in ORIGINAL_TABLES},
            {"check_history": 1000, "inspection_runs": 3, "inspection_items": 9, "alert_states": 2},
        )

    def test_migration_preserves_every_row(self):
        with self.assertLogs("network_monitor.upgrade", "INFO") as logs:
            migrate_database_via_copy(self.db)
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
        self._assert_original_counts()
        con = _read_only(self.db)
        try:
            columns = {row[1] for row in con.execute("PRAGMA table_info(check_history)")}
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(con.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            con.close()
        self.assertIn("error_kind", columns)
        self.assertIn("platform_events", tables)
        self.assertEqual(self._migrating_files(), [])
        self.assertIn("1015", logs.output[0])  # 1000 + 3 + 9 + 2 + 1 app_state row in the source
        self.assertIn("数据库迁移完成", logs.output[-1])
        self.assertIn("秒", logs.output[-1])

    def test_kill_at_each_point_keeps_old_db_recoverable(self):
        for point in ("copied", "migrated", "verified"):
            with self.subTest(point=point):
                shutil.rmtree(self.db.parent)
                create_v3_database(self.db)
                sha = _sha256(self.db)

                proc = self._run_child(point)

                self.assertEqual(proc.returncode, 9, proc.stderr)
                self.assertEqual(_sha256(self.db), sha)
                self.assertEqual(_user_version(self.db), 3)

                migrate_database_via_copy(self.db)
                self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
                self._assert_original_counts()
                self.assertEqual(self._migrating_files(), [])

    def test_kill_after_swap_retry_is_noop(self):
        proc = self._run_child("swapped")
        self.assertEqual(proc.returncode, 9, proc.stderr)
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)

        real_connect = sqlite3.connect
        with mock.patch("app.utils.db_migration.sqlite3.connect", side_effect=real_connect) as connect:
            migrate_database_via_copy(self.db)
        opened = [str(call.args[0]) for call in connect.call_args_list]
        self.assertTrue(opened)
        self.assertFalse([p for p in opened if MIGRATING_SUFFIX in p])
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
        self._assert_original_counts()
        self.assertEqual(self._migrating_files(), [])

    def test_swap_failure_keeps_old_db(self):
        sha = _sha256(self.db)
        with mock.patch("app.utils.upgrade_guard.os.replace", side_effect=PermissionError("file in use")), \
                mock.patch("app.utils.upgrade_guard.time.sleep"):
            with self.assertRaises(UpgradeBlocked) as cm:
                migrate_database_via_copy(self.db)
        self.assertTrue(cm.exception.reason.startswith("数据库升级失败："))
        self.assertEqual(cm.exception.hint, FAILURE_HINT)
        self.assertEqual(_sha256(self.db), sha)
        self.assertEqual(_user_version(self.db), 3)

    def test_schema_failure_on_copy_keeps_old_db(self):
        sha = _sha256(self.db)
        with mock.patch("app.utils.db_migration.apply_schema", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(UpgradeBlocked) as cm:
                migrate_database_via_copy(self.db)
        self.assertEqual(cm.exception.reason, "数据库升级失败：disk I/O error")
        self.assertEqual(_sha256(self.db), sha)
        self.assertEqual(self._migrating_files(), [])

    def test_count_mismatch_blocks_and_keeps_old_db(self):
        sha = _sha256(self.db)
        real_apply = db_migration.apply_schema

        def apply_and_lose_a_row(con):
            real_apply(con)
            con.execute("DELETE FROM check_history WHERE id = (SELECT MAX(id) FROM check_history)")
            con.commit()

        with mock.patch.object(db_migration, "apply_schema", side_effect=apply_and_lose_a_row):
            with self.assertRaises(UpgradeBlocked) as cm:
                migrate_database_via_copy(self.db)
        self.assertEqual(cm.exception.reason, "数据库升级失败：表 check_history 行数不一致：原库 1000 行，副本 999 行")
        self.assertEqual(cm.exception.hint, FAILURE_HINT)
        self.assertEqual(_sha256(self.db), sha)
        self.assertEqual(_user_version(self.db), 3)
        self.assertEqual(self._migrating_files(), [])

    def test_uncheckpointed_wal_rows_are_migrated(self):
        # v4.1.1 killed mid-run leaves committed rows only in monitor.db-wal.
        code = (
            "import os, sqlite3, sys\n"
            "con = sqlite3.connect(sys.argv[1])\n"
            "con.execute(\"INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
            "VALUES ('WAL', '10.9.9.9', 'ping', 'down', '2026-12-21T00:00:00')\")\n"
            "con.commit()\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", code, str(self.db)], check=True, timeout=60)
        self.assertGreater(self.db.with_name("monitor.db-wal").stat().st_size, 0)

        migrate_database_via_copy(self.db)

        self.assertEqual(_counts(self.db)["check_history"], 1001)
        self.assertFalse(self.db.with_name("monitor.db-wal").exists()
                         and self.db.with_name("monitor.db-wal").stat().st_size > 0)

    def test_rows_written_by_v411_after_upgrade_are_readable(self):
        migrate_database_via_copy(self.db)
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                """INSERT INTO check_history
                (target_name, target_addr, check_type, status, latency, error_msg, check_time, detail, metrics_json)
                VALUES ('OLD', '10.1.1.1', 'tcp', 'down', NULL, 'Connection refused', '2026-12-21T09:00:00', '', '')"""
            )
            con.commit()
        finally:
            con.close()

        db = MonitorDatabase(self.db)

        self.assertEqual(len(db.export_rows()), 1001)
        con = _read_only(self.db)
        try:
            row = con.execute(
                "SELECT target_name, status, error_kind FROM check_history ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            con.close()
        self.assertEqual(row, ("OLD", "down", None))

    def test_unguarded_old_db_is_refused(self):
        with self.assertRaises(UpgradeBlocked) as cm:
            MonitorDatabase(self.db)
        self.assertEqual(cm.exception.reason, "数据库需要升级，但未经过升级前检查")
        self.assertEqual(cm.exception.hint, "请通过网哨主程序启动以完成带备份的升级。")
        self.assertEqual(_user_version(self.db), 3)

    def test_v3_database_needs_upgrade(self):
        plan = inspect_upgrade(self.root)
        self.assertEqual(plan.db_from, 3)
        self.assertTrue(plan.needs_upgrade)

    def test_ensure_upgrade_safe_backs_up_v3_then_migrates(self):
        backup = ensure_upgrade_safe(self.root)

        self.assertIsNotNone(backup)
        self.assertEqual(_user_version(backup / "monitor.db"), 3)
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
        self._assert_original_counts()
        self.assertEqual(len(MonitorDatabase(self.db).export_rows()), 1000)
        self.assertIsNone(ensure_upgrade_safe(self.root))

    def test_one_integrity_pass_and_one_source_count_per_upgrade(self):
        connections: list[str] = []
        statements: list[tuple[int, str]] = []
        real_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            con = real_connect(*args, **kwargs)
            index = len(connections)
            connections.append(str(args[0]))
            con.set_trace_callback(lambda sql, i=index: statements.append((i, sql.lower())))
            return con

        source_counts: list[str] = []
        real_counts = db_migration.table_counts

        def counting(con):
            path = con.execute("PRAGMA database_list").fetchone()[2]
            if not path.endswith(MIGRATING_SUFFIX):
                source_counts.append(path)
            return real_counts(con)

        with mock.patch("app.utils.db_migration.sqlite3.connect", side_effect=tracing_connect), \
                mock.patch.object(db_migration, "table_counts", side_effect=counting):
            ensure_upgrade_safe(self.root)

        quick = [i for i, sql in statements if "quick_check" in sql]
        self.assertEqual(len(quick), 1, statements)
        self.assertTrue(connections[quick[0]].endswith(MIGRATING_SUFFIX))
        self.assertFalse([sql for _, sql in statements if "integrity_check" in sql])
        self.assertEqual(len(source_counts), 1)
        self.assertTrue([sql for i, sql in statements if i == quick[0] and "mmap_size" in sql])
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
        self._assert_original_counts()

    def test_fault_hook_defaults_to_none(self):
        self.assertIsNone(db_migration.FAULT_HOOK)


if __name__ == "__main__":
    unittest.main()
