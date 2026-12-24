"""What was recorded since the upgrade survives a rollback as CSV (V4.2 R4.3)."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import shutil
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from app.utils import rollback_export, upgrade_guard
from app.utils.database import MonitorDatabase
from app.utils.rollback_export import README, export_since
from app.utils.upgrade_guard import UpgradeBlocked, default_restore, ensure_upgrade_safe, restore_backup, run_restore_command
from tests import test_v42_upgrade_guard as guard

NEW = "2026-12-22T0{}:00:00"
TARGET = {"asset_id": "a2", "check_id": "c", "name": "=核心", "address": "10.0.0.1", "check_type": "ping", "snmp_community": "s3cret"}


class RollbackExportTests(unittest.TestCase):
    setUp = guard.RestoreBackupTests.setUp  # config, and a v3 database with 20 rows
    _dump = guard.RestoreBackupTests._dump

    def _upgraded(self) -> Path:
        backup = ensure_upgrade_safe(self.root)
        assert backup is not None
        MonitorDatabase(self.db)  # completes the schema
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.executemany("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time, check_id) VALUES (?,?,?,?,?,?)",
                            [("=核心", "10.0.0.1", "ping", "up", NEW.format(hour), "c") for hour in (1, 2, 3)])
            con.execute("INSERT INTO platform_events (rule_key, title, opened_at) VALUES ('r', '磁盘空间不足', ?)", (NEW.format(1),))
            con.execute("INSERT INTO notification_log (sent_at, kind, subject, channel, ok) VALUES (?, 'alert', '告警', '企业微信', 1)", (NEW.format(1),))
            con.execute("INSERT INTO incident_notes VALUES ('i', '换了光模块', ?)", (NEW.format(2),))
            con.execute("INSERT INTO assets VALUES ('a1', ?, ?, ?, 'a2')", (json.dumps({
                "name": "=核心", "address": "10.0.0.1", "asset_tag": "A-1", "location": "", "owner": "", "warranty_until": ""}), NEW.format(1), NEW.format(2)))
        (self.root / "config" / "targets.json").write_text(json.dumps([TARGET]), encoding="utf-8")
        return backup

    def _folders(self) -> list[Path]:
        return sorted((self.root / "data").glob("rollback-export-*"))

    def _restore(self) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run_restore_command(self.root, None)
        return code, out.getvalue()

    @staticmethod
    def _csv(folder: Path, name: str) -> list[dict[str, str]]:
        with (folder / f"{name}.csv").open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_everything_new_and_nothing_old(self) -> None:
        self._upgraded()
        code, text = self._restore()
        (folder,) = self._folders()
        self.assertEqual(code, 0)
        self.assertIn(str(folder), text)
        self.assertEqual({p.name for p in folder.iterdir()}, {
            "检测历史.csv", "平台事件.csv", "通知记录.csv", "故障复盘.csv", "设备台账.csv", README})
        history = self._csv(folder, "检测历史")
        self.assertEqual([(r["名称"], r["检测时间"], r["检查项标识"]) for r in history], [("'=核心", NEW.format(h), "c") for h in (1, 2, 3)])
        self.assertEqual(self._csv(folder, "故障复盘")[0]["结论"], "换了光模块")
        self.assertEqual([(r["资产编号"], r["当前状态"]) for r in self._csv(folder, "设备台账")], [("", "未知"), ("A-1", "已更换")])
        self.assertNotIn("s3cret", "".join(p.read_text("utf-8-sig") for p in folder.iterdir()))
        self.assertIn("2026-12-22 01:00:00 至 2026-12-22 03:00:00", (folder / README).read_text("utf-8-sig"))
        after = guard._tree_hashes(self.root)
        self.assertEqual({key: after[key] for key in self.before if key.startswith("config")},
                         {key: value for key, value in self.before.items() if key.startswith("config")})
        self.assertEqual(self._dump(), self.before_dump)

    def test_nothing_new(self) -> None:
        ensure_upgrade_safe(self.root)
        code, text = self._restore()
        self.assertEqual((code, self._folders()), (0, []))
        self.assertNotIn("已导出", text)

    def test_what_cannot_be_exported_is_kept(self) -> None:
        for error in (OSError(28, "No space left on device"), sqlite3.DatabaseError("malformed"), ValueError("?")):
            with self.subTest(error=error):
                self.setUp()
                self._upgraded()
                with mock.patch.object(rollback_export, "_write", side_effect=error), self.assertLogs(upgrade_guard._logger, "ERROR"):
                    code, text = self._restore()
                self.assertEqual((code, list((self.root / "data").glob("rollback-*"))), (0, []))
                (kept,) = (self.root / "data").glob("monitor.db.damaged-*")
                self.assertIn("未能导出", text)
                self.assertIn(str(kept), text)
                with contextlib.closing(sqlite3.connect(kept)) as con:
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM check_history").fetchone()[0], 23)
                self.assertEqual(self._dump(), self.before_dump)

    def test_restore_that_was_cut_exports_once(self) -> None:
        backup = self._upgraded()
        with mock.patch("app.utils.upgrade_guard.replace_with_retry", side_effect=OSError("cut")), self.assertRaises(UpgradeBlocked):
            restore_backup(self.root, backup)
        (first,) = self._folders()
        code, text = self._restore()
        self.assertEqual((code, self._folders()), (0, [first]))
        self.assertIn(str(first), text)

    def _write(self, count: int, name: str = "later") -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.executemany("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) VALUES (?, 'x', 'ping', 'up', ?)",
                            [(name, f"2026-12-23T10:00:{second:02d}") for second in range(count)])

    def test_written_after_a_restore_that_was_cut(self) -> None:
        backup = self._upgraded()
        real, calls = upgrade_guard.write_state, []

        def cut(path: Path, state: dict) -> None:
            calls.append(state["state"])
            if len(calls) == 3:  # the files are back, but that is not recorded
                raise OSError("cut")
            real(path, state)
        with mock.patch.object(upgrade_guard, "write_state", cut), self.assertRaises(UpgradeBlocked):
            restore_backup(self.root, backup)
        self._write(5)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run_restore_command(self.root, str(backup)), 0)
        folders = self._folders()
        self.assertEqual(sorted(len(self._csv(folder, "检测历史")) for folder in folders), [3, 5])
        for folder in folders:
            self.assertIn(str(folder), out.getvalue())

    def test_marker_that_cannot_be_written(self) -> None:
        backup = self._upgraded()
        for _ in range(2):
            with mock.patch.object(upgrade_guard, "write_state", side_effect=OSError(28, "No space left")), self.assertRaises(UpgradeBlocked):
                restore_backup(self.root, backup)
            self.assertEqual(self._folders(), [])

    def test_killed_while_exporting(self) -> None:
        part = self.root / "data" / "rollback-export-20261201-000000.part"
        part.mkdir()
        (part / "检测历史.csv").write_text("x", encoding="utf-8")
        backup = self._upgraded()
        self.assertFalse(part.exists())  # gone with the next start
        part.mkdir()
        restore_backup(self.root, backup)
        self.assertFalse(part.exists())

    def test_histories_that_went_apart(self) -> None:
        backup = self._upgraded() / "monitor.db"
        other = self.root / "other.db"
        shutil.copy(backup, other)
        with contextlib.closing(sqlite3.connect(other)) as con, con:
            con.executemany("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) VALUES ('o', 'x', 'ping', 'up', '2026-12-23')", [()] * 50)
        self.assertEqual([r["名称"] for r in self._csv(export_since(self.root, other), "检测历史")], ["'=核心"] * 3)
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:  # the retention time is over
            con.execute("DELETE FROM check_history WHERE id <= 20")
        self.assertEqual(len(self._csv(export_since(self.root, backup), "检测历史")), 3)

    def test_equal_rows_and_passwords_in_addresses(self) -> None:
        self._upgraded()
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM notification_log")
            old = self.root / "old.db"
            con.commit()
            con.execute("VACUUM INTO ?", (str(old),))
            for _ in range(2):
                con.execute("INSERT INTO notification_log (sent_at, kind, subject, channel, ok) VALUES ('t', 'alert', 's', 'c', 1)")
            con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time, error_msg) VALUES "
                        "('w', 'http://admin:pw123@10.0.0.9/a@b', 'http', 'down', '2026-12-23', 'GET http://admin:pw123@10.0.0.9/ failed')")
        (self.root / "config" / "targets.json").write_text(json.dumps([{**TARGET, "name": "w (admin:pw123@10.0.0.9)", "address": "http://admin:pw123@10.0.0.9/", "group": "http://a:pw123@h"}]), encoding="utf-8")
        folder = export_since(self.root, old)
        self.assertEqual(len(self._csv(folder, "通知记录")), 2)
        self.assertEqual(self._csv(folder, "检测历史")[-1]["地址"], "http://***@10.0.0.9/a@b")
        self.assertNotIn("pw123", "".join(p.read_text("utf-8-sig") for p in folder.iterdir()))

    def test_every_form_of_an_address_with_a_password(self) -> None:
        for given, shown in (
            ("http://admin:p@ss@h/x@y", "http://***@h/x@y"), ("http://admin:pw@h?q=a@b", "http://***@h?q=a@b"),
            ("GET http://a:b@h/ failed, tell x@y", "GET http://***@h/ failed, tell x@y"),
            ("admin:p@ss@h:80/x", "***@h:80/x"), ("web|admin:p@ss@h/|http", "web|***@h/|http"),
            ("web|http://admin:p@ss@h/|http|2026-12-23T10:00:00", "web|http://***@h/|http|2026-12-23T10:00:00"),
            ("web (admin:p@ss@h)", "web (***@h)"), ('{"keys": {"web|a:p@w@h|http": 1}, "left": ["http://a:p@h/", "x@y"]}',
                                                    '{"keys": {"web|***@h|http": 1}, "left": ["http://***@h/", "x@y"]}'),
            ("10.0.0.1:80", "10.0.0.1:80"), ("SW1|10.0.0.1:80|tcp", "SW1|10.0.0.1:80|tcp"),
        ):
            self.assertEqual(rollback_export.without_login(given), shown)
        self.assertEqual(rollback_export.without_login("[" * 100_000 + " http://a:p@h/"), "[" * 100_000 + " http://***@h/")
        self.assertEqual(rollback_export.without_login("联系:a@b.com", written=True), "联系:a@b.com")

    def test_restoring_twice(self) -> None:
        backup = self._upgraded()
        self._restore()
        first = self._folders()
        self.assertTrue(default_restore(self.root).done)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run_restore_command(self.root, str(backup)), 0)
        self.assertEqual(self._folders(), first)
        self.assertNotIn("已导出", out.getvalue())

    def test_two_in_one_second_and_an_unrelated_backup(self) -> None:
        backup = self._upgraded() / "monitor.db"
        now = datetime(2026, 12, 23, 1, 2, 3)
        one, two = (export_since(self.root, backup, now=now) for _ in range(2))
        self.assertEqual((one.name, two.name), ("rollback-export-20261223-010203", "rollback-export-20261223-010203-2"))
        other = self.root / "other.db"
        shutil.copy(backup, other)
        with contextlib.closing(sqlite3.connect(other)) as con, con:
            con.execute("UPDATE check_history SET target_name = 'andere'")
        self.assertEqual(len(self._csv(export_since(self.root, other), "检测历史")), 23)

    def test_only_the_changed_notes(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.executemany("INSERT INTO incident_notes VALUES (?, 'alt', '2026-01-01')", [("x",), ("y",)])
        backup = ensure_upgrade_safe(self.root) / "monitor.db"
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE incident_notes SET resolution = 'neu' WHERE incident_id = 'y'")
        self.assertEqual([r["故障"] for r in self._csv(export_since(self.root, backup), "故障复盘")], ["y"])


if __name__ == "__main__":
    unittest.main()
