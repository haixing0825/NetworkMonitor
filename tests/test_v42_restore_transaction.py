"""R1.3: a default restore undoes the upgrade that actually ran last, whatever backup that upgrade used.

Backups are reused, so "newest backup" and "backup of the last upgrade" are different
things. The upgrade records the backup it used (data/upgrade-last.json); the default
restore follows an unfinished upgrade first, then that record, and stops with advice
instead of falling back to another backup that would replace the database.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.utils import upgrade_guard
from app.utils.config import CONFIG_VERSION, ConfigManager
from app.utils.database import SCHEMA_VERSION, MonitorDatabase, apply_schema
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe, restore_backup, run_restore_command
from app.web.routers.platform_health import _latest_backup
from tests._v3_database import create_v3_database

REPO_ROOT = Path(__file__).resolve().parents[1]
_CHILD = """
import os, sys
from pathlib import Path
from app.utils import db_migration, upgrade_guard
db_migration.FAULT_HOOK = lambda p: os._exit(9) if p == sys.argv[1] else None
upgrade_guard.ensure_upgrade_safe(Path(sys.argv[2]))
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _Install(unittest.TestCase):
    """One synthetic install in a temporary directory."""

    def setUp(self) -> None:
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        self.settings = self.root / "config" / "settings.json"
        self.settings.parent.mkdir(parents=True)
        (self.root / "config" / "targets.json").write_text("[]", encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        self.journal = self.root / "data" / "upgrade-state.json"
        self.record = self.root / "data" / "upgrade-last.json"

    def _old_config(self, mark: str = "旧") -> bytes:
        body = json.dumps({"config_version": CONFIG_VERSION - 1, "k": mark}).encode("utf-8")
        self.settings.write_bytes(body)
        return body

    def _remove_db(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            self.db.with_name(self.db.name + suffix).unlink(missing_ok=True)

    def _v3_db(self, rows: int = 20) -> None:
        self._remove_db()
        create_v3_database(self.db, history_rows=rows)

    def _v4_db(self, rows: int = 20) -> None:
        self._v3_db(rows)
        con = sqlite3.connect(self.db)
        try:
            apply_schema(con)
        finally:
            con.close()

    def _write_row(self, name: str = "新数据") -> None:
        MonitorDatabase(self.db).save_result(
            {"name": name, "address": "10.0.0.1", "check_type": "ping"},
            {"status": "up", "latency": 1.0, "error_msg": "", "error_kind": "ok", "check_time": "2026-12-22T10:00:00"})

    def _db_state(self) -> tuple[str, int, int]:
        """(file sha256, schema version, history rows)."""
        con = sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            version = int(con.execute("PRAGMA user_version").fetchone()[0])
            rows = int(con.execute("SELECT COUNT(*) FROM check_history").fetchone()[0])
        finally:
            con.close()
        return _sha256(self.db), version, rows

    def _backups(self) -> list[Path]:
        return sorted(p for p in (self.root / "data" / "backups").glob("pre-upgrade-*") if p.suffix != ".partial")

    def _restore(self, directory: Path | None = None) -> tuple[int, str]:
        with mock.patch("app.utils.upgrade_guard.report_restore") as report:
            code = run_restore_command(self.root, str(directory) if directory else None)
        return code, report.call_args.args[0]

    def _kill_at(self, point: str) -> None:
        proc = subprocess.run([sys.executable, "-c", _CHILD, point, str(self.root)], cwd=REPO_ROOT, timeout=120,
                              env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 9, proc.stderr)

    def _health(self) -> dict | None:
        return _latest_backup(SimpleNamespace(config=SimpleNamespace(root=self.root)))

    def _mixed_history(self) -> tuple[Path, Path]:
        """Config-only backup A, then full backup B, then an upgrade that reuses A."""
        self._v4_db()
        self._old_config()
        a = ensure_upgrade_safe(self.root)
        self._v3_db()
        self._old_config("B 之前")
        b = ensure_upgrade_safe(self.root)
        self.assertNotEqual(a, b)
        self._write_row()
        before = self._db_state()
        self.assertEqual(self._restore(a)[0], 0)
        self.assertEqual(self._db_state(), before)
        self.assertEqual(ensure_upgrade_safe(self.root), a)  # reused, although B is newer
        return a, b


class ReviewedCasesTests(_Install):
    def test_a_corrupt_json_in_config_does_not_block_the_upgrade(self) -> None:
        self._v3_db()
        self._old_config()
        broken = self.root / "config" / "topology_layout.broken-20261201-000000.json"  # as the app leaves it
        broken.write_text('{"a": ', encoding="utf-8")
        backup = ensure_upgrade_safe(self.root)
        self.assertEqual((backup / "config" / broken.name).read_text("utf-8"), '{"a": ')
        self.assertEqual(self._db_state()[1], SCHEMA_VERSION)
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual(self._db_state()[1], 3)

    def test_data_put_back_by_hand_is_not_overwritten_by_the_old_record(self) -> None:
        self._v3_db()
        self._old_config()
        backup = ensure_upgrade_safe(self.root)
        self._remove_db()
        shutil.copyfile(backup / "monitor.db", self.db)
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO app_state (key, value, updated_at) VALUES ('new', '1', 'x')") if con.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'app_state'").fetchone() else con.execute(
            "DELETE FROM check_history WHERE id = 1")
        con.commit()
        con.close()
        before = self._db_state()
        code, text = self._restore()
        self.assertEqual((code, self._db_state()), (3, before))
        self.assertIn(str(backup), text)
        self.assertFalse(self._health()["restorable"])
        self.assertEqual(self._restore(backup)[0], 0)

    def test_a_corrupt_live_file_is_named_in_the_refusal(self) -> None:
        self._v3_db()
        self._old_config()
        (self.root / "config" / "targets.json").write_text("{no", encoding="utf-8")
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn(str(self.root / "config" / "targets.json"), cm.exception.reason)
        self.assertEqual(self._db_state()[1], 3)

    def test_a_real_leftover_wal_does_not_reach_the_restored_database(self) -> None:
        self._v3_db()
        self._old_config()
        ensure_upgrade_safe(self.root)
        copy = self.db.with_name("copy.db")
        shutil.copyfile(self.db, copy)
        con = sqlite3.connect(copy)
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("DELETE FROM check_history")
        con.commit()
        shutil.copyfile(copy.with_name("copy.db-wal"), self.db.with_name("monitor.db-wal"))
        con.close()
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual([p.name for p in self.db.parent.glob("monitor.db*")], ["monitor.db"])
        self.assertEqual(self._db_state()[1:], (3, 20))

    def test_a_backup_that_is_not_the_recorded_one_is_refused(self) -> None:
        self._v3_db()
        self._old_config()
        manifest = ensure_upgrade_safe(self.root) / "manifest.json"
        content = json.loads(manifest.read_text("utf-8"))
        content["source"]["monitor.db"]["sha256"] = "0" * 64
        manifest.write_text(json.dumps(content), encoding="utf-8")
        before = self._db_state()
        self.assertEqual((self._restore()[0], self._db_state()), (3, before))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_restored_config_stays_private(self) -> None:
        self._v3_db()
        self._old_config()
        self.settings.chmod(0o600)
        old = os.umask(0o022)
        try:
            ensure_upgrade_safe(self.root)
            self.assertEqual(self._restore()[0], 0)
        finally:
            os.umask(old)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)

    def _half_restored(self) -> Path:
        self._v3_db()
        self._old_config()
        backup = ensure_upgrade_safe(self.root)
        with mock.patch.object(upgrade_guard, "replace_with_retry", side_effect=OSError("locked")):
            self.assertEqual(self._restore()[0], 3)
        self.assertEqual(json.loads(self.record.read_text("utf-8"))["state"], "restoring")
        return backup

    def test_half_restore_with_a_lost_backup_explains_the_last_resort(self) -> None:
        shutil.rmtree(self._half_restored())
        code, text = self._restore()
        self.assertEqual(code, 3)
        self.assertIn(str(self.record), text)
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn(str(self.record), cm.exception.hint)

    def test_config_only_backup_cannot_finish_a_half_restored_database(self) -> None:
        self._half_restored()
        other = self.root / "data" / "backups" / "pre-upgrade-4.2.0-20261201-000000"
        (other / "config").mkdir(parents=True)
        shutil.copyfile(self.settings, other / "config" / "settings.json")
        info = {"bytes": self.settings.stat().st_size, "sha256": _sha256(self.settings)}
        (other / "manifest.json").write_text(json.dumps({
            "components": ["config"], "config_version": CONFIG_VERSION - 1, "schema_version": SCHEMA_VERSION,
            "files": {"config/settings.json": info}, "source": {}}), encoding="utf-8")
        self.assertEqual(self._restore(other)[0], 3)
        self.assertEqual(json.loads(self.record.read_text("utf-8"))["state"], "restoring")
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual(self._db_state()[1], 3)

    def test_staged_copies_of_a_killed_restore_are_removed_at_the_next_start(self) -> None:
        self._v3_db()
        self._old_config()
        ensure_upgrade_safe(self.root)
        staged = [self.db.with_name("monitor.db.restoring"), self.settings.with_name("settings.json.restoring")]
        for path in staged:
            path.write_bytes(b"x" * 100)
        self.assertIsNone(ensure_upgrade_safe(self.root))
        self.assertEqual([p for p in staged if p.exists()], [])


