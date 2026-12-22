"""R1.3: a backup taken when only the config needs migrating declares its scope and restores.

Its manifest says ``"components": ["config"]``; restore puts back the config files
only and leaves the live database alone. A manifest that declares no scope and lacks
monitor.db is still refused while a live database exists.
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.utils.config import CONFIG_VERSION, ConfigManager
from app.utils.database import SCHEMA_VERSION, MonitorDatabase, apply_schema
from app.utils.upgrade_guard import (
    UpgradeBlocked,
    ensure_upgrade_safe,
    pick_restore_backup,
    restore_backup,
    run_restore_command,
)
from tests._v3_database import create_v3_database


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(backup: Path) -> dict:
    return json.loads((backup / "manifest.json").read_text(encoding="utf-8"))


class ConfigOnlyBackupTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        config = self.root / "config"
        config.mkdir(parents=True)
        (config / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1, "k": "旧"}), encoding="utf-8")
        (config / "targets.json").write_text('[{"name": "网关"}]', encoding="utf-8")
        self.original_config = {p.name: p.read_bytes() for p in config.glob("*.json")}
        self.db = self.root / "data" / "monitor.db"

    def _current_db(self, rows: int = 50) -> None:
        create_v3_database(self.db, history_rows=rows)
        con = sqlite3.connect(self.db)
        try:
            apply_schema(con)  # a database the previous upgrade already brought to SCHEMA_VERSION
        finally:
            con.close()
        self.assertEqual(self._user_version(), SCHEMA_VERSION)

    def _user_version(self) -> int:
        con = sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return int(con.execute("PRAGMA user_version").fetchone()[0])
        finally:
            con.close()

    def _write_new_data(self) -> None:
        """What the upgraded app does next: rewrite the config, write rows to the database."""
        ConfigManager(self.root).save_settings({"k": "新"})
        database = MonitorDatabase(self.db)
        database.save_result({"name": "网关", "address": "10.0.0.1", "check_type": "ping"},
                             {"status": "up", "latency": 1.0, "error_msg": "", "error_kind": "ok",
                              "check_time": "2026-12-22T10:00:00"})

    def _assert_config_restored(self) -> None:
        for name, body in self.original_config.items():
            self.assertEqual((self.root / "config" / name).read_bytes(), body, name)

    def test_full_upgrade_declares_config_and_database(self):
        create_v3_database(self.db, history_rows=20)
        backup = ensure_upgrade_safe(self.root)
        manifest = _manifest(backup)
        self.assertEqual(manifest["components"], ["config", "database"])
        self.assertIn("monitor.db", manifest["files"])

    def test_current_database_is_left_out_and_restore_round_trips_the_config(self):
        self._current_db()
        backup = ensure_upgrade_safe(self.root)
        manifest = _manifest(backup)
        self.assertEqual(manifest["components"], ["config"])
        self.assertEqual(manifest["schema_version"], SCHEMA_VERSION)
        self.assertNotIn("monitor.db", manifest["files"])
        self.assertFalse((backup / "monitor.db").exists())
        self._write_new_data()
        live_db = _sha256(self.db)

        with mock.patch("app.utils.upgrade_guard.report_restore") as report:
            self.assertEqual(run_restore_command(self.root, None), 0)
        self._assert_config_restored()
        self.assertEqual(_sha256(self.db), live_db)  # the live database is untouched
        text = report.call_args.args[0]
        self.assertIn("已恢复升级前的配置", text)
        self.assertIn("数据库保持不变", text)

    def test_no_database_at_upgrade_then_restore_after_the_app_created_one(self):
        backup = ensure_upgrade_safe(self.root)
        manifest = _manifest(backup)
        self.assertEqual(manifest["components"], ["config"])
        self.assertIsNone(manifest["schema_version"])
        self._write_new_data()  # the app creates monitor.db on first start
        live_db = _sha256(self.db)
        restore_backup(self.root, backup)
        self._assert_config_restored()
        self.assertEqual(_sha256(self.db), live_db)

    def test_config_only_upgrade_needs_room_for_the_config_only(self):
        self._current_db(rows=3000)
        config_bytes = sum(len(body) for body in self.original_config.values())
        free = math.ceil(2.2 * config_bytes) + 64 * 1024
        self.assertLess(free, self.db.stat().st_size)
        with mock.patch("app.utils.upgrade_guard.shutil.disk_usage", return_value=mock.Mock(free=free)):
            backup = ensure_upgrade_safe(self.root)
        self.assertEqual(_manifest(backup)["components"], ["config"])

    def _crafted(self, name: str, manifest: dict, files: dict[str, bytes]) -> Path:
        directory = self.root / "data" / "backups" / name
        for rel, body in files.items():
            (directory / rel).parent.mkdir(parents=True, exist_ok=True)
            (directory / rel).write_bytes(body)
        manifest = {"files": {rel: {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
                              for rel, body in files.items()}, **manifest}
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return directory

    def test_scope_must_match_the_files(self):
        create_v3_database(self.db, history_rows=5)
        before = _sha256(self.db)
        cases = {
            "undeclared": ({}, {"config/settings.json": b"{}"}),  # as before: refused
            "database_declared_but_missing": ({"components": ["config", "database"]},
                                              {"config/settings.json": b"{}"}),
            "config_only_but_has_db": ({"components": ["config"]},
                                       {"config/settings.json": b"{}", "monitor.db": self.db.read_bytes()}),
            "unknown_component": ({"components": ["config", "logs"]}, {"config/settings.json": b"{}"}),
        }
        for label, (manifest, files) in cases.items():
            with self.subTest(case=label):
                backup = self._crafted(f"pre-upgrade-{label}", manifest, files)
                with self.assertRaises(UpgradeBlocked) as cm:
                    restore_backup(self.root, backup)
                self.assertTrue(cm.exception.reason.startswith("备份校验失败"))
                self._assert_config_restored()
                self.assertEqual(_sha256(self.db), before)

    def test_restore_picker_takes_the_newest_backup_that_rolls_something_back(self):
        def crafted(stamp: str, schema, config, components) -> Path:
            return self._crafted(f"pre-upgrade-4.2.0-{stamp}", {
                "created_at": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T00:00:00", "schema_version": schema,
                "config_version": config, "components": components}, {})

        full = crafted("20260101-000000", SCHEMA_VERSION - 1, CONFIG_VERSION - 1, ["config", "database"])
        config_only = crafted("20260201-000000", SCHEMA_VERSION, CONFIG_VERSION - 1, ["config"])
        current = crafted("20260301-000000", SCHEMA_VERSION, CONFIG_VERSION, ["config", "database"])
        # The newest backup rolls nothing back; the newest one that does is the config-only one.
        self.assertEqual(pick_restore_backup(self.root)["path"], config_only)
        shutil.rmtree(config_only)
        self.assertEqual(pick_restore_backup(self.root)["path"], full)
        shutil.rmtree(full)
        self.assertEqual(pick_restore_backup(self.root)["path"], current)  # nothing rolls back: the newest

    def _v41_rewrites_config(self) -> bytes:
        """v4.1.1 ran in between and saved settings.json in its own (older) format."""
        body = json.dumps({"config_version": CONFIG_VERSION - 1, "k": "4.1.1 写的"}).encode("utf-8")
        (self.root / "config" / "settings.json").write_bytes(body)
        return body

    def _restore_default(self) -> str:
        with mock.patch("app.utils.upgrade_guard.report_restore") as report:
            self.assertEqual(run_restore_command(self.root, None), 0)
        return report.call_args.args[0]

    def test_full_backup_then_newer_config_only_backup_keeps_the_live_database(self):
        create_v3_database(self.db, history_rows=20)
        full = ensure_upgrade_safe(self.root)  # upgrade to 4.2: config + database backed up
        self._write_new_data()
        settings_by_v41 = self._v41_rewrites_config()
        config_only = ensure_upgrade_safe(self.root)  # 4.2 again: only the config is older
        self.assertNotEqual(config_only, full)
        self.assertEqual(_manifest(config_only)["components"], ["config"])
        self._write_new_data()
        live_db = _sha256(self.db)

        text = self._restore_default()
        self.assertEqual(_sha256(self.db), live_db)  # months of data are not replaced by the old backup
        self.assertEqual((self.root / "config" / "settings.json").read_bytes(), settings_by_v41)
        self.assertIn(f"已恢复升级前的配置（{config_only}），数据库保持不变。", text)
        self.assertIn(str(full), text)
        self.assertIn(f'--restore-pre-upgrade "{full}"', text)

    def test_config_only_backup_then_newer_full_backup_restores_the_full_one(self):
        self._current_db()
        config_only = ensure_upgrade_safe(self.root)
        self.assertEqual(_manifest(config_only)["components"], ["config"])
        for suffix in ("", "-wal", "-shm"):
            self.db.with_name(self.db.name + suffix).unlink(missing_ok=True)
        create_v3_database(self.db, history_rows=20)  # an older database is put back in place
        old_db = _sha256(self.db)
        settings_by_v41 = self._v41_rewrites_config()
        full = ensure_upgrade_safe(self.root)
        self.assertEqual(_manifest(full)["components"], ["config", "database"])
        self.assertEqual(pick_restore_backup(self.root)["path"], full)

        text = self._restore_default()
        self.assertEqual(_sha256(self.db), old_db)
        self.assertEqual((self.root / "config" / "settings.json").read_bytes(), settings_by_v41)
        self.assertIn(f"已恢复到升级前的数据（{full}）", text)
        self.assertNotIn("--restore-pre-upgrade", text)

if __name__ == "__main__":
    unittest.main()
