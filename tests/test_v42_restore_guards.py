"""R1.3: a default restore only replaces data the recorded upgrade produced, a restore that was cut
short is never forgotten, and a backup stays bound to the upgrade that took it."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from app.utils import upgrade_guard
from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe, restore_backup
from tests.test_v42_restore_transaction import _Install, _sha256


class _Guarded(_Install):
    def _files(self) -> dict[str, str]:
        """Everything a refused restore must leave alone (an -shm index and the note that an
        upgrade is running hold no data)."""
        return {str(p.relative_to(self.root)): _sha256(p) for p in sorted(self.root.rglob("*"))
                if p.is_file() and not p.name.endswith("-shm") and p.name != "upgrade-in-progress"}

    def _assert_refused(self, *needles: str) -> str:
        before = self._files()
        self.assertFalse(self._health()["restorable"])
        code, text = self._restore()
        self.assertEqual((code, self._files()), (3, before), text)
        self.assertTrue(self._health()["problem"])
        for needle in needles:
            self.assertIn(needle, text)
        return text

    def _upgrade(self, rows: int = 20, mark: str = "A") -> Path:
        self._v3_db(rows)
        self._old_config(mark)
        backup = ensure_upgrade_safe(self.root)
        assert backup is not None
        return backup

    def _reset(self) -> None:
        shutil.rmtree(self.root / "data", ignore_errors=True)


class ForeignDataTests(_Guarded):
    """P1-01: what a default restore may replace, in every state an upgrade can be left in."""

    def _leave_at(self, point: str) -> None:
        self._reset()
        self._v3_db()
        self._old_config("A")
        if point == "completed":
            ensure_upgrade_safe(self.root)
        else:
            self._kill_at(point)

    def test_old_database_put_back_is_not_overwritten(self) -> None:
        for point in ("config_migrated", "completed"):
            with self.subTest(point=point):
                self._leave_at(point)
                self._v3_db(rows=33)
                self._assert_refused(str(self._backups()[0]), "--restore-pre-upgrade")
                self.assertEqual(self._db_state()[1:], (3, 33))

    def test_old_config_put_back_is_not_overwritten(self) -> None:
        for point in ("config_migrated", "completed"):
            with self.subTest(point=point):
                self._leave_at(point)
                self._write_row()
                self._old_config("B")
                self._assert_refused("settings.json")
                self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION, 21))
                self.assertEqual(json.loads(self.settings.read_text("utf-8"))["k"], "B")

    def test_both_put_back_are_not_overwritten(self) -> None:
        for point in ("config_migrated", "completed"):
            with self.subTest(point=point):
                self._leave_at(point)
                self._v3_db(rows=33)
                self._old_config("B")
                self._assert_refused()
                self.assertEqual(self._restore(self._backups()[0])[0], 0)  # explicit: the user's decision
                self.assertEqual(self._db_state()[1:], (3, 20))

    def test_another_current_database_is_not_overwritten(self) -> None:
        self._leave_at("completed")
        self._v4_db(rows=33)  # same version, but it does not contain the backed-up history
        con = sqlite3.connect(self.db)
        con.execute("UPDATE check_history SET target_name = 'other'")
        con.commit()
        con.close()
        self._assert_refused()

    def test_changes_after_an_interruption_are_not_overwritten(self) -> None:
        for point in ("backed_up", "swapped", "db_swapped"):
            with self.subTest(point=point, changed="database"):
                self._leave_at(point)
                self._v3_db(rows=33)
                self._assert_refused()
            with self.subTest(point=point, changed="config"):
                self._leave_at(point)
                self._old_config("B")
                self._assert_refused("settings.json")
            with self.subTest(point=point, changed="nothing"):
                self._leave_at(point)
                self.assertTrue(self._health()["restorable"])
                self.assertEqual(self._restore()[0], 0)
                self.assertEqual(self._db_state()[1:], (3, 20))

    def test_normal_use_after_an_upgrade_can_still_be_rolled_back(self) -> None:
        self._leave_at("completed")
        self._write_row()
        settings = json.loads(self.settings.read_text("utf-8"))
        self.settings.write_text(json.dumps({**settings, "k": "用户后来改的"}), encoding="utf-8")
        self.assertTrue(self._health()["restorable"])
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual(self._db_state()[1:], (3, 20))

    def test_history_that_has_expired_since_can_still_be_rolled_back(self) -> None:
        for statement in ("DELETE FROM check_history WHERE id <= 20", "DELETE FROM check_history"):
            with self.subTest(statement=statement):
                self._leave_at("completed")
                con = sqlite3.connect(self.db)
                con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                            "VALUES ('n', 'x', 'ping', 'up', '2099-01-01T00:00:00')")
                con.execute(statement)
                con.commit()
                con.close()
                self.assertEqual(self._restore()[0], 0)

    def test_damaged_data_can_be_restored(self) -> None:
        for broken in (self.db, self.settings):
            for how in (lambda p: p.write_bytes(b"not what it was" * 1000), lambda p: p.unlink()):
                with self.subTest(broken=broken.name):
                    self._leave_at("completed")
                    self._drop_side_files()
                    how(broken)
                    self.assertEqual(self._restore()[0], 0)
                    self.assertEqual(self._db_state()[1:], (3, 20))

    def _drop_side_files(self) -> None:
        for suffix in ("-wal", "-shm"):
            self.db.with_name(self.db.name + suffix).unlink(missing_ok=True)

    def test_config_only_rollback_judges_the_config_only(self) -> None:
        self._mixed_history()
        before = self._db_state()
        self._old_config("B")
        self._assert_refused("settings.json")
        self.assertEqual(self._db_state(), before)

    def test_backup_without_a_record_is_judged_as_well(self) -> None:
        self._leave_at("completed")
        self.record.unlink()
        self._old_config("B")
        self._assert_refused("settings.json")


class InterruptedRestoreTests(_Guarded):
    """P1-02: at every point a restore can be cut, the next start continues safely or stops."""

    def _restoring(self) -> Path:
        backup = self._upgrade()
        self._write_row()
        return backup

    def _cut(self, backup: Path, *, replaces: int | None = None, writes: int | None = None) -> None:
        """Run the restore and cut it (as a power cut would) before the n-th file or state write."""
        real_replace, real_write, seen = os.replace, upgrade_guard.write_state, {"r": 0, "w": 0}

        def replace(src, dst):
            if str(src).endswith(".restoring"):
                seen["r"] += 1
                if seen["r"] == replaces:
                    raise KeyboardInterrupt
            return real_replace(src, dst)

        def write(path, data):
            seen["w"] += 1
            if seen["w"] == writes:
                raise KeyboardInterrupt
            return real_write(path, data)

        with mock.patch("app.utils.fs_retry.os.replace", side_effect=replace), \
                mock.patch("app.utils.upgrade_guard.write_state", side_effect=write), \
                self.assertRaises(KeyboardInterrupt):
            restore_backup(self.root, backup)

    def _half_restored(self) -> Path:
        backup = self._restoring()
        self._cut(backup, replaces=3)  # settings.json and targets.json are back, the database is not
        self.assertEqual(self._db_state()[1], SCHEMA_VERSION)
        self.assertEqual(json.loads(self.settings.read_text("utf-8"))["config_version"], CONFIG_VERSION - 1)
        return backup

    def test_config_edited_after_a_cut_restore_is_kept(self) -> None:
        self._half_restored()
        edited = {**json.loads(self.settings.read_text("utf-8")), "k": "edited after the cut"}
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        self._assert_refused("settings.json")

    def test_other_database_put_in_after_a_cut_restore_is_kept(self) -> None:
        for cut in ({"replaces": 1}, {"replaces": 3}, {"writes": 2}):
            with self.subTest(cut=cut):
                self._reset()
                backup = self._restoring()
                self._cut(backup, **cut)
                self._v4_db(rows=33)
                con = sqlite3.connect(self.db)
                con.execute("UPDATE check_history SET target_name = 'other'")
                con.commit()
                con.close()
                self.assertIn("另存", self._assert_refused("不是由那份数据升级而来"))
                self.assertEqual(self._restore(str(backup))[0], 0)  # named: the operator's decision

    def test_cut_restore_with_a_damaged_backup_shows_the_way_out(self) -> None:
        for damaged_live in (False, True):
            with self.subTest(damaged_live=damaged_live):
                self._reset()
                backup = self._half_restored()
                stored = backup / "monitor.db"
                stored.write_bytes(b"\0" * stored.stat().st_size)
                if damaged_live:
                    self.db.write_bytes(b"\0" * 8192)
                before = self._files()
                for named in (None, str(backup)):
                    code, text = self._restore(named)
                    self.assertEqual((code, self._files()), (3, before))
                    self.assertNotIn(f'--restore-pre-upgrade "{backup}"', text)
                    for needle in ("restore-in-progress.json", str(self.record), "另存一份"):
                        self.assertIn(needle, text)

    def test_the_same_directory_by_another_way_is_not_another_backup(self) -> None:
        backup = self._half_restored()
        link = self.root.with_name(self.root.name + "-link")
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("no right to create links")
        self.addCleanup(link.unlink)
        self.assertNotIn(backup.name, upgrade_guard._candidates_text(link, backup))
        self.assertIn(backup.name, upgrade_guard._candidates_text(link))

    def test_mistyped_directory_after_a_cut_restore_names_the_right_one(self) -> None:
        backup = self._half_restored()
        code, text = self._restore(str(backup) + "x")
        self.assertEqual(code, 3)
        self.assertIn(f'--restore-pre-upgrade "{backup}"', text)
        self.assertLess(text.index(f'--restore-pre-upgrade "{backup}"'), text.index("另存一份"))

    def test_way_out_works_in_one_step(self) -> None:
        self._v3_db()
        self._old_config("A")
        self._kill_at("db_swapped")
        backup = next((self.root / "data" / "backups").iterdir())
        self._cut(backup, replaces=3)
        stored = backup / "monitor.db"
        stored.write_bytes(b"\0" * stored.stat().st_size)
        text = self._restore()[1]
        files = [self.root / "data" / name for name in ("restore-in-progress.json", "upgrade-state.json")]
        for path in (*files, self.record):
            if path.exists():
                self.assertIn(str(path), text)
                path.unlink()
        ensure_upgrade_safe(self.root)

    def test_interrupted_upgrade_is_not_told_to_start_again(self) -> None:
        self._v3_db()
        self._old_config("A")
        self._kill_at("db_swapped")
        self._v4_db(rows=33)
        self.assertNotIn("重新启动当前版本再次升级", self._assert_refused("上次升级没有完成"))

    def _assert_blocked(self, backup: Path) -> None:
        before = self._files()
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertEqual(self._files(), before)
        text = f"{cm.exception.reason}\n{cm.exception.hint}"
        for needle in ("恢复没有完成", str(self.record), str(backup), "--restore-pre-upgrade", "请勿删除"):
            self.assertIn(needle, text)

    def _assert_recovers(self, backup: Path | None = None) -> None:
        self.assertEqual(self._restore(backup)[0], 0)
        self.assertEqual(self._db_state()[1:], (3, 20))
        self.assertEqual(json.loads(self.settings.read_text("utf-8"))["k"], "A")
        self.assertIn("无需再次恢复", self._restore()[1])
        ensure_upgrade_safe(self.root)
        self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION, 20))

    def test_cut_before_the_first_mark_changes_nothing(self) -> None:
        backup = self._restoring()
        before = (self._db_state(), self.settings.read_bytes())
        self._cut(backup, writes=1)
        self.assertIsNone(ensure_upgrade_safe(self.root))
        self.assertEqual((self._db_state(), self.settings.read_bytes()), before)

    def test_cut_anywhere_after_the_mark_blocks_until_restored(self) -> None:
        cuts = [{"replaces": n} for n in (1, 2, 3)] + [{"writes": n} for n in (2, 3)]
        for cut in cuts:
            with self.subTest(cut=cut):
                self._reset()
                backup = self._restoring()
                self._cut(backup, **cut)
                self._assert_blocked(backup)
                self._assert_recovers()

    def test_finished_restore_that_cannot_be_recorded_blocks(self) -> None:
        backup = self._restoring()
        real = upgrade_guard.write_state

        def full(path, data):
            if data.get("state") == "restored":
                raise OSError(28, "No space left")
            return real(path, data)

        with mock.patch("app.utils.upgrade_guard.write_state", side_effect=full):
            self.assertEqual(self._restore()[0], 3)
        self._assert_blocked(backup)
        self._assert_recovers()

    def _locked(self, times: float = float("inf")) -> mock._patch:
        """The record of the last upgrade is held open by another program for ``times`` reads."""
        real, left = Path.read_text, [times]

        def read(path: Path, *args, **kwargs):
            if path == self.record and left[0] > 0:
                left[0] -= 1
                raise PermissionError(13, "sharing violation")
            return real(path, *args, **kwargs)

        return mock.patch.object(Path, "read_text", read)

    def test_record_that_stays_locked_does_not_let_the_app_start(self) -> None:
        backup = self._half_restored()
        with self._locked(), mock.patch("app.utils.fs_retry.time.sleep"):
            self._assert_blocked(backup)
        self._assert_blocked(backup)
        self._assert_recovers()

    def test_record_that_is_locked_for_a_moment_is_read_again(self) -> None:
        backup = self._half_restored()
        with self._locked(times=2), mock.patch("app.utils.fs_retry.time.sleep") as sleep:
            self._assert_blocked(backup)
        self.assertGreaterEqual(sleep.call_count, 2)
        self._reset()
        self._upgrade()
        with self._locked(times=2), mock.patch("app.utils.fs_retry.time.sleep"):
            self.assertIsNone(ensure_upgrade_safe(self.root))
            self.assertTrue(self._health()["restorable"])

    def _damage(self) -> dict[str, Callable[[Path], object]]:
        return {
            "empty": lambda p: p.write_text("", encoding="utf-8"),
            "torn": lambda p: p.write_text('{"state": "resto', encoding="utf-8"),
            "no fields": lambda p: p.write_text('{"state": "restoring"}', encoding="utf-8"),
            "removed": lambda p: p.unlink(),
        }

    def test_damaged_record_does_not_let_the_app_start(self) -> None:
        for name, damage in self._damage().items():
            with self.subTest(damage=name):
                self._reset()
                backup = self._half_restored()
                damage(self.record)
                self._assert_blocked(backup)
                if name == "torn":
                    self._assert_recovers(backup)  # naming the backup always works
                else:
                    self._assert_recovers()

    def test_config_only_backup_cannot_end_an_untrusted_state(self) -> None:
        config_only = self.root / "elsewhere" / "pre-upgrade-config"
        for name, damage in self._damage().items():
            with self.subTest(damage=name):
                self._reset()
                self._half_restored()
                damage(self.record)
                (config_only / "config").mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.settings, config_only / "config" / "settings.json")
                (config_only / "manifest.json").write_text(json.dumps({
                    "components": ["config"], "config_version": CONFIG_VERSION - 1, "schema_version": SCHEMA_VERSION,
                    "files": {"config/settings.json": {
                        "bytes": self.settings.stat().st_size, "sha256": _sha256(self.settings)}},
                    "source": {}}), encoding="utf-8")
                before = self._files()
                self.assertEqual(self._restore(config_only)[0], 3)
                self.assertEqual(self._files(), before)

    def test_damaged_record_alone_does_not_keep_a_sound_install_from_starting(self) -> None:
        self._upgrade()
        self.record.write_text("{", encoding="utf-8")
        self.assertIsNone(ensure_upgrade_safe(self.root))

    def test_nothing_is_upgraded_while_the_record_cannot_be_read(self) -> None:
        self._upgrade()
        self._old_config("B")
        self.record.write_text("{", encoding="utf-8")
        before = self._files()
        with self.assertRaises(UpgradeBlocked) as cm:
            ensure_upgrade_safe(self.root)
        self.assertIn(str(self.record), f"{cm.exception.reason}{cm.exception.hint}")
        self.assertEqual(self._files(), before)

    def test_data_the_old_version_wrote_after_a_cut_restore_is_kept(self) -> None:
        self._restoring()
        self._cut(self._backups()[0], writes=3)  # everything is back, only not recorded
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM check_history WHERE id = 1")
        con.commit()
        con.close()
        self._assert_refused()

    def test_restored_files_are_verified_before_the_restore_counts_as_done(self) -> None:
        backup = self._restoring()
        real = os.replace

        def torn(src, dst):
            real(src, dst)
            if str(src).endswith("monitor.db.restoring"):
                Path(dst).write_bytes(b"\0" * 100)

        with mock.patch("app.utils.fs_retry.os.replace", side_effect=torn):
            self.assertEqual(self._restore()[0], 3)
        self._assert_blocked(backup)
        self._assert_recovers(backup)


class ReviewedGuardTests(_Guarded):
    def _undeletable_marker(self) -> mock._patch:
        real = Path.unlink

        def unlink(path: Path, *args, **kwargs):
            if path.name == "restore-in-progress.json":
                raise PermissionError(13, "sharing violation")
            return real(path, *args, **kwargs)

        return mock.patch.object(Path, "unlink", unlink)

    def test_finished_restore_is_never_forgotten_by_an_upgrade(self) -> None:
        self._upgrade()
        with self._undeletable_marker(), mock.patch("app.utils.fs_retry.time.sleep"):
            self.assertEqual(self._restore()[0], 0)
            before = self._files()
            with self.assertRaises(UpgradeBlocked) as cm:
                ensure_upgrade_safe(self.root)
            self.assertEqual(self._files(), before)
        self.assertIn("restore-in-progress.json", cm.exception.reason)
        self.assertNotIn("--restore-pre-upgrade", cm.exception.hint)
        ensure_upgrade_safe(self.root)  # the other program has let go
        self._write_row()
        ensure_upgrade_safe(self.root)
        self.assertEqual(self._db_state()[1:], (SCHEMA_VERSION, 21))

    def _zero(self, start: int, size: int) -> None:
        with self.db.open("r+b") as stream:
            stream.seek(start)
            stream.write(b"\0" * size)

    def _single_file(self) -> None:
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()

    def test_partly_damaged_database_can_be_restored(self) -> None:
        self._v3_db(rows=4000)
        self._old_config("A")
        ensure_upgrade_safe(self.root)
        self._single_file()
        whole = self.db.read_bytes()
        size = len(whole) // 20 // 4096 * 4096
        without_schema = 0
        for part in range(2, 20):
            with self.subTest(part=part):
                self.db.write_bytes(whole)
                self._zero(len(whole) * part // 20 // 4096 * 4096, size)
                choice = upgrade_guard.default_restore(self.root)
                if self._schema_is_readable():
                    self.assertIsNone(choice.blocked, choice.blocked)
                else:  # nothing in it can be read, its identity neither
                    without_schema += 1
                    self.assertIn("无法确认它的来源", str(choice.blocked))
        self.assertLessEqual(without_schema, 2)  # with schema v5 the list of tables lies in two places

    def _schema_is_readable(self) -> bool:
        """The list of tables does not fit into the first page; the rest of it is somewhere in the file."""
        con = sqlite3.connect(self.db)
        try:
            return bool(con.execute("SELECT name FROM sqlite_master").fetchall())
        except sqlite3.DatabaseError:
            return False
        finally:
            con.close()

    def _damage_an_index(self) -> None:
        self._single_file()
        con = sqlite3.connect(self.db)
        page = con.execute("SELECT rootpage FROM sqlite_master WHERE name = 'idx_history_time'").fetchone()[0]
        size = con.execute("PRAGMA page_size").fetchone()[0]
        con.close()
        self._zero((page - 1) * size, size)
        con = sqlite3.connect(self.db)
        with self.assertRaises(sqlite3.DatabaseError):
            if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError
        con.close()

    def test_damage_does_not_excuse_overwriting_other_data(self) -> None:
        def old() -> None:
            self._v3_db(rows=33)

        def other() -> None:
            self._v4_db(rows=33)
            con = sqlite3.connect(self.db)
            con.execute("UPDATE check_history SET target_name = 'other'")
            con.commit()
            con.close()

        for point, put_back in (("completed", old), ("completed", other), ("backed_up", old)):
            with self.subTest(point=point, data=put_back.__name__):
                self._reset()
                self._v3_db()
                self._old_config("A")
                if point == "completed":
                    ensure_upgrade_safe(self.root)
                else:
                    self._kill_at(point)
                put_back()
                self._damage_an_index()
                self._assert_refused()

    def test_config_that_cannot_be_read_is_not_taken_for_damaged(self) -> None:
        self._upgrade()
        self._old_config("B")
        before, real = self._files(), Path.open

        def denied(path: Path, mode: str = "r", *args, **kwargs):
            if path == self.settings and "r" in mode:
                raise PermissionError(13, "denied")
            return real(path, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", denied), mock.patch("app.utils.fs_retry.time.sleep"), \
                mock.patch.object(Path, "read_text", lambda path, **kw: denied(path, "r", **kw).read()), \
                mock.patch.object(Path, "read_bytes", lambda path: denied(path, "rb").read()):
            self.assertEqual(self._restore()[0], 3)
        self.assertEqual(self._files(), before)

    def test_result_from_a_clock_that_was_ahead_does_not_prevent_the_rollback(self) -> None:
        self._v3_db()
        self._old_config("A")
        con = sqlite3.connect(self.db)
        con.execute("UPDATE check_history SET check_time = '2099-01-01T00:00:00' WHERE id = 5")
        con.commit()
        con.close()
        ensure_upgrade_safe(self.root)
        self._write_row()
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM check_history WHERE id <= 20 AND id <> 5")
        con.commit()
        con.close()
        self.assertEqual(self._restore()[0], 0)

    def test_older_rows_of_another_database_are_compared(self) -> None:
        self._upgrade()
        self._write_row()
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM check_history WHERE id BETWEEN 10 AND 20")  # the newest is gone
        con.execute("UPDATE check_history SET target_name = 'other'")
        con.commit()
        con.close()
        self._assert_refused()

    def test_damaged_backup_is_not_blamed_on_the_live_database(self) -> None:
        backup = self._upgrade()
        size = (backup / "monitor.db").stat().st_size
        (backup / "monitor.db").write_bytes(b"\0" * size)
        text = self._assert_refused(str(backup))
        self.assertNotIn("不是由那份数据升级而来", text)

    def test_side_file_that_is_locked_for_a_moment_does_not_cut_the_restore(self) -> None:
        self._upgrade()
        wal, real, left = self.db.with_name("monitor.db-wal"), Path.unlink, [2]
        wal.touch()

        def unlink(path: Path, *args, **kwargs):
            if path == wal and left[0]:
                left[0] -= 1
                raise PermissionError(13, "sharing violation")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink), mock.patch("app.utils.fs_retry.time.sleep"):
            self.assertEqual(self._restore()[0], 0)
        self.assertEqual(left, [0])

    def test_damaged_config_does_not_prevent_undoing_an_interrupted_upgrade(self) -> None:
        self._v3_db()
        self._old_config("A")
        self._kill_at("db_swapped")
        self.settings.write_text("{", encoding="utf-8")
        self.assertEqual(self._restore()[0], 0)
        self.assertEqual(json.loads(self.settings.read_text("utf-8"))["k"], "A")

    def test_backup_that_changes_while_it_is_staged_replaces_nothing(self) -> None:
        backup = self._upgrade()
        real, before = upgrade_guard._copy_with_sha256, (self._db_state(), self.settings.read_bytes())

        def changed(source, target, **kwargs):
            size, sha = real(source, target, **kwargs)
            return size, "0" * 64 if Path(target).name == "monitor.db.restoring" else sha

        with mock.patch("app.utils.upgrade_guard._copy_with_sha256", changed), self.assertRaises(UpgradeBlocked):
            restore_backup(self.root, backup)
        self.assertEqual((self._db_state(), self.settings.read_bytes()), before)
        self.assertFalse((self.root / "data" / "restore-in-progress.json").exists())


class BoundBackupTests(_Guarded):
    """P2-01: the backup directory still holds what the recorded upgrade put there."""

    def _two_config_backups(self) -> tuple[Path, Path]:
        self._v4_db()
        self._old_config("A")
        a = ensure_upgrade_safe(self.root)
        self._old_config("B")
        b = ensure_upgrade_safe(self.root)
        assert a is not None and b is not None
        self.assertNotEqual(a, b)
        return a, b

    def _put(self, source: Path, target: Path, *names: str) -> None:
        for name in names:
            shutil.copyfile(source / name, target / name)

    def test_swapped_config_backup_is_refused(self) -> None:
        for names in (("manifest.json", "config/settings.json", "config/targets.json"),
                      ("manifest.json",), ("config/settings.json",)):
            with self.subTest(names=names):
                self._reset()
                a, b = self._two_config_backups()
                self._put(a, b, *names)
                self._assert_refused(str(b))
                self.assertEqual(self._restore(a)[0], 0)
                self.assertEqual(json.loads(self.settings.read_text("utf-8"))["k"], "A")

    def test_whole_directory_replaced_is_refused(self) -> None:
        a, b = self._two_config_backups()
        shutil.rmtree(b)
        shutil.copytree(a, b)
        self._assert_refused(str(b))

    def test_changed_manifest_is_refused(self) -> None:
        def scope(m: dict) -> None:
            m["components"] = ["config"]
            del m["files"]["monitor.db"]

        def missing(m: dict) -> None:
            del m["files"]["config/targets.json"]

        for change in (scope, missing):
            with self.subTest(change=change.__name__):
                self._reset()
                backup = self._upgrade()
                manifest = json.loads((backup / "manifest.json").read_text("utf-8"))
                change(manifest)
                (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                self._assert_refused(str(backup))

    def test_reformatted_manifest_is_the_same_manifest(self) -> None:
        backup = self._upgrade()
        manifest = json.loads((backup / "manifest.json").read_text("utf-8"))
        (backup / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=8), encoding="utf-8")
        self.assertEqual(self._restore()[0], 0)

    def test_interrupted_upgrade_does_not_resume_on_another_backup(self) -> None:
        self._v4_db()
        self._old_config("A")
        a = ensure_upgrade_safe(self.root)
        self._old_config("B")
        self._kill_at("db_swapped")
        b = next(p for p in self._backups() if p != a)
        shutil.rmtree(b)
        shutil.copytree(a, b)
        before = self._files()
        with self.assertRaises(UpgradeBlocked):
            ensure_upgrade_safe(self.root)
        self.assertEqual(self._files(), before)
        self._assert_refused(str(b))

    def _forget_digest(self, path: Path) -> None:
        """The record as the first development version wrote it."""
        state = json.loads(path.read_text("utf-8"))
        for key in ("manifest_sha256", "database_identity"):
            state.pop(key, None)
        path.write_text(json.dumps({**state, "format": 1}), encoding="utf-8")

    def test_records_from_before_the_digest(self) -> None:
        self._upgrade()
        self._forget_digest(self.record)
        self._assert_refused(str(self._backups()[0]))  # nothing proves where the live database comes from
        self.assertEqual(self._restore(self._backups()[0])[0], 0)
        self._reset()
        _, b = self._two_config_backups()
        self._forget_digest(self.record)
        self._assert_refused(str(b))  # nothing binds a config-only one: it has to be named
        self.assertEqual(self._restore(b)[0], 0)

    def test_health_page_does_not_read_the_database_backup(self) -> None:
        self._upgrade()
        read = []
        real = Path.open

        def spy(path: Path, *args, **kwargs):
            read.append(path.name)
            return real(path, *args, **kwargs)

        statements, connect = [], sqlite3.connect

        def traced(*args, **kwargs):
            con = connect(*args, **kwargs)
            con.set_trace_callback(statements.append)
            return con

        with mock.patch.object(Path, "open", spy), mock.patch("app.utils.upgrade_identity.sqlite3.connect", traced):
            self.assertTrue(self._health()["restorable"])
        self.assertNotIn("monitor.db", read)
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        history = [sql for sql in statements if "FROM check_history" in sql]
        self.assertTrue(history)
        for sql in history:
            plan = " ".join(row[3] for row in con.execute(f"EXPLAIN QUERY PLAN {sql}"))
            self.assertTrue("SEARCH" in plan or "LIMIT 1" in sql, f"{sql}: {plan}")


if __name__ == "__main__":
    unittest.main()