class DefaultRestoreFollowsTheLastUpgradeTests(_Install):
    def test_reused_config_only_backup_is_restored_and_the_database_is_untouched(self) -> None:
        a, _ = self._mixed_history()
        self._write_row("升级后继续写入")
        before = self._db_state()
        self.assertEqual(before[1:], (SCHEMA_VERSION, 22))
        code, text = self._restore()
        self.assertEqual(code, 0, text)
        self.assertEqual(self._db_state(), before)
        self.assertIn(str(a), text)
        self.assertIn("数据库保持不变", text)
        self.assertEqual(json.loads(self.settings.read_text("utf-8")), {"config_version": CONFIG_VERSION - 1, "k": "旧"})

    def test_config_only_restore_leaves_live_wal_and_shm_alone(self) -> None:
        self._mixed_history()
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA wal_autocheckpoint = 0")
        con.execute("INSERT INTO app_state (key, value, updated_at) VALUES ('wal', '1', 'x')")
        con.commit()
        files = [self.db.with_name(self.db.name + suffix) for suffix in ("", "-wal", "-shm")]
        self.assertGreater(files[1].stat().st_size, 0)
        before = [(_sha256(p), p.stat().st_ino) for p in files]
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual([(_sha256(p), p.stat().st_ino) for p in files], before)

    def test_record_names_the_backup_used_whether_new_or_reused(self) -> None:
        self._v3_db()
        self._old_config()
        first = ensure_upgrade_safe(self.root)
        record = json.loads(self.record.read_text("utf-8"))
        self.assertEqual((record["state"], record["backup"], record["components"]),
                         ("completed", first.name, ["config", "database"]))
        self._restore()
        self.assertEqual(ensure_upgrade_safe(self.root), first)
        record = json.loads(self.record.read_text("utf-8"))
        self.assertEqual((record["state"], record["backup"]), ("completed", first.name))
        self.assertFalse(self.journal.exists())

    def test_deleted_or_damaged_backup_never_falls_back_to_another_one(self) -> None:
        for damage in ("deleted", "manifest", "content"):
            with self.subTest(damage=damage):
                shutil.rmtree(self.root / "data", ignore_errors=True)
                a, b = self._mixed_history()
                if damage == "deleted":
                    shutil.rmtree(a)
                elif damage == "manifest":
                    (a / "manifest.json").write_text("{", encoding="utf-8")
                else:
                    path = a / "config" / "settings.json"
                    path.write_bytes(path.read_bytes().replace(b"{", b"[", 1))  # same size
                before, config = self._db_state(), self.settings.read_bytes()
                code, text = self._restore()
                self.assertEqual(code, 3, text)
                self.assertEqual((self._db_state(), self.settings.read_bytes()), (before, config))
                self.assertIn(str(a), text)
                self.assertIn(f'--restore-pre-upgrade "{b}"', text)  # offered, never taken
                if damage != "content":  # the page checks presence and sizes, not every byte
                    self.assertFalse(self._health()["restorable"])
                self.assertEqual(Path(self._health()["path"]), a)

    def test_unreadable_record_blocks_the_default_restore_but_not_the_explicit_one(self) -> None:
        a, _ = self._mixed_history()
        before = self._db_state()
        for body in ("", "{", "[]", '{"state": "completed"}', '{"state": "x", "backup": "pre-upgrade-1", "source": {}}',
                     '{"state": "completed", "backup": "../x", "source": {}}', "[" * 100000):
            self.record.write_text(body, encoding="utf-8")
            code, text = self._restore()
            self.assertEqual(code, 3, body[:80])
            self.assertIn(str(self.record), text)
            self.assertEqual(self._db_state(), before)
        self.assertEqual(self._restore(a)[0], 0)

    def test_health_page_names_what_a_default_restore_would_use(self) -> None:
        a, _ = self._mixed_history()
        latest = self._health()
        self.assertEqual((Path(latest["path"]), latest["config_only"], latest["restorable"]), (a, True, True))
        self.assertIn(str(a), self._restore()[1])

    def test_interrupted_upgrade_wins_over_the_last_finished_one(self) -> None:
        for point in ("swapped", "db_swapped", "config_migrated"):
            with self.subTest(point=point):
                shutil.rmtree(self.root / "data", ignore_errors=True)
                a, _ = self._mixed_history()
                self._v3_db(rows=33)
                original = self._db_state()
                config = self._old_config("第三次")
                self._kill_at(point)
                self.assertEqual(Path(self._health()["path"]).name, json.loads(self.journal.read_text("utf-8"))["backup"])
                code, text = self._restore()
                self.assertEqual(code, 0, text)
                self.assertNotIn(f"{a}）", text)
                self.assertEqual(self._db_state(), original)
                self.assertEqual(self.settings.read_bytes(), config)
                self.assertFalse(self.journal.exists())

    def test_interrupted_upgrade_with_a_lost_backup_or_journal_blocks(self) -> None:
        self._mixed_history()
        self._v3_db(rows=33)
        self._old_config("第三次")
        self._kill_at("db_swapped")
        name = json.loads(self.journal.read_text("utf-8"))["backup"]
        kept, before = self.journal.read_bytes(), self._db_state()
        self.journal.write_text("{", encoding="utf-8")
        self.assertEqual(self._restore()[0], 3)
        self.journal.write_bytes(kept)
        shutil.rmtree(self.root / "data" / "backups" / name)
        code, text = self._restore()
        self.assertEqual(code, 3, text)
        self.assertIn(name, text)
        self.assertEqual(self._db_state(), before)
        self.assertEqual(self.journal.read_bytes(), kept)

    def test_rows_written_after_an_interruption_that_changed_nothing_are_not_overwritten(self) -> None:
        self._v3_db()
        self._old_config()
        self._kill_at("backed_up")
        con = sqlite3.connect(self.db)  # back to v4.1.1 for a while
        con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                    "VALUES ('n', 'x', 'ping', 'up', '2026-12-22T00:00:00')")
        con.commit()
        con.close()
        before = self._db_state()
        code, text = self._restore()
        self.assertEqual(code, 3, text)
        self.assertEqual(self._db_state(), before)
        self.assertEqual(self._restore(self._backups()[0])[0], 0)  # explicit is the user's decision


