"""R1.1/R1.2: an upgrade killed part-way can be retried on the same disk."""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe, inspect_upgrade
from tests._v3_database import create_v3_database

REPO_ROOT = Path(__file__).resolve().parents[1]

# A real SIGKILL-like stop (os._exit) at one fault point of the whole upgrade.
_CHILD = """
import os, sys
from pathlib import Path
from app.utils import db_migration, upgrade_guard
POINT = sys.argv[1]
db_migration.FAULT_HOOK = lambda p: os._exit(9) if p == POINT else None
upgrade_guard.ensure_upgrade_safe(Path(sys.argv[2]))
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _used_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def _user_version(path: Path) -> int:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()


def _history_rows(path: Path) -> int:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return int(con.execute("SELECT COUNT(*) FROM check_history").fetchone()[0])
    finally:
        con.close()


class RetryAfterCrashTests(unittest.TestCase):
    ROWS = 3000

    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.base = Path(base)
        self._fresh()

    def _fresh(self):
        self.root = self.base / "数据 目录"
        shutil.rmtree(self.root, ignore_errors=True)
        (self.root / "config").mkdir(parents=True)
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1}), encoding="utf-8")
        (self.root / "config" / "targets.json").write_text("[]", encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db, history_rows=self.ROWS)
        self.total = self.db.stat().st_size + sum(p.stat().st_size for p in (self.root / "config").glob("*.json"))
        self.original_sha = _sha256(self.db)
        # The disk had just enough room for the first attempt (2.2x); the slack covers the -shm file.
        self.budget = _used_bytes(self.root) + math.ceil(2.2 * self.total) + 64 * 1024

    def _disk(self, budget: int | None = None):
        budget = self.budget if budget is None else budget
        return mock.patch(
            "app.utils.upgrade_guard.shutil.disk_usage",
            side_effect=lambda _path: mock.Mock(free=budget - _used_bytes(self.root)),
        )

    def _kill_at(self, point: str) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD, point, str(self.root)],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 9, proc.stderr)

    def _backups(self) -> list[Path]:
        backups = self.root / "data" / "backups"
        return sorted(p for p in backups.glob("pre-upgrade-*") if not p.name.endswith(".partial"))

    def _leftovers(self) -> list[str]:
        data = self.root / "data"
        names = [p.name for p in data.iterdir() if ".migrating" in p.name]
        names += [p.name for p in (data / "backups").glob("*.partial")] if (data / "backups").is_dir() else []
        return sorted(names)

    def _manifest(self, backup: Path) -> dict:
        return json.loads((backup / "manifest.json").read_text("utf-8"))

    def test_kill_after_backup_then_retry_reuses_it_on_the_same_budget(self):
        for point in ("backed_up", "copied", "migrated", "verified"):
            with self.subTest(point=point):
                self._fresh()
                self._kill_at(point)
                first = self._backups()
                self.assertEqual(len(first), 1)
                self.assertEqual(_user_version(self.db), 3)

                with self._disk():
                    backup = ensure_upgrade_safe(self.root)

                self.assertEqual(backup, first[0])
                self.assertEqual(self._backups(), first)
                self.assertEqual(self._leftovers(), [])
                self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
                self.assertEqual(_history_rows(self.db), self.ROWS)
                self.assertEqual(self._manifest(backup)["source"]["monitor.db"]["sha256"], self.original_sha)

    def test_backup_is_a_byte_copy_of_the_source(self):
        backup = ensure_upgrade_safe(self.root)
        manifest = self._manifest(backup)
        self.assertEqual(_sha256(backup / "monitor.db"), self.original_sha)
        self.assertEqual(manifest["files"]["monitor.db"]["sha256"], self.original_sha)
        self.assertEqual(manifest["source"]["monitor.db"],
                         {"bytes": (backup / "monitor.db").stat().st_size, "sha256": self.original_sha})

    def test_modified_source_is_not_reused_and_refusal_lists_backups(self):
        self._kill_at("migrated")
        old = self._backups()[0]
        con = sqlite3.connect(self.db)  # v4.1.1 ran again and wrote a row
        try:
            con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                        "VALUES ('new', 'x', 'ping', 'up', '2026-12-22T00:00:00')")
            con.commit()
        finally:
            con.close()
        changed_sha = _sha256(self.db)

        with self._disk(), self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn("磁盘空间不足", cm.exception.reason)
        self.assertIn(str(old), cm.exception.hint)
        self.assertIn("MB）", cm.exception.hint)
        self.assertIn("请勿删除 monitor.db 和 config 目录", cm.exception.hint)
        self.assertTrue(old.is_dir())  # never deleted automatically
        self.assertEqual(_sha256(self.db), changed_sha)

        backup = ensure_upgrade_safe(self.root)  # enough room for a fresh backup
        self.assertNotEqual(backup, old)
        self.assertEqual(len(self._backups()), 2)
        self.assertEqual(self._manifest(backup)["source"]["monitor.db"]["sha256"], changed_sha)
        self.assertEqual(_history_rows(self.db), self.ROWS + 1)
        self.assertEqual(self._leftovers(), [])

    def test_backup_without_source_fingerprint_or_failing_verification_is_not_reused(self):
        for damage in ("old_manifest", "tampered"):
            with self.subTest(damage=damage):
                self._fresh()
                self._kill_at("migrated")
                old = self._backups()[0]
                if damage == "old_manifest":
                    manifest = self._manifest(old)
                    del manifest["source"]
                    (old / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                else:
                    with (old / "config" / "targets.json").open("a", encoding="utf-8") as fh:
                        fh.write(" ")
                backup = ensure_upgrade_safe(self.root)
                self.assertNotEqual(backup, old)
                self.assertEqual(len(self._backups()), 2)
                self.assertEqual(_user_version(self.db), SCHEMA_VERSION)

    def test_changed_config_is_not_reused(self):
        self._kill_at("migrated")
        old = self._backups()[0]
        (self.root / "config" / "targets.json").write_text('[{"name": "x"}]', encoding="utf-8")
        backup = ensure_upgrade_safe(self.root)
        self.assertNotEqual(backup, old)

    def test_leftovers_are_counted_as_free_and_removed_before_the_backup(self):
        data = self.root / "data"
        partial = data / "backups" / "pre-upgrade-4.1.1-20261221-000000.partial"
        partial.mkdir(parents=True)
        (partial / "monitor.db").write_bytes(b"\0" * self.total)
        copy = data / "monitor.db.migrating"
        copy.write_bytes(b"\0" * self.total)
        data.joinpath("monitor.db.migrating-journal").write_bytes(b"\0" * 512)

        with self._disk():
            plan = inspect_upgrade(self.root)
            self.assertGreaterEqual(plan.reclaimable_bytes, 2 * self.total)
            self.assertTrue(partial.is_dir() and copy.is_file())  # inspection deletes nothing
            backup = ensure_upgrade_safe(self.root)

        self.assertEqual(self._leftovers(), [])
        self.assertEqual(self._backups(), [backup])
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)

    def test_reuse_needs_only_1_2x(self):
        self._kill_at("migrated")
        with self._disk():
            plan = inspect_upgrade(self.root)
        self.assertEqual(plan.reusable_backup, self._backups()[0])
        self.assertEqual(plan.required_bytes, math.ceil(1.2 * self.total))


class TransientLockRetryTests(unittest.TestCase):
    """Antivirus or the indexer can briefly hold a fresh file open on Windows (M4)."""

    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1}), encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db, history_rows=50)
        sleep = mock.patch("app.utils.upgrade_guard.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def _flaky_replace(self, failures: int, error: OSError):
        real = os.replace
        state = {"left": failures, "calls": 0, "targets": []}

        def fake(src, dst):
            state["calls"] += 1
            state["targets"].append(Path(dst).name)
            if state["left"] > 0:
                state["left"] -= 1
                raise error
            return real(src, dst)

        return mock.patch("app.utils.upgrade_guard.os.replace", side_effect=fake), state

    def test_upgrade_renames_retry_a_transient_lock(self):
        patcher, state = self._flaky_replace(2, PermissionError(13, "file in use"))
        with patcher:
            backup = ensure_upgrade_safe(self.root)  # backup rename fails twice, then the swap
        self.assertTrue((backup / "manifest.json").is_file())
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
        # backup rename: two failures then success; the database swap once (journal and
        # settings.json renames are counted separately)
        self.assertEqual(state["targets"].count(backup.name), 3)
        self.assertEqual(state["targets"].count("monitor.db"), 1)

    def test_swap_retries_a_sharing_violation_then_succeeds(self):
        from app.utils.db_migration import migrate_database_via_copy
        error = OSError(13, "sharing violation")
        error.winerror = 32
        patcher, state = self._flaky_replace(2, error)
        with patcher:
            migrate_database_via_copy(self.db)
        self.assertEqual(state["calls"], 3)
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)

    def test_restore_rename_retries(self):
        from app.utils.upgrade_guard import restore_backup
        backup = ensure_upgrade_safe(self.root)
        patcher, state = self._flaky_replace(2, PermissionError(13, "file in use"))
        with patcher:
            restore_backup(self.root, backup)
        self.assertEqual(_user_version(self.db), 3)
        self.assertGreaterEqual(state["calls"], 4)

    def test_persistent_lock_gives_up_within_about_five_seconds(self):
        from app.utils.upgrade_guard import replace_with_retry
        patcher, state = self._flaky_replace(1000, PermissionError(13, "file in use"))
        with patcher, self.assertRaises(PermissionError):
            replace_with_retry(self.db, self.db.with_name("x"))
        waited = sum(call.args[0] for call in self.sleep.call_args_list)
        self.assertGreater(state["calls"], 3)
        self.assertLessEqual(waited, 5.0)

    def test_other_errors_are_not_retried(self):
        from app.utils.upgrade_guard import replace_with_retry
        patcher, state = self._flaky_replace(1000, OSError(28, "No space left on device"))
        with patcher, self.assertRaises(OSError):
            replace_with_retry(self.db, self.db.with_name("x"))
        self.assertEqual(state["calls"], 1)
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
