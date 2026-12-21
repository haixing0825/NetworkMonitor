from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from app.utils.fatal_notice import show_fatal_notice
import json
import os
import sqlite3

from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION
from app.utils.upgrade_guard import UpgradeBlocked, inspect_upgrade


class FatalNoticeTests(unittest.TestCase):
    def test_upgrade_blocked_carries_reason_and_hint(self):
        e = UpgradeBlocked("r", "h")
        self.assertEqual((e.reason, e.hint, str(e)), ("r", "h", "r"))

    def test_fatal_notice_writes_log_and_stderr(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d) / "logs"
            err = io.StringIO()
            with mock.patch("app.utils.fatal_notice.sys.platform", "linux"), \
                    mock.patch("app.utils.fatal_notice.shutil.which", return_value=None), redirect_stderr(err):
                show_fatal_notice("网哨无法启动", "原因\n\n建议", log_dir=tmp)
            self.assertIn("原因", (tmp / "startup-error.txt").read_text(encoding="utf-8"))
            self.assertIn("原因", err.getvalue())

    def test_fatal_notice_uses_zenity_when_available(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("app.utils.fatal_notice.sys.platform", "linux"), \
                    mock.patch("app.utils.fatal_notice.shutil.which", side_effect=lambda n: "/usr/bin/zenity" if n == "zenity" else None), \
                    mock.patch("app.utils.fatal_notice.subprocess.run") as run, redirect_stderr(io.StringIO()):
                show_fatal_notice("网哨无法启动", "原因\n\n建议", log_dir=Path(d))
            args = run.call_args.args[0]
            self.assertEqual(args[:5], ["zenity", "--error", "--title", "网哨无法启动", "--text"])

    def test_fatal_notice_never_raises(self):
        with mock.patch("app.utils.fatal_notice.sys.platform", "linux"), \
                mock.patch("app.utils.fatal_notice.shutil.which", return_value="/x"), \
                mock.patch("app.utils.fatal_notice.subprocess.run", side_effect=OSError("boom")), redirect_stderr(io.StringIO()):
            show_fatal_notice("t", "m", log_dir=Path("/proc/nonexistent/x"))
            show_fatal_notice("t", "m", log_dir=None)

    def test_run_web_desktop_returns_3_on_upgrade_blocked(self):
        from app import desktop_app
        with mock.patch.object(desktop_app, "build_monitor_core", side_effect=UpgradeBlocked("r", "h")), \
                mock.patch.object(desktop_app, "show_fatal_notice") as notice:
            code = desktop_app.run_web_desktop({}, runtime_dir=Path("."))
        self.assertEqual(code, 3)
        self.assertEqual(notice.call_args.args[:2], ("网哨无法启动", "r\n\nh"))


class InspectUpgradeTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "data").mkdir()

    def _config(self, version):
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": version}), encoding="utf-8")

    def _db(self, version, pad=0):
        con = sqlite3.connect(self.root / "data" / "monitor.db")
        try:
            con.execute("CREATE TABLE check_history (id INTEGER PRIMARY KEY, blob TEXT)")
            if pad:
                con.execute("INSERT INTO check_history (blob) VALUES (?)", ("x" * pad,))
            con.execute(f"PRAGMA user_version = {int(version)}")
            con.commit()
        finally:
            con.close()

    def test_fresh_install_needs_nothing(self):
        p = inspect_upgrade(self.root)
        self.assertIsNone(p.config_from)
        self.assertIsNone(p.db_from)
        self.assertFalse(p.needs_upgrade)

    def test_older_data_needs_upgrade(self):
        self._config(CONFIG_VERSION - 1)
        self._db(SCHEMA_VERSION - 1)
        p = inspect_upgrade(self.root)
        self.assertTrue(p.needs_upgrade)
        self.assertEqual(p.config_from, CONFIG_VERSION - 1)
        self.assertEqual(p.db_from, SCHEMA_VERSION - 1)

    def test_current_data_needs_nothing(self):
        self._config(CONFIG_VERSION)
        self._db(SCHEMA_VERSION)
        self.assertFalse(inspect_upgrade(self.root).needs_upgrade)

    def test_database_without_tables_is_none(self):
        sqlite3.connect(self.root / "data" / "monitor.db").close()
        self.assertIsNone(inspect_upgrade(self.root).db_from)

    def test_newer_database_blocks(self):
        self._db(99)
        with self.assertRaises(UpgradeBlocked) as cm:
            inspect_upgrade(self.root)
        self.assertIn("数据来自更新版本的网哨", cm.exception.reason)

    def test_newer_config_blocks(self):
        self._config(99)
        with self.assertRaises(UpgradeBlocked) as cm:
            inspect_upgrade(self.root)
        self.assertIn("数据来自更新版本的网哨", cm.exception.reason)
        self.assertIn("配置 v99 / 数据库 无", cm.exception.reason)

    def test_corrupt_database_blocks_with_notice(self):
        (self.root / "data" / "monitor.db").write_bytes(b"not sqlite " * 100)
        with self.assertRaises(UpgradeBlocked) as cm:
            inspect_upgrade(self.root)
        self.assertTrue(cm.exception.reason.startswith("无法读取数据库"))

    def test_corrupt_or_odd_settings_do_not_crash(self):
        path = self.root / "config" / "settings.json"
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(inspect_upgrade(self.root).config_from)
        path.write_text(json.dumps({"config_version": "abc"}), encoding="utf-8")
        self.assertEqual(inspect_upgrade(self.root).config_from, 1)
        path.write_text(json.dumps({}), encoding="utf-8")
        self.assertEqual(inspect_upgrade(self.root).config_from, 1)

    def test_insufficient_space_blocks(self):
        self._config(CONFIG_VERSION - 1)
        self._db(SCHEMA_VERSION - 1, pad=10_000)
        usage = mock.Mock(free=1000)
        with mock.patch("app.utils.upgrade_guard.shutil.disk_usage", return_value=usage):
            with self.assertRaises(UpgradeBlocked) as cm:
                inspect_upgrade(self.root)
        self.assertIn("磁盘空间不足", cm.exception.reason)
        self.assertIn("MB", cm.exception.reason)

    def test_space_not_checked_when_no_upgrade_needed(self):
        self._config(CONFIG_VERSION)
        self._db(SCHEMA_VERSION)
        usage = mock.Mock(free=1000)
        with mock.patch("app.utils.upgrade_guard.shutil.disk_usage", return_value=usage):
            self.assertFalse(inspect_upgrade(self.root).needs_upgrade)

    def test_unwritable_data_dir_blocks(self):
        self._config(CONFIG_VERSION - 1)
        self._db(SCHEMA_VERSION - 1)
        data_dir = str(self.root / "data")
        real = tempfile.TemporaryFile

        def fake(*args, **kwargs):
            if str(kwargs.get("dir")) == data_dir:
                raise PermissionError("denied")
            return real(*args, **kwargs)

        with mock.patch("app.utils.upgrade_guard.tempfile.TemporaryFile", side_effect=fake):
            with self.assertRaises(UpgradeBlocked) as cm:
                inspect_upgrade(self.root)
        self.assertIn("目录不可写", cm.exception.reason)

    def _snap_names(self):
        out = {}
        for f in sorted((self.root / "data").rglob("*")):
            st = os.stat(f)
            out[f.name] = (st.st_mtime_ns, st.st_size)
        return out

    def test_wal_mode_db_closed_creates_no_side_files(self):
        self._config(CONFIG_VERSION - 1)
        con = sqlite3.connect(self.root / "data" / "monitor.db")
        try:
            con.execute("PRAGMA journal_mode=wal")
            con.execute("CREATE TABLE check_history (id INTEGER PRIMARY KEY)")
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
            con.commit()
        finally:
            con.close()
        before = self._snap_names()
        p = inspect_upgrade(self.root)
        self.assertEqual(p.db_from, SCHEMA_VERSION - 1)
        self.assertEqual(before, self._snap_names())

    def test_live_wal_db_read_correctly_without_new_files(self):
        self._config(CONFIG_VERSION - 1)
        con = sqlite3.connect(self.root / "data" / "monitor.db")
        try:
            con.execute("PRAGMA journal_mode=wal")
            con.execute("CREATE TABLE check_history (id INTEGER PRIMARY KEY)")
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
            con.commit()
            names = {f.name for f in (self.root / "data").iterdir()}
            self.assertIn("monitor.db-wal", names)
            p = inspect_upgrade(self.root)
            self.assertEqual(p.db_from, SCHEMA_VERSION - 1)
            self.assertEqual(names, {f.name for f in (self.root / "data").iterdir()})
        finally:
            con.close()

    def test_inspect_does_not_modify_files(self):
        self._config(CONFIG_VERSION - 1)
        self._db(SCHEMA_VERSION - 1, pad=5000)

        def snap():
            out = {}
            for sub in ("config", "data"):
                for f in sorted((self.root / sub).rglob("*")):
                    st = os.stat(f)
                    out[str(f)] = (st.st_mtime_ns, st.st_size)
            return out

        before = snap()
        inspect_upgrade(self.root)
        self.assertEqual(before, snap())


if __name__ == "__main__":
    unittest.main()