class RestoreSequenceTests(_Install):
    def test_repeated_default_restore_is_a_no_op_that_keeps_later_data(self) -> None:
        self._v3_db()
        self._old_config()
        backup = ensure_upgrade_safe(self.root)
        self.assertEqual(self._restore()[0], 0)
        con = sqlite3.connect(self.db)  # the old version runs on and writes
        con.execute("INSERT INTO app_state (key, value, updated_at) VALUES ('after', '1', 'x')")
        con.commit()
        con.close()
        before = self._db_state()
        code, text = self._restore()
        self.assertEqual(code, 0)
        self.assertIn("无需再次恢复", text)
        self.assertEqual(self._db_state(), before)
        self.assertFalse(self._health()["restorable"])
        self.assertEqual(self._restore(backup)[0], 0)  # explicit still works
        self.assertNotEqual(self._db_state(), before)

    def test_upgrade_after_restore_is_the_one_undone_next(self) -> None:
        self._v3_db()
        self._old_config()
        first = ensure_upgrade_safe(self.root)
        self._restore()
        self._write_v3_row()
        original = self._db_state()
        second = ensure_upgrade_safe(self.root)
        self.assertNotEqual(first, second)
        self.assertIn(str(second), self._restore()[1])
        self.assertEqual(self._db_state(), original)
        self.assertIn("无需再次恢复", self._restore()[1])  # a second rollback never reaches back to the first

    def _write_v3_row(self) -> None:
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO app_state (key, value, updated_at) VALUES ('v3', '1', 'x')")
        con.commit()
        con.close()

    def test_restore_cut_short_blocks_startup_until_it_is_run_again(self) -> None:
        self._v3_db()
        config = self._old_config()
        original = self._db_state()
        ensure_upgrade_safe(self.root)
        real, calls = os.replace, []

        def cut(src, dst):
            if str(src).endswith(".restoring"):
                calls.append(dst)
                if len(calls) == 2:
                    raise KeyboardInterrupt  # stands in for a power cut between two files
            return real(src, dst)

        with mock.patch("app.utils.fs_retry.os.replace", side_effect=cut), self.assertRaises(KeyboardInterrupt):
            restore_backup(self.root, self._backups()[0])
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn("恢复没有完成", cm.exception.reason)
        self.assertIn("--restore-pre-upgrade", cm.exception.hint)
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual((self._db_state(), self.settings.read_bytes()), (original, config))
        ensure_upgrade_safe(self.root)

    def test_journal_that_outlives_its_restore_is_void(self) -> None:
        self._v3_db()
        self._old_config()
        self._kill_at("db_swapped")
        with mock.patch("app.utils.upgrade_guard._remove_journal", side_effect=PermissionError(13, "locked")):
            self.assertEqual(self._restore()[0], 3)  # data is back, the journal could not be deleted
        self.assertTrue(self.journal.exists())
        original = self._db_state()
        self.assertEqual(original[1], 3)
        code, text = self._restore()
        self.assertEqual((code, "无需再次恢复" in text), (0, True))
        backup = ensure_upgrade_safe(self.root)  # upgrades afresh instead of resuming the undone upgrade
        self.assertEqual(self._db_state()[1], SCHEMA_VERSION)
        self.assertIn(str(backup), self._restore()[1])
        self.assertEqual(self._db_state(), original)


