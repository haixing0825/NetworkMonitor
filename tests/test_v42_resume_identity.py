"""R1.2: an interrupted upgrade is resumed only on the data it was working on.

Same schema version is not the same database. Each phase allows exactly the states
the upgrade itself leaves behind; anything else stops with the database, config,
backup and journal unchanged.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import unittest
from unittest import mock

from app.utils.config import CONFIG_VERSION, ConfigManager
from app.utils.database import SCHEMA_VERSION
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe
from tests._v3_database import create_v3_database
from tests.test_v42_restore_transaction import _Install, _sha256


class _Interrupted(_Install):
    ROWS = 300

    def setUp(self) -> None:
        super().setUp()
        self._fresh()

    def _fresh(self) -> None:
        shutil.rmtree(self.root / "data", ignore_errors=True)
        self._v3_db(self.ROWS)
        self.original_config = self._old_config()
        (self.root / "config" / "targets.json").write_text("[]", encoding="utf-8")
        self.original_db = _sha256(self.db)

    def _tree(self) -> dict[str, str]:
        """Every file that holds data (not an -shm index, nor the killed run's in-progress marker)."""
        return {str(p.relative_to(self.root)): _sha256(p) for p in sorted(self.root.rglob("*"))
                if p.is_file() and not p.name.endswith("-shm") and p.name != "upgrade-in-progress"}

    def _assert_refused_untouched(self, *needles: str) -> str:
        before = self._tree()
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertEqual(self._tree(), before)
        self.assertTrue(self.journal.exists())
        text = f"{cm.exception.reason}\n{cm.exception.hint}"
        self.assertIn(f'--restore-pre-upgrade "{self._backups()[0]}"', text)
        self.assertIn(str(self.journal), text)
        for needle in needles:
            self.assertIn(needle, text)
        return text

    def _assert_restores(self) -> None:
        self.assertEqual(self._restore(self._backups()[0])[0], 0)
        self.assertEqual((_sha256(self.db), self.settings.read_bytes()), (self.original_db, self.original_config))

    def _edit_journal(self, **changes) -> None:
        journal = json.loads(self.journal.read_text("utf-8"))
        for key, value in changes.items():
            if value is KeyError:
                journal.pop(key, None)
            else:
                journal[key] = value
        self.journal.write_text(json.dumps(journal), encoding="utf-8")


class DatabaseIdentityTests(_Interrupted):
    def test_original_whose_backed_up_history_has_expired_is_backed_up_again(self) -> None:
        self._kill_at("backed_up")
        con = sqlite3.connect(self.db)  # the old version ran on for longer than the history is kept
        con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                    "VALUES ('n', '1', 'ping', 'up', '2099-01-01 00:00:00')")
        con.execute("DELETE FROM check_history WHERE check_time < '2098'")
        con.commit()
        con.close()
        ensure_upgrade_safe(self.root)
        self.assertEqual((self._db_state()[1:], len(self._backups())), ((SCHEMA_VERSION, 1), 2))

    def test_other_v4_database_after_the_swap_is_refused(self) -> None:
        for point in ("swapped", "db_swapped", "config_written"):
            with self.subTest(point=point):
                self._fresh()
                self._kill_at(point)
                self._v4_db(rows=0)  # same schema version, another database
                self._assert_refused_untouched()
                self._assert_restores()

    def test_changed_content_of_our_own_database_is_refused(self) -> None:
        self._kill_at("db_swapped")
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM check_history WHERE id = 1")
        con.commit()
        con.close()
        self._assert_refused_untouched()

    def test_rows_waiting_in_a_wal_are_seen(self) -> None:
        self._kill_at("db_swapped")
        copy = self.db.with_name("copy.db")
        shutil.copyfile(self.db, copy)
        con = sqlite3.connect(copy)
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("INSERT INTO app_state (key, value, updated_at) VALUES ('x', '1', 'x')")
        con.commit()
        shutil.copyfile(self.db.with_name("copy.db-wal"), self.db.with_name("monitor.db-wal"))
        con.close()
        for suffix in ("", "-wal", "-shm"):
            self.db.with_name("copy.db" + suffix).unlink(missing_ok=True)
        self._assert_refused_untouched()

    def test_empty_side_files_do_not_matter(self) -> None:
        self._kill_at("db_swapped")
        self.db.with_name("monitor.db-wal").write_bytes(b"")
        self.db.with_name("monitor.db-shm").write_bytes(b"\0" * 32768)
        ensure_upgrade_safe(self.root)
        self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION, self.ROWS))
        self.assertFalse(self.journal.exists())

    def test_missing_or_downgraded_database_after_the_swap_is_refused(self) -> None:
        self._kill_at("db_swapped")
        self._remove_db()
        self._assert_refused_untouched()
        create_v3_database(self.db, history_rows=self.ROWS)
        self._assert_refused_untouched()

    def test_foreign_databases_before_the_swap_are_refused(self) -> None:
        for label, make in (("v4", lambda: self._v4_db(rows=0)), ("v3", lambda: self._v3_db(rows=0)),
                            ("v3 with rows", self._foreign_v3), ("none", self._remove_db)):
            for point in ("backed_up", "verified"):
                with self.subTest(database=label, point=point):
                    self._fresh()
                    self._kill_at(point)
                    make()
                    self._assert_refused_untouched()
                    self._assert_restores()

    def _foreign_v3(self) -> None:
        self._v3_db(self.ROWS + 5)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE check_history SET target_name = 'other site'")
        con.commit()
        con.close()

    def test_the_old_version_writing_on_before_the_swap_is_a_new_upgrade(self) -> None:
        self._kill_at("migrated")
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                    "VALUES ('n', 'x', 'ping', 'up', '2026-12-22T00:00:00')")
        con.commit()
        con.close()
        changed = _sha256(self.db)
        backup = ensure_upgrade_safe(self.root)
        self.assertEqual(_sha256(backup / "monitor.db"), changed)  # everything in it is backed up first
        self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION, self.ROWS + 1))

    def test_refused_database_can_be_kept_by_removing_the_journal(self) -> None:
        self._kill_at("db_swapped")
        self._v4_db(rows=7)
        self._assert_refused_untouched("删除")
        self.journal.unlink()
        ensure_upgrade_safe(self.root)
        self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION, 7))


