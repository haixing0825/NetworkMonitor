"""R1.3: a default restore needs proof of where the live data comes from.

The database carries an identity the upgrade gave it, an interrupted restore knows what it was about
to replace, and a record that lacks what it must hold proves nothing.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from unittest import mock

from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION, MonitorDatabase
from app.utils.upgrade_guard import UpgradeBlocked, _in_use, ensure_upgrade_safe
from tests.test_v42_restore_guards import _Guarded

IDENTITY = "database_identity"


class _Origin(_Guarded):
    def _sql(self, *statements: str, path: Path | None = None) -> None:
        con = sqlite3.connect(path or self.db)
        try:
            for statement in statements:
                con.execute(statement)
            con.commit()
        finally:
            con.close()

    def _rows(self) -> list[tuple]:
        con = sqlite3.connect(self.db)
        try:
            return con.execute("SELECT id, target_name, check_time FROM check_history ORDER BY id").fetchall()
        finally:
            con.close()

    def _foreign(self, ids: range, *, year: int = 2027) -> None:
        """Put in a database that another install of the same version created on its own."""
        with tempfile.TemporaryDirectory() as other:
            path = Path(other) / "monitor.db"
            MonitorDatabase(path)
            con = sqlite3.connect(path)
            con.executemany(
                "INSERT INTO check_history (id, target_name, target_addr, check_type, status, check_time) "
                "VALUES (?, ?, '192.168.9.9', 'http', 'up', ?)",
                [(i, f"别处-{i}", f"{year}-01-01T00:00:{i:02d}") for i in ids])
            con.commit()
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.close()
            self._remove_db()
            shutil.copyfile(path, self.db)

    def _assert_kept(self, *needles: str) -> str:
        rows = self._rows()
        text = self._assert_refused(*needles)
        self.assertEqual(self._rows(), rows)
        self.assertIn(f'--restore-pre-upgrade "{self._backups()[-1]}"', text)  # what the user may decide to do
        return text


class DatabaseIdentityTests(_Origin):
    """P1-01."""

    def test_other_database_after_an_upgrade_without_history(self) -> None:
        self._upgrade(rows=0)
        self._foreign(range(1, 34))
        self._assert_kept("monitor.db", "身份")
        self.assertEqual(len(self._rows()), 33)
        self.assertEqual(self._restore(self._backups()[0])[0], 0)  # named: the user's decision
        self.assertEqual(self._db_state()[1:], (3, 0))

    def test_other_database_whose_history_looks_cleaned_up(self) -> None:
        self._upgrade(rows=20)
        self._foreign(range(21, 34))
        self._assert_kept()
        self.assertEqual(len(self._rows()), 13)

    def test_other_databases_of_any_shape(self) -> None:
        for name, ids, year in (("same number of rows", range(1, 21), 2026), ("larger ids", range(500, 520), 2026),
                                ("later results", range(1, 21), 2099), ("empty", range(0), 2026)):
            for rows in (0, 20):
                with self.subTest(name=name, rows=rows):
                    self._reset()
                    self._upgrade(rows=rows)
                    self._foreign(ids, year=year)
                    self._assert_kept()

    def test_same_database_goes_on(self) -> None:
        def write() -> None:
            self._write_row()

        def empty() -> None:
            self._write_row()
            self._sql("DELETE FROM check_history")

        def partly() -> None:
            for _ in range(5):
                self._write_row()
            self._sql("DELETE FROM check_history WHERE id <= 10")

        def maintained() -> None:
            for _ in range(3):
                MonitorDatabase(self.db)  # restarts
            con = sqlite3.connect(self.db)
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.execute("VACUUM")
            con.close()

        for rows in (0, 20):
            for use in (lambda: None, write, empty, partly, maintained):
                with self.subTest(rows=rows, use=use.__name__):
                    self._reset()
                    self._upgrade(rows=rows)
                    use()
                    self.assertTrue(self._health()["restorable"])
                    self.assertEqual(self._restore()[0], 0)
                    self.assertEqual(self._db_state()[1:], (3, rows))

    def test_uncheckpointed_writes_do_not_hide_the_identity(self) -> None:
        self._upgrade(rows=0)
        MonitorDatabase(self.db)
        reader = sqlite3.connect(self.db)  # keeps the WAL alive
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM check_history").fetchone()
        self._write_row()
        self.assertGreater(self.db.with_name("monitor.db-wal").stat().st_size, 0)
        self.assertTrue(self._health()["restorable"])

    def test_identity_that_is_missing_or_wrong(self) -> None:
        for statement in (
            f"DELETE FROM app_state WHERE key = '{IDENTITY}'", "DROP TABLE app_state",
            f"UPDATE app_state SET value = '' WHERE key = '{IDENTITY}'",
            f"UPDATE app_state SET value = 'x' WHERE key = '{IDENTITY}'",
            f"UPDATE app_state SET value = '{'0' * 32}' WHERE key = '{IDENTITY}'",
        ):
            for rows in (0, 20):
                with self.subTest(statement=statement, rows=rows):
                    self._reset()
                    self._upgrade(rows=rows)
                    self._sql(statement)
                    self._assert_kept("身份")

    def test_identity_belongs_to_one_upgrade(self) -> None:
        self._upgrade()
        kept = self.root / "first.db"
        shutil.copyfile(self.db, kept)
        self.assertEqual(self._restore()[0], 0)
        self.assertIsNotNone(ensure_upgrade_safe(self.root))  # the same backup, another upgrade
        self.assertEqual(len(self._backups()), 1)
        second = self.root / "second.db"
        shutil.copyfile(self.db, second)
        self._remove_db()
        shutil.copyfile(kept, self.db)
        self._assert_kept("身份")
        self._remove_db()
        shutil.copyfile(second, self.db)
        self.assertEqual(self._restore()[0], 0)

    def test_original_and_its_backup_are_not_marked(self) -> None:
        self._v3_db()
        self._old_config("A")
        before = self.db.read_bytes()
        backup = ensure_upgrade_safe(self.root)
        self.assertEqual((backup / "monitor.db").read_bytes(), before)
        self.assertNotIn(IDENTITY.encode(), before)

    def test_every_new_database_has_an_identity_of_its_own_that_stays(self) -> None:
        found = set()
        for name in ("a", "b"):
            path = self.root / name / "monitor.db"
            first = MonitorDatabase(path).load_app_state()[IDENTITY]
            self.assertEqual(MonitorDatabase(path).load_app_state()[IDENTITY], first)
            found.add(first)
        self.assertEqual(len(found), 2)

    def test_identity_survives_an_interrupted_upgrade(self) -> None:
        for point in ("backed_up", "migrated", "swapped", "db_swapped", "config_written", "config_migrated"):
            with self.subTest(point=point):
                self._reset()
                self._v3_db(rows=0)
                self._old_config("A")
                self._kill_at(point)
                ensure_upgrade_safe(self.root)
                self._write_row()
                self.assertTrue(self._health()["restorable"])
                self._foreign(range(1, 34))
                self._assert_kept()

    def test_records_of_development_versions_prove_nothing(self) -> None:
        self._upgrade()
        record = json.loads(self.record.read_text("utf-8"))
        record.pop(IDENTITY, None)
        self.record.write_text(json.dumps({**record, "format": 1}), encoding="utf-8")
        self.assertIsNone(ensure_upgrade_safe(self.root))
        self._assert_kept("较早的开发版本")
        self.assertEqual(self._restore(self._backups()[0])[0], 0)

    def test_backup_without_any_record(self) -> None:
        self._upgrade(rows=0)
        self.record.unlink()
        self._assert_kept()

    def test_unreadable_file_is_set_aside_and_other_damage_refused(self) -> None:
        self._upgrade()
        self._remove_db()
        self.db.write_bytes(b"not what it was" * 1000)
        self.assertEqual(self._restore()[0], 0)
        kept = [p for p in self.db.parent.iterdir() if p.name.startswith("monitor.db.damaged-")]
        self.assertEqual([p.read_bytes() for p in kept], [b"not what it was" * 1000])
        self.assertEqual(self._db_state()[1:], (3, 20))
        self._reset()
        self._upgrade()
        self._single_page_only()
        before = self._files()
        self.assertEqual(self._restore()[0], 3)
        self.assertEqual(self._files(), before)

    def _single_page_only(self) -> None:
        """A database with a sound header whose content is gone."""
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        size = self.db.stat().st_size
        with self.db.open("r+b") as stream:
            stream.seek(4096)
            stream.write(b"\xff" * (size - 4096))


class ChangedAfterACutRestoreTests(_Origin):
    """P1-02."""

    def _fail_replace(self, number: int) -> None:
        """The restore fails because another program holds the n-th file (Windows sharing violation)."""
        real, seen = os.replace, [0]

        def replace(src, dst):
            if str(src).endswith(".restoring"):
                seen[0] += 1
                if seen[0] >= number:
                    raise PermissionError(13, "sharing violation")
            return real(src, dst)

        with mock.patch("app.utils.fs_retry.os.replace", side_effect=replace), \
                mock.patch("app.utils.fs_retry.time.sleep"):
            code, text = self._restore()
        self.assertEqual(code, 3, text)
        self.assertTrue((self.root / "data" / "restore-in-progress.json").exists())

    def _start(self, number: int = 1, rows: int = 20) -> None:
        self._reset()
        (self.root / "config" / "targets.json").write_text("[]", encoding="utf-8")
        self._upgrade(rows=rows)
        self._fail_replace(number)

    def test_untouched_damaged_database_does_not_stop_the_second_try(self) -> None:
        def garbage() -> None:
            self.db.write_bytes(b"no database at all" * 100)

        def torn() -> None:
            with self.db.open("r+b") as stream:
                stream.seek(100)
                stream.write(b"\xff" * 3000)

        for damage in (garbage, torn):
            for number in (1, 2, 3):
                with self.subTest(damage=damage.__name__, number=number):
                    self._reset()
                    self._upgrade()
                    damage()
                    with mock.patch.object(self, "_restore", lambda real=self._restore: real(
                            self._backups()[0])):
                        self._fail_replace(number)
                    self.assertEqual(self._restore()[0], 0)
                    self.assertEqual(self._db_state()[1:], (3, 20))

    def test_a_full_disk_is_not_a_database_in_use_without_error_codes(self) -> None:
        """Python 3.10 has no sqlite_errorcode."""
        for text, in_use in (("database or disk is full", False), ("database disk image is malformed", False),
                             ("database is locked", True), ("数据库正被其他程序占用，无法完成检查点", True)):
            self.assertEqual(_in_use(sqlite3.OperationalError(text)), in_use, text)
        self.assertTrue(_in_use(ValueError("原库的 -wal 文件在检查点后仍有内容")))

    def test_rows_that_cannot_be_folded_in_are_kept_aside(self) -> None:
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = 13  # SQLITE_FULL: sqlite3 has the name from Python 3.11
        self._upgrade()
        self._leave_a_wal()
        with mock.patch("app.utils.upgrade_guard._checkpoint_source", side_effect=full):
            self._fail_replace(3)
            self.assertEqual(self._restore()[0], 0)
        self.assertEqual(self._db_state()[1:], (3, 20))
        (kept,) = [p for p in self.db.parent.glob("monitor.db.damaged-*") if not p.name.endswith("-wal")]
        with contextlib.closing(sqlite3.connect(kept)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM check_history").fetchone()[0], 21)

    def test_a_cut_while_setting_aside_keeps_the_parts_together(self) -> None:
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = 13  # SQLITE_FULL: sqlite3 has the name from Python 3.11
        real = os.replace
        self._upgrade()
        self._leave_a_wal()

        def replace(src, dst):
            if str(src).endswith("monitor.db-wal"):
                raise PermissionError(13, "sharing violation")
            return real(src, dst)

        with mock.patch("app.utils.upgrade_guard._checkpoint_source", side_effect=full):
            with mock.patch("app.utils.fs_retry.os.replace", side_effect=replace), \
                    mock.patch("app.utils.fs_retry.time.sleep"):
                self.assertEqual(self._restore()[0], 3)
            self.assertFalse(self.db.exists())
            with mock.patch("app.utils.upgrade_guard.datetime") as later:
                later.now.return_value = datetime(2030, 1, 1)
                self._fail_replace(1)  # and once more, before anything else was moved
                code, text = self._restore()
        self.assertEqual(code, 0, text)
        self.assertEqual(self._db_state()[1:], (3, 20))
        (kept,) = [p for p in self.db.parent.glob("monitor.db.damaged-*") if not p.name.endswith("-wal")]
        with contextlib.closing(sqlite3.connect(kept)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM check_history").fetchone()[0], 21)
        self.assertIn(str(kept), text)  # the user is told where the later rows are

    def test_every_part_is_named_even_if_one_cannot_be_read(self) -> None:
        self._start()
        self.settings.write_text(json.dumps({"config_version": "v5"}), encoding="utf-8")
        (self.root / "config" / "targets.json").write_text('[{"name": "x"}]', encoding="utf-8")
        self._assert_kept("settings.json", "targets.json")

    def test_newer_versions_put_to_use_since(self) -> None:
        self._start()
        self._write_row()
        self._sql(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        newer = {"config_version": CONFIG_VERSION + 1, "k": "newer"}
        self.settings.write_text(json.dumps(newer), encoding="utf-8")
        self._assert_kept("monitor.db", f"v{SCHEMA_VERSION + 1}", "settings.json", f"v{CONFIG_VERSION + 1}")
        self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION + 1, 21))
        self.assertEqual(json.loads(self.settings.read_text("utf-8")), newer)

    def test_any_change_of_the_database(self) -> None:
        def row() -> None:
            self._write_row()

        readers: list[sqlite3.Connection] = []

        def wal() -> None:
            MonitorDatabase(self.db)  # switches to WAL mode
            reader = sqlite3.connect(self.db)
            readers.append(reader)
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM check_history").fetchone()
            self._write_row()
            self.assertGreater(self.db.with_name("monitor.db-wal").stat().st_size, 0)

        def other() -> None:
            self._foreign(range(1, 34))

        def newer() -> None:
            self._foreign(range(1, 34))
            self._sql(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

        for number in (1, 2, 3):  # nothing, settings.json, all of the config is back
            for change in (row, wal, other, newer):
                for rows in (0, 20):
                    with self.subTest(number=number, change=change.__name__, rows=rows):
                        self._start(number, rows)
                        change()
                        try:
                            self._assert_kept("monitor.db")
                        finally:
                            while readers:  # Windows does not delete an open file
                                readers.pop().close()

    def test_change_after_the_database_was_replaced(self) -> None:
        self._upgrade()
        with mock.patch("app.utils.upgrade_guard.write_state", side_effect=self._no_final_record()):
            self.assertEqual(self._restore()[0], 3)
        self.assertEqual(self._db_state()[1:], (3, 20))
        saved = self.db.read_bytes()
        self._sql("INSERT INTO app_state VALUES ('x', 'y', 'z')")
        self._assert_kept("monitor.db")
        self._remove_db()
        self.db.write_bytes(saved)
        self.assertEqual(self._restore()[0], 0)

    @staticmethod
    def _no_final_record() -> Callable:
        from app.utils import upgrade_guard
        real = upgrade_guard.write_state

        def write(path, data):
            if data.get("state") == "restored":
                raise OSError(28, "No space left")
            return real(path, data)

        return write

    def test_changed_config_files(self) -> None:
        for number in (1, 2, 3):
            for name, content in (("settings.json", {"config_version": CONFIG_VERSION, "k": "edited"}),
                                  ("settings.json", {"config_version": CONFIG_VERSION + 1}),
                                  ("targets.json", [{"name": "后来加的"}])):
                with self.subTest(number=number, name=name, content=content):
                    self._start(number)
                    (self.root / "config" / name).write_text(json.dumps(content), encoding="utf-8")
                    self._assert_kept(name)

    def test_unchanged_data_can_be_restored_again_and_again(self) -> None:
        for number in (1, 2, 3):
            with self.subTest(number=number):
                self._start(number)
                self.assertTrue(self._health()["restorable"])
                self._fail_replace(number)  # cut a second time
                self.assertEqual(self._restore()[0], 0)
                self.assertEqual(self._db_state()[1:], (3, 20))
                self.assertIn("无需再次恢复", self._restore()[1])

    def test_committed_writes_in_the_wal_are_part_of_what_is_compared(self) -> None:
        self._upgrade()
        self._leave_a_wal()
        self._fail_replace(1)
        self.assertEqual(self._db_state()[2], 21)  # a failed restore loses no row
        self.assertTrue(self._health()["restorable"])
        self.assertEqual(self._restore()[0], 0)

    def _leave_a_wal(self) -> None:
        """What a killed app leaves behind: a committed row that is only in the WAL."""
        wal = self.db.with_name("monitor.db-wal")
        MonitorDatabase(self.db)
        reader = sqlite3.connect(self.db)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM check_history").fetchone()
        self._write_row()
        main, log = self.db.read_bytes(), wal.read_bytes()
        reader.close()
        self._remove_db()
        self.db.write_bytes(main)
        wal.write_bytes(log)
        self.assertGreater(len(log), 0)

    def test_wal_of_a_database_in_use_or_damaged(self) -> None:
        self._upgrade()
        self._leave_a_wal()
        writer = sqlite3.connect(self.db)
        writer.execute("BEGIN IMMEDIATE")
        self.assertEqual(self._restore()[0], 3)  # somebody is using it
        self.assertFalse((self.root / "data" / "restore-in-progress.json").exists())
        writer.close()
        self.assertEqual(self._db_state()[2], 21)
        self._leave_a_wal()
        with self.db.open("r+b") as stream:
            stream.write(b"\0" * 4096)
        self.assertEqual(self._restore(self._backups()[0])[0], 0)
        self.assertEqual(self._db_state()[1:], (3, 20))

    def test_rollback_journal_of_a_killed_write_is_not_applied_to_the_restored_database(self) -> None:
        self._v3_db(200)
        self._old_config()
        original = self._db_state()
        ensure_upgrade_safe(self.root)
        journal = self.db.with_name("monitor.db-journal")
        writer = sqlite3.connect(self.db, isolation_level=None)
        writer.execute("PRAGMA cache_size = 1")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE check_history SET detail = 'x'")
        main, log = self.db.read_bytes(), journal.read_bytes()  # as a power cut would leave them
        writer.close()
        self.db.write_bytes(main)
        journal.write_bytes(log)
        self.assertEqual(self._restore()[0], 0)
        self.assertFalse(journal.exists())
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self._db_state(), original)

    def test_startup_does_not_recommend_to_overwrite_unchecked(self) -> None:
        self._start()
        self._write_row()
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertNotIn(f'--restore-pre-upgrade "{self._backups()[0]}"', cm.exception.hint)

    def test_marker_of_a_development_version(self) -> None:
        self._start()
        marker = self.root / "data" / "restore-in-progress.json"
        state = json.loads(marker.read_text("utf-8"))
        state.pop("before", None)
        marker.write_text(json.dumps({**state, "format": 1}), encoding="utf-8")
        self._assert_kept()
        self.assertEqual(self._restore(self._backups()[0])[0], 0)


class IncompleteRecordTests(_Origin):
    """P2-01."""

    _COMMON = ("format", "state", "backup", "components", "source", "manifest_sha256")
    _VERSIONS = ("schema_from", "schema_to", "config_from", "config_to")

    def _edit(self, path: Path, change: Callable[[dict], object]) -> None:
        state = json.loads(path.read_text("utf-8"))
        change(state)
        path.write_text(json.dumps(state), encoding="utf-8")

    def test_negative_versions_are_refused_before_anything_is_written(self) -> None:
        for part in ("config", "database"):
            with self.subTest(part=part):
                self._reset()
                self._v3_db()
                self._old_config()
                if part == "config":
                    self.settings.write_text(json.dumps({"config_version": -1}), encoding="utf-8")
                else:
                    self._sql("PRAGMA user_version = -1")
                before = self._files()
                with self.assertRaises(UpgradeBlocked) as caught:
                    ensure_upgrade_safe(self.root)
                self.assertIn("-1", caught.exception.reason)
                self.assertEqual(self._files(), before)

    def test_journal_parts_that_contradict(self) -> None:
        for change in (lambda s: s["migrated_db"].update(user_version=SCHEMA_VERSION + 1), lambda s: s.update(format=1),
                       lambda s: s.update(components=["database"])):
            self._reset()
            self._v3_db()
            self._old_config("A")
            self._kill_at("db_swapped")
            self._edit(self.journal, change)
            self._assert_refused("upgrade-")

    def test_reviewed_case(self) -> None:
        self._upgrade()
        self._v3_db(rows=33)
        self._edit(self.record, lambda s: s.pop("schema_to"))
        self._assert_kept("upgrade-last.json")
        self.assertEqual(self._db_state()[1:], (3, 33))

    def _assert_each(self, path: Path, keys: tuple[str, ...], prepare: Callable[[], object]) -> None:
        self._reset()
        prepare()
        sound = path.read_text("utf-8")
        self.assertTrue(self._health()["restorable"])
        for key in keys:
            self.assertIn(key, json.loads(sound))
            for name, change in (("missing", lambda s, k=key: s.pop(k)), ("empty", lambda s, k=key: s.update({k: ""})),
                                 ("null", lambda s, k=key: s.update({k: None})),
                                 ("bool", lambda s, k=key: s.update({k: True})),
                                 ("negative", lambda s, k=key: s.update({k: -1})),
                                 ("list", lambda s, k=key: s.update({k: [1]}))):
                with self.subTest(file=path.name, key=key, change=name):
                    path.write_text(sound, encoding="utf-8")
                    self._edit(path, change)
                    if path.name == "restore-in-progress.json":  # the record repeats it, as a second copy
                        shutil.copyfile(path, self.record)
                    before = self._files()
                    code, text = self._restore()
                    self.assertEqual((code, self._files()), (3, before), text)
                    self.assertFalse(self._health()["restorable"])
                    self.assertTrue(self._health()["problem"])
        self.assertEqual(self._restore(self._backups()[0])[0], 0)  # naming the backup always works

    def test_completed_record(self) -> None:
        self._assert_each(self.record, (*self._COMMON, *self._VERSIONS, "transaction", IDENTITY), self._upgrade)

    def test_marker(self) -> None:
        def cut() -> None:
            self._upgrade()
            with mock.patch("app.utils.upgrade_guard.write_state",
                            side_effect=ChangedAfterACutRestoreTests._no_final_record()):
                self._restore()

        self._assert_each(self.root / "data" / "restore-in-progress.json", (*self._COMMON, "restore", "before"), cut)

    def test_journal(self) -> None:
        for point, more in (("backed_up", ()), ("db_swapped", ("migrated_db",))):
            def cut(point: str = point) -> None:
                self._v3_db()
                self._old_config("A")
                self._kill_at(point)

            self._assert_each(
                self.journal, ("backup", "components", "source", "manifest_sha256", *self._VERSIONS, "transaction",
                               "phase", *more), cut)

    def test_restored_record(self) -> None:
        self._upgrade()
        self.assertEqual(self._restore()[0], 0)
        sound = self.record.read_text("utf-8")
        for key in (*self._COMMON, "restore"):
            with self.subTest(key=key):
                self.record.write_text(sound, encoding="utf-8")
                self._edit(self.record, lambda s, k=key: s.pop(k))
                before = self._files()
                self.assertEqual(self._restore()[0], 3)
                self.assertEqual(self._files(), before)

    def test_contradictions(self) -> None:
        self._upgrade()
        sound = self.record.read_text("utf-8")
        for name, change in (
            ("unknown state", lambda s: s.update(state="done")),
            ("future format", lambda s: s.update(format=99)),
            ("older format with newer fields", lambda s: s.update(format=1)),
            ("not an upgrade", lambda s: s.update(schema_from=s["schema_to"], config_from=s["config_to"])),
            ("backwards", lambda s: s.update(schema_from=9)),
            ("float version", lambda s: s.update(schema_to=float(s["schema_to"]))),
            ("scope without the database", lambda s: s.update(components=["config"])),
            ("source without the database", lambda s: s.update(source={})),
            ("unknown component", lambda s: s.update(components=["config", "database", "x"])),
            ("path as backup", lambda s: s.update(backup="../pre-upgrade-x")),
        ):
            with self.subTest(name=name):
                self.record.write_text(sound, encoding="utf-8")
                self._edit(self.record, change)
                self._assert_refused("upgrade-last.json")
                self.assertIsNone(ensure_upgrade_safe(self.root))  # nothing to do: the app still starts


if __name__ == "__main__":
    unittest.main()