class RecordDurabilityTests(_Install):
    def test_torn_record_write_leaves_the_previous_record(self) -> None:
        self._v3_db()
        self._old_config()
        ensure_upgrade_safe(self.root)
        before = self.record.read_bytes()
        with mock.patch("app.utils.upgrade_record.os.fsync", side_effect=OSError(28, "No space left")), \
                self.assertRaises(OSError):
            upgrade_guard.write_state(self.record, {"state": "restored"})
        self.assertEqual(self.record.read_bytes(), before)

    def test_record_that_cannot_be_written_keeps_the_journal_as_the_record(self) -> None:
        self._mixed_history()
        self._old_config("又一次")
        real = upgrade_guard.write_state

        def locked(path, data):
            if Path(path).name == "upgrade-last.json":
                raise PermissionError(13, "locked")
            return real(path, data)

        with mock.patch("app.utils.upgrade_guard.write_state", side_effect=locked), \
                self.assertLogs("network_monitor.upgrade", "WARNING"):
            backup = ensure_upgrade_safe(self.root)  # the upgrade itself is complete: startup goes on
        self.assertEqual(json.loads(self.journal.read_text("utf-8"))["phase"], "config_migrated")
        self._write_row()  # the app runs
        before = self._db_state()
        self.assertEqual(Path(self._health()["path"]), backup)
        self.assertEqual(ensure_upgrade_safe(self.root), backup)  # the next start writes it
        self.assertFalse(self.journal.exists())
        self.assertEqual(json.loads(self.record.read_text("utf-8"))["backup"], backup.name)
        self.assertEqual(self._db_state(), before)

    def test_finished_upgrade_with_a_leftover_journal_starts_even_without_its_backup(self) -> None:
        self._v3_db()
        self._old_config()
        self._kill_at("config_migrated")
        self._write_row()
        shutil.rmtree(self._backups()[0])
        before = self._db_state()
        ensure_upgrade_safe(self.root)
        self.assertEqual(self._db_state(), before)
        self.assertFalse(self.journal.exists())