class ConfigIdentityTests(_Interrupted):
    def test_config_changed_from_outside_is_not_overwritten(self) -> None:
        self._kill_at("db_swapped")
        self._old_config("别的程序改过")
        self._assert_refused_untouched("settings.json")
        self._assert_restores()

    def test_current_version_config_that_is_not_ours_is_refused(self) -> None:
        for point in ("db_swapped", "config_written"):
            with self.subTest(point=point):
                self._fresh()
                self._kill_at(point)
                self.settings.write_text(json.dumps({"config_version": CONFIG_VERSION, "k": "别处来的"}), encoding="utf-8")
                self._assert_refused_untouched("settings.json")

    def test_other_config_files_count_too(self) -> None:
        for change in ("edited", "added", "removed"):
            with self.subTest(change=change):
                self._fresh()
                self._kill_at("db_swapped")
                targets = self.root / "config" / "targets.json"
                extra = self.root / "config" / "topology_layout.json"
                extra.unlink(missing_ok=True)
                if change == "edited":
                    targets.write_text('[{"name": "x"}]', encoding="utf-8")
                elif change == "added":
                    extra.write_text("{}", encoding="utf-8")
                else:
                    targets.unlink()
                self._assert_refused_untouched("topology_layout.json" if change == "added" else "targets.json")
                extra.unlink(missing_ok=True)

    def test_config_already_migrated_by_this_upgrade_is_accepted(self) -> None:
        self._kill_at("config_written")
        migrated = self.settings.read_bytes()
        self._edit_journal(migrated_config=KeyError)  # also without the fingerprint in the journal
        ensure_upgrade_safe(self.root)
        self.assertEqual(self.settings.read_bytes(), migrated)
        self.assertFalse(self.journal.exists())

    def test_config_only_upgrade_with_a_database_put_back_to_v3_is_refused(self) -> None:
        self._v4_db()
        self._kill_at("db_swapped")
        self._v3_db()
        self._assert_refused_untouched()


