"""R1.1/R1.2: an upgrade killed at any phase boundary resumes from its journal.

The journal (data/upgrade-state.json) names the verified backup and the phase reached.
A retry needs room only for the work still left: after the database swap that is the
config step alone, never another backup.
"""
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

from app.utils.config import CONFIG_VERSION, ConfigManager
from app.utils.database import SCHEMA_VERSION
from app.utils.upgrade_guard import (
    UpgradeBlocked,
    ensure_upgrade_safe,
    restore_backup,
    run_restore_command,
)
from tests._v3_database import create_v3_database

REPO_ROOT = Path(__file__).resolve().parents[1]

_CHILD = """
import os, sys
from pathlib import Path
from app.utils import db_migration, upgrade_guard
POINT = sys.argv[1]
db_migration.FAULT_HOOK = lambda p: os._exit(9) if p == POINT else None
upgrade_guard.ensure_upgrade_safe(Path(sys.argv[2]))
"""

PRE_SWAP = ("backed_up", "copied", "migrated", "verified")
POST_SWAP = ("swapped", "db_swapped", "config_written", "config_migrated")
SLACK = 64 * 1024  # the -shm file and the journal itself


def upgrade_journal_path(root: Path) -> Path:
    return root / "data" / "upgrade-state.json"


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


class ResumeFromJournalTests(unittest.TestCase):
    ROWS = 3000

    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.base = Path(base)
        self._fresh()

    def _fresh(self):
        self.root = self.base / "数据 目录"
        shutil.rmtree(self.root, ignore_errors=True)
        config = self.root / "config"
        config.mkdir(parents=True)
        (config / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1, "k": "旧"}), encoding="utf-8")
        (config / "targets.json").write_text("[]", encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db, history_rows=self.ROWS)
        self.config_bytes = sum(p.stat().st_size for p in config.glob("*.json"))
        self.total = self.db.stat().st_size + self.config_bytes
        self.original_db = _sha256(self.db)
        self.original_config = {p.name: p.read_bytes() for p in config.glob("*.json")}

    def _disk(self, free: int):
        budget = _used_bytes(self.root) + free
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
        return sorted(p for p in (self.root / "data" / "backups").glob("pre-upgrade-*")
                      if not p.name.endswith(".partial"))

    def _journal(self) -> dict:
        return json.loads(upgrade_journal_path(self.root).read_text(encoding="utf-8"))

    def _settings_version(self) -> object:
        return json.loads((self.root / "config" / "settings.json").read_text("utf-8"))["config_version"]

    def _assert_finished(self, backup: Path, first: Path) -> None:
        self.assertEqual(backup, first)
        self.assertEqual(self._backups(), [first])  # no second backup
        self.assertEqual(_user_version(self.db), SCHEMA_VERSION)
        self.assertEqual(_history_rows(self.db), self.ROWS)
        self.assertEqual(self._settings_version(), CONFIG_VERSION)
        data = self.root / "data"
        self.assertFalse(upgrade_journal_path(self.root).exists())
        self.assertEqual(sorted(p.name for p in data.iterdir()), ["backups", "monitor.db"])
        self.assertEqual([p.name for p in (data / "backups").iterdir()], [first.name])
        self.assertFalse((self.root / "config" / "backups").exists())  # the pre-upgrade backup covers it

    def _assert_restores_exactly(self, backup: Path) -> None:
        restore_backup(self.root, backup)
        self.assertEqual(_sha256(self.db), self.original_db)
        for name, body in self.original_config.items():
            self.assertEqual((self.root / "config" / name).read_bytes(), body, name)

    def test_journal_records_the_backup_before_anything_is_modified(self):
        self._kill_at("backed_up")
        journal = self._journal()
        first = self._backups()[0]
        self.assertEqual(journal["phase"], "backed_up")
        self.assertEqual(journal["backup"], first.name)
        self.assertEqual(journal["source"]["monitor.db"]["sha256"], self.original_db)
        self.assertEqual((journal["schema_from"], journal["schema_to"]), (3, SCHEMA_VERSION))
        self.assertEqual((journal["config_from"], journal["config_to"]), (CONFIG_VERSION - 1, CONFIG_VERSION))
        self.assertEqual(_sha256(self.db), self.original_db)
        self.assertEqual(self._settings_version(), CONFIG_VERSION - 1)

    def test_kill_before_the_swap_resumes_without_a_new_backup(self):
        free = math.ceil(1.2 * self.total) + SLACK
        self.assertLess(free, math.ceil(2.2 * self.total))
        for point in PRE_SWAP:
            with self.subTest(point=point):
                self._fresh()
                self._kill_at(point)
                first = self._backups()[0]
                self.assertEqual(_user_version(self.db), 3)
                with self._disk(free):
                    backup = ensure_upgrade_safe(self.root)
                self._assert_finished(backup, first)
                self._assert_restores_exactly(backup)

    def test_kill_after_the_swap_resumes_with_room_for_the_config_step_only(self):
        free = math.ceil(2.2 * self.config_bytes) + SLACK
        for point in POST_SWAP:
            with self.subTest(point=point):
                self._fresh()
                self._kill_at(point)
                first = self._backups()[0]
                self.assertEqual(_user_version(self.db), SCHEMA_VERSION)  # the swap had committed
                self.assertLess(free, math.ceil(1.2 * self.db.stat().st_size))  # far too little for a backup
                with self._disk(free):
                    backup = ensure_upgrade_safe(self.root)
                self._assert_finished(backup, first)
                self._assert_restores_exactly(backup)

    def test_journal_phases(self):
        self._kill_at("db_swapped")
        self.assertEqual(self._journal()["phase"], "db_swapped")
        self.assertEqual(self._settings_version(), CONFIG_VERSION - 1)
        self._fresh()
        self._kill_at("swapped")
        journal = self._journal()
        self.assertEqual(journal["phase"], "backed_up")  # killed between os.replace and the journal update
        self.assertEqual(journal["migrated_db"]["sha256"], _sha256(self.db))
        self.assertEqual(journal["migrated_db"]["user_version"], SCHEMA_VERSION)
        self._fresh()
        self._kill_at("config_migrated")
        self.assertEqual(self._journal()["phase"], "config_migrated")
        self.assertEqual(self._settings_version(), CONFIG_VERSION)

    def test_resumed_config_step_does_not_take_its_own_snapshot(self):
        self._kill_at("db_swapped")
        refuse = UpgradeBlocked("升级前备份失败：[Errno 28] No space left on device", "h")
        with mock.patch.object(ConfigManager, "_backup_before_migration", side_effect=refuse), \
                self._disk(math.ceil(2.2 * self.config_bytes) + SLACK):
            ensure_upgrade_safe(self.root)
        self.assertEqual(self._settings_version(), CONFIG_VERSION)
        self.assertFalse(upgrade_journal_path(self.root).exists())

    def test_config_step_refused_when_even_that_does_not_fit(self):
        self._kill_at("db_swapped")
        with self._disk(0), self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn("磁盘空间不足", cm.exception.reason)
        self.assertTrue(upgrade_journal_path(self.root).exists())  # still resumable later
        self.assertEqual(self._settings_version(), CONFIG_VERSION - 1)

    def test_unreadable_journal_blocks_and_names_the_backup(self):
        self._kill_at("swapped")
        first = self._backups()[0]
        upgrade_journal_path(self.root).write_text("{not json", encoding="utf-8")
        before = {p: _sha256(p) for p in (self.db, self.root / "config" / "settings.json")}
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        text = cm.exception.reason + cm.exception.hint
        self.assertIn(str(upgrade_journal_path(self.root)), text)
        self.assertIn(str(first), text)
        self.assertIn("--restore-pre-upgrade", text)
        self.assertEqual({p: _sha256(p) for p in before}, before)

    def test_backup_that_no_longer_verifies_after_the_swap_blocks(self):
        for damage in ("tampered", "missing"):
            with self.subTest(damage=damage):
                self._fresh()
                self._kill_at("swapped")
                first = self._backups()[0]
                if damage == "tampered":
                    with (first / "monitor.db").open("r+b") as fh:
                        fh.seek(200)
                        fh.write(b"\xff")
                else:
                    shutil.rmtree(first)
                before = {p: _sha256(p) for p in (self.db, self.root / "config" / "settings.json")}
                with self._disk(10 * self.total), self.assertRaises(UpgradeBlocked) as cm:
                    ensure_upgrade_safe(self.root)
                text = cm.exception.reason + cm.exception.hint
                self.assertIn(str(first), text)
                self.assertIn("--restore-pre-upgrade", text)
                self.assertEqual({p: _sha256(p) for p in before}, before)
                self.assertTrue(upgrade_journal_path(self.root).exists())

    def test_foreign_current_database_is_never_taken_for_ours(self):
        self._kill_at("backed_up")
        con = sqlite3.connect(self.db)  # someone else's v4 database appears in its place
        try:
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            con.commit()
        finally:
            con.close()
        before = _sha256(self.db)
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn("--restore-pre-upgrade", cm.exception.hint)
        self.assertEqual(_sha256(self.db), before)
        self.assertEqual(self._settings_version(), CONFIG_VERSION - 1)

    def test_restore_after_a_kill_clears_the_journal_and_the_next_start_upgrades_again(self):
        self._kill_at("swapped")
        first = self._backups()[0]
        with mock.patch("app.utils.upgrade_guard.report_restore"):
            self.assertEqual(run_restore_command(self.root, None), 0)
        self.assertFalse(upgrade_journal_path(self.root).exists())
        self.assertEqual(_sha256(self.db), self.original_db)
        backup = ensure_upgrade_safe(self.root)
        self._assert_finished(backup, first)


if __name__ == "__main__":
    unittest.main()