class BackupsWithoutARecordTests(_Install):
    """Backups written before the record existed."""

    def test_single_backup_has_to_be_named(self) -> None:
        self._v3_db()
        self._old_config()
        original = self._db_state()
        backup = ensure_upgrade_safe(self.root)
        self.record.unlink(missing_ok=True)
        before = self._db_state()
        code, text = self._restore()  # nothing proves that the live database came from it
        self.assertEqual((code, self._db_state()), (3, before))
        self.assertIn(f'--restore-pre-upgrade "{backup}"', text)
        self.assertEqual(self._restore(backup)[0], 0)
        self.assertEqual(self._db_state(), original)

    def test_ambiguous_backups_that_would_replace_the_database_need_an_explicit_choice(self) -> None:
        a, b = self._mixed_history()
        self.record.unlink(missing_ok=True)
        before = self._db_state()
        code, text = self._restore()
        self.assertEqual(code, 3, text)
        self.assertEqual(self._db_state(), before)
        for backup in (a, b):
            self.assertIn(f'--restore-pre-upgrade "{backup}"', text)
        self.assertFalse(self._health()["restorable"])
        (a / "manifest.json").write_text("{", encoding="utf-8")  # an unreadable one is not ignored either
        self.assertEqual(self._restore()[0], 3)
        self.assertEqual(self._db_state(), before)
        self.assertEqual(self._restore(b)[0], 0)

    def test_newest_config_only_backup_needs_no_choice(self) -> None:
        self._v3_db()
        self._old_config()
        ensure_upgrade_safe(self.root)
        self._write_row()
        ConfigManager(self.root).save_settings({"k": "x"})
        self._old_config("4.1.1 写的")
        newest = ensure_upgrade_safe(self.root)
        self.record.unlink(missing_ok=True)
        before = self._db_state()
        self.assertIn(str(newest), self._restore()[1])
        self.assertEqual(self._db_state(), before)


if __name__ == "__main__":
    unittest.main()