class JournalValidationTests(_Interrupted):
    def test_broken_fields_stop_with_advice(self) -> None:
        good_db = {"bytes": 1, "sha256": "0" * 64}
        cases = [
            {"phase": KeyError}, {"phase": "done"}, {"phase": 3}, {"phase": ["db_swapped"]}, {"backup": KeyError},
            {"backup": "../../x"}, {"backup": 7}, {"source": KeyError}, {"source": []}, {"source": {}},
            {"source": {"monitor.db": 5}}, {"source": {"monitor.db": {"bytes": "1", "sha256": "x"}}},
            {"schema_from": "3"}, {"schema_from": KeyError}, {"config_from": 2.5}, {"config_from": KeyError},
            {"schema_to": KeyError}, {"config_to": KeyError}, {"schema_to": SCHEMA_VERSION + 1},
            {"config_to": CONFIG_VERSION + 1}, {"migrated_db": None}, {"migrated_db": KeyError}, {"migrated_db": []},
            {"migrated_db": {}}, {"migrated_db": {**good_db, "bytes": True}}, {"migrated_db": {**good_db, "sha256": 4}},
            {"migrated_config": 5},
        ]
        self._kill_at("db_swapped")
        kept, before = self.journal.read_bytes(), self._db_state()
        backup = self._backups()[0]
        for change in cases:
            with self.subTest(change=str(change)):
                self.journal.write_bytes(kept)
                self._edit_journal(**change)
                body = self.journal.read_bytes()
                with self.assertRaises(UpgradeBlocked) as cm:
                    ensure_upgrade_safe(self.root)
                self.assertIn(str(backup), cm.exception.hint)
                self.assertEqual((self.journal.read_bytes(), self._db_state()), (body, before))
        for body in (b"", b"null", b"[]", b"\xff\xfe\x00", b"[" * 100000):
            with self.subTest(body=body[:8]):
                self.journal.write_bytes(body)
                with self.assertRaises(UpgradeBlocked) as cm:
                    ensure_upgrade_safe(self.root)
                self.assertIn(str(backup), cm.exception.hint)
        self.journal.write_bytes(kept)
        self.assertEqual(ensure_upgrade_safe(self.root), backup)

    def test_broken_backup_manifest_stops_with_advice(self) -> None:
        self._kill_at("db_swapped")
        manifest = self._backups()[0] / "manifest.json"
        good = json.loads(manifest.read_text("utf-8"))
        for body in ([], {**good, "files": []}, {**good, "files": {"monitor.db": 1}}, {**good, "source": []},
                     {**good, "files": {}}):
            with self.subTest(body=str(body)[:40]):
                manifest.write_text(json.dumps(body), encoding="utf-8")
                self._assert_refused_untouched()


    def test_unexpected_error_still_ends_in_a_message(self) -> None:
        self._kill_at("db_swapped")
        with mock.patch("app.utils.upgrade_guard._verify_journal_backup", side_effect=KeyError("sha256")), \
                self.assertLogs("network_monitor.upgrade", "ERROR"), self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn("--restore-pre-upgrade", cm.exception.hint)
        self.assertTrue(self.journal.exists())


class LockAndSpaceTests(_Interrupted):
    def test_finished_upgrade_whose_journal_stays_locked_starts_with_new_data(self) -> None:
        with mock.patch("app.utils.upgrade_guard._remove_journal", side_effect=PermissionError(13, "locked")), \
                self.assertLogs("network_monitor.upgrade", "WARNING"):
            ensure_upgrade_safe(self.root)
        self.assertTrue(self.journal.exists())
        self._write_row()
        ConfigManager(self.root).save_settings({"k": "用户后来改的"})
        rows, config = self._db_state()[2], self.settings.read_bytes()
        ensure_upgrade_safe(self.root)
        self.assertEqual((self._db_state()[2], self.settings.read_bytes()), (rows, config))
        self.assertFalse(self.journal.exists())

    def test_checks_take_no_second_backup_and_no_extra_room(self) -> None:
        self._kill_at("db_swapped")
        with mock.patch("app.utils.upgrade_guard.shutil.disk_usage", return_value=mock.Mock(free=64 * 1024)):
            ensure_upgrade_safe(self.root)
        self.assertEqual(len(self._backups()), 1)


if __name__ == "__main__":
    unittest.main()
