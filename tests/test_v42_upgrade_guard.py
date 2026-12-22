from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from app.utils.fatal_notice import show_fatal_notice
import json
import os
import sqlite3

from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION
from app.utils.upgrade_guard import (
    UpgradeBlocked,
    create_verified_backup,
    ensure_upgrade_safe,
    inspect_upgrade,
    list_verified_backups,
    restore_backup,
)
from tests._v3_database import create_v3_database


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
        with self.assertRaises(UpgradeBlocked):  # unreadable, not silently "old" (test_v42_config_version)
            inspect_upgrade(self.root)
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


class VerifiedBackupTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "data").mkdir()
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1}), encoding="utf-8")
        (self.root / "config" / "targets.json").write_text("[]", encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"

    def _db(self, version, wal=False):
        con = sqlite3.connect(self.db)
        if wal:
            con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE check_history (id INTEGER PRIMARY KEY, blob TEXT)")
        con.execute("INSERT INTO check_history (blob) VALUES ('row1')")
        con.execute(f"PRAGMA user_version = {int(version)}")
        con.commit()
        return con

    def _backups(self):
        return list((self.root / "data" / "backups").glob("pre-upgrade-*")) \
            if (self.root / "data" / "backups").exists() else []

    def test_backup_is_verified_and_manifested(self):
        self._db(SCHEMA_VERSION - 1).close()
        d = create_verified_backup(self.root, inspect_upgrade(self.root), app_version="4.2.0-dev")
        self.assertTrue(d.name.startswith("pre-upgrade-4.2.0-dev-"))
        m = json.loads((d / "manifest.json").read_text("utf-8"))
        self.assertEqual(m["schema_version"], SCHEMA_VERSION - 1)
        self.assertEqual(m["config_version"], CONFIG_VERSION - 1)
        self.assertEqual(m["app_version"], "4.2.0-dev")
        self.assertEqual(m["previous_app_version"], "4.1.1")
        self.assertIn("monitor.db", m["files"])
        self.assertIn("config/settings.json", m["files"])
        self.assertEqual(len(m["files"]["monitor.db"]["sha256"]), 64)
        con = sqlite3.connect(d / "monitor.db")
        try:
            self.assertEqual(con.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION - 1)
        finally:
            con.close()
        self.assertEqual([p.name for p in d.parent.glob("*.partial")], [])

    def test_backup_captures_wal_content_and_previous_version(self):
        con = self._db(SCHEMA_VERSION - 1, wal=True)
        con.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        con.execute("INSERT INTO app_state VALUES ('last_app_version', '4.0.9', 'x')")
        con.commit()
        try:
            self.assertTrue((self.root / "data" / "monitor.db-wal").exists())
            d = create_verified_backup(self.root, inspect_upgrade(self.root), app_version="4.2.0-dev")
        finally:
            con.close()
        self.assertEqual(json.loads((d / "manifest.json").read_text("utf-8"))["previous_app_version"], "4.0.9")
        bak = sqlite3.connect(d / "monitor.db")
        try:
            self.assertEqual(bak.execute("SELECT blob FROM check_history").fetchone()[0], "row1")
        finally:
            bak.close()

    def test_backup_failure_leaves_no_partial_directory(self):
        self._db(SCHEMA_VERSION - 1).close()
        plan = inspect_upgrade(self.root)
        with mock.patch("app.utils.upgrade_guard._copy_with_sha256", side_effect=OSError("disk full")):
            with self.assertRaises(UpgradeBlocked) as cm:
                create_verified_backup(self.root, plan, app_version="4.2.0-dev")
        self.assertTrue(cm.exception.reason.startswith("升级前备份失败"))
        self.assertEqual(list((self.root / "data" / "backups").glob("pre-upgrade-*")), [])

    def test_backup_copy_that_reads_back_differently_fails(self):
        self._db(SCHEMA_VERSION - 1).close()
        plan = inspect_upgrade(self.root)
        real = __import__("app.utils.upgrade_guard", fromlist=["_sha256"])._sha256

        def flaky(path):
            return "0" * 64 if path.name == "monitor.db" and path.parent.name.endswith(".partial") else real(path)

        with mock.patch("app.utils.upgrade_guard._sha256", side_effect=flaky):
            with self.assertRaises(UpgradeBlocked) as cm:
                create_verified_backup(self.root, plan, app_version="4.2.0-dev")
        self.assertIn("sha256 与原库不一致", cm.exception.reason)
        self.assertEqual(self._backups(), [])

    def test_json_copy_failure_leaves_no_partial_directory(self):
        self._db(SCHEMA_VERSION - 1).close()
        plan = inspect_upgrade(self.root)
        with mock.patch("app.utils.upgrade_guard.shutil.copy2", side_effect=OSError("disk full")):
            with self.assertRaises(UpgradeBlocked) as cm:
                create_verified_backup(self.root, plan, app_version="4.2.0-dev")
        self.assertTrue(cm.exception.reason.startswith("升级前备份失败"))
        self.assertEqual(self._backups(), [])

    def test_corrupt_json_fails_verification(self):
        self._db(SCHEMA_VERSION - 1).close()
        (self.root / "config" / "targets.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(UpgradeBlocked) as cm:
            create_verified_backup(self.root, inspect_upgrade(self.root), app_version="4.2.0-dev")
        self.assertTrue(cm.exception.reason.startswith("升级前备份失败"))
        self.assertEqual(self._backups(), [])

    def test_ensure_upgrade_safe_is_noop_on_current_data(self):
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION}), encoding="utf-8")
        self._db(SCHEMA_VERSION).close()
        self.assertIsNone(ensure_upgrade_safe(self.root))
        self.assertEqual(self._backups(), [])

    def test_ensure_upgrade_safe_backs_up_old_data(self):
        create_v3_database(self.db, history_rows=1)
        d = ensure_upgrade_safe(self.root)
        self.assertIsNotNone(d)
        self.assertTrue((d / "manifest.json").is_file())

    def test_list_verified_backups_skips_partial_and_bad_manifest(self):
        create_v3_database(self.db, history_rows=1)
        d = ensure_upgrade_safe(self.root)
        backups = self.root / "data" / "backups"
        (backups / "pre-upgrade-x-1.partial").mkdir()
        (backups / "pre-upgrade-bad-1").mkdir()
        (backups / "pre-upgrade-bad-1" / "manifest.json").write_text("{", encoding="utf-8")
        items = list_verified_backups(self.root)
        self.assertEqual([i["path"] for i in items], [d])
        self.assertIn("files", items[0])

    def test_create_backup_sweeps_stale_partial_directories(self):
        create_v3_database(self.db, history_rows=1)
        backups = self.root / "data" / "backups"
        stale = backups / "pre-upgrade-4.2.0-20200101-000000.partial"
        stale.mkdir(parents=True)
        (stale / "monitor.db").write_bytes(b"half written")
        other = backups / "keep-me"
        other.mkdir()
        d = ensure_upgrade_safe(self.root)
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())
        self.assertTrue((d / "manifest.json").is_file())

    def test_list_verified_backups_unreadable_directory_is_empty_and_logged(self):
        (self.root / "data" / "backups").mkdir(parents=True)
        with mock.patch("pathlib.Path.iterdir", side_effect=PermissionError("denied")), \
                self.assertLogs("network_monitor.upgrade", "WARNING") as logs:
            self.assertEqual(list_verified_backups(self.root), [])
        self.assertIn("denied", logs.output[0])

    def test_list_verified_backups_orders_same_second_by_name(self):
        backups = self.root / "data" / "backups"
        for name in ("pre-upgrade-4.2.0-a", "pre-upgrade-4.2.0-c", "pre-upgrade-4.2.0-b"):
            (backups / name).mkdir(parents=True)
            (backups / name / "manifest.json").write_text(
                json.dumps({"created_at": "2026-12-21T10:00:00", "files": {}}), encoding="utf-8")
        names = [i["path"].name for i in list_verified_backups(self.root)]
        self.assertEqual(names, ["pre-upgrade-4.2.0-c", "pre-upgrade-4.2.0-b", "pre-upgrade-4.2.0-a"])


def _tree_hashes(root: Path) -> dict[str, str]:
    import hashlib
    out = {}
    for sub in ("config", "data"):
        for f in sorted((root / sub).glob("*")):
            if f.is_file():
                out[f"{sub}/{f.name}"] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


class RestoreBackupTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1, "k": "旧"}), encoding="utf-8")
        (self.root / "config" / "targets.json").write_text("[]", encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db, history_rows=20)
        # a live-style WAL db is checkpointed on close; hash the files as v4.1.1 left them
        self.before = _tree_hashes(self.root)
        self.before_dump = self._dump()

    def _dump(self) -> tuple[int, list[str]]:
        con = sqlite3.connect(self.db)
        try:
            return int(con.execute("PRAGMA user_version").fetchone()[0]), list(con.iterdump())
        finally:
            con.close()

    def _upgrade_and_write_new_data(self) -> Path:
        backup = ensure_upgrade_safe(self.root)
        (self.root / "config" / "settings.json").write_text('{"config_version": 99}', encoding="utf-8")
        (self.root / "config" / "user_extra.json").write_text("{}", encoding="utf-8")
        con = sqlite3.connect(self.db)
        try:
            con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                        "VALUES ('new', 'x', 'ping', 'up', '2026-12-22T00:00:00')")
            con.commit()
        finally:
            con.close()
        return backup

    def test_upgrade_then_restore_is_byte_identical(self):
        backup = self._upgrade_and_write_new_data()
        data = self.root / "data"
        (data / "monitor.db-wal").write_bytes(b"stale wal")
        (data / "monitor.db-shm").write_bytes(b"stale shm")
        restore_backup(self.root, backup)
        after = _tree_hashes(self.root)
        for key, digest in self.before.items():
            if key != "data/monitor.db":  # the SQLite backup API rewrites pages: compare content instead
                self.assertEqual(after[key], digest, key)
        manifest = json.loads((backup / "manifest.json").read_text("utf-8"))
        self.assertEqual(after["data/monitor.db"], manifest["files"]["monitor.db"]["sha256"])
        self.assertEqual(self._dump(), self.before_dump)
        self.assertEqual(sorted(p.name for p in data.glob("monitor.db*")), ["monitor.db"])
        self.assertTrue((self.root / "config" / "user_extra.json").exists())  # not in the backup: left alone
        self.assertTrue(backup.is_dir())

    def test_restored_database_is_byte_identical_to_the_pre_upgrade_file(self):
        backup = self._upgrade_and_write_new_data()
        restore_backup(self.root, backup)
        self.assertEqual(_tree_hashes(self.root)["data/monitor.db"], self.before["data/monitor.db"])

    def test_restore_rejects_tampered_backup(self):
        backup = self._upgrade_and_write_new_data()
        settings = backup / "config" / "settings.json"
        raw = bytearray(settings.read_bytes())
        raw[-3] ^= 0x01
        settings.write_bytes(bytes(raw))
        current = _tree_hashes(self.root)
        with self.assertRaises(UpgradeBlocked) as cm:
            restore_backup(self.root, backup)
        self.assertIn("备份校验失败", cm.exception.reason)
        self.assertEqual(_tree_hashes(self.root), current)

    def test_restore_rejects_empty_manifest(self):
        d = self.root / "data" / "backups" / "pre-upgrade-empty-files"
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps({"files": {}}), encoding="utf-8")
        current = _tree_hashes(self.root)
        with self.assertRaises(UpgradeBlocked) as cm:
            restore_backup(self.root, d)
        self.assertTrue(cm.exception.reason.startswith("备份校验失败"))
        self.assertEqual(_tree_hashes(self.root), current)

    def test_restore_rejects_manifest_without_database_when_live_db_exists(self):
        d = self.root / "data" / "backups" / "pre-upgrade-no-db"
        (d / "config").mkdir(parents=True)
        import hashlib
        body = b"{}"
        (d / "config" / "targets.json").write_bytes(body)
        manifest = {"files": {"config/targets.json": {"bytes": 2, "sha256": hashlib.sha256(body).hexdigest()}}}
        (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        current = _tree_hashes(self.root)
        with self.assertRaises(UpgradeBlocked) as cm:
            restore_backup(self.root, d)
        self.assertTrue(cm.exception.reason.startswith("备份校验失败"))
        self.assertEqual(_tree_hashes(self.root), current)

    def test_replace_failure_hint_says_rerun(self):
        backup = self._upgrade_and_write_new_data()
        with mock.patch("app.utils.upgrade_guard.os.replace", side_effect=OSError("denied")):
            with self.assertRaises(UpgradeBlocked) as cm:
                restore_backup(self.root, backup)
        self.assertIn("部分文件可能已恢复，请直接重新执行恢复命令。", cm.exception.hint)

    def test_restore_rejects_missing_manifest(self):
        empty = self.root / "data" / "backups" / "pre-upgrade-empty"
        empty.mkdir(parents=True)
        with self.assertRaises(UpgradeBlocked) as cm:
            restore_backup(self.root, empty)
        self.assertTrue(cm.exception.reason.startswith("备份校验失败"))


class RestoreCliTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1}), encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db, history_rows=5)
        patcher = mock.patch("app.utils.config.application_root", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, argv, acquired=True):
        from app import main
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("app.main.SingleInstanceGuard") as guard_cls, \
                mock.patch("app.main._run_web_desktop") as web, \
                redirect_stdout(out), redirect_stderr(err):
            guard = guard_cls.return_value
            guard.acquire.return_value = acquired
            code = main.run(argv)
        web.assert_not_called()
        return code, out.getvalue(), err.getvalue(), guard

    def test_restore_refuses_while_instance_running(self):
        code, _, err, guard = self._run(["--restore-pre-upgrade"], acquired=False)
        self.assertEqual(code, 1)
        self.assertIn("请先退出网哨", err)
        guard.release.assert_not_called()

    def test_success_text_exact_and_read_from_manifest(self):
        backup = ensure_upgrade_safe(self.root)
        mpath = backup / "manifest.json"
        manifest = json.loads(mpath.read_text("utf-8"))
        manifest["previous_app_version"] = "4.0.9"
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
        code, out, _, _ = self._run(["--restore-pre-upgrade"])
        self.assertEqual(code, 0)
        self.assertEqual(out, f"已恢复到升级前的数据（{backup}）。\n"
                              "请安装 v4.0.9 后再启动；若直接启动当前版本，会重新执行升级。\n")

    def test_windowed_build_shows_dialog_instead_of_console(self):
        ensure_upgrade_safe(self.root)
        with mock.patch("app.utils.fatal_notice.show_message") as dialog, \
                mock.patch("app.utils.upgrade_guard.sys.stdout", None), \
                mock.patch("app.utils.upgrade_guard.sys.stderr", None):
            from app.utils.upgrade_guard import run_restore_command
            code = run_restore_command(self.root, None)
        self.assertEqual(code, 0)
        title, text = dialog.call_args.args
        self.assertEqual(title, "网哨数据恢复")
        self.assertIn("已恢复到升级前的数据", text)
        self.assertIn("请安装 v4.1.1", text)
        self.assertFalse(dialog.call_args.kwargs["error"])

    def test_windowed_build_error_dialog(self):
        with mock.patch("app.utils.fatal_notice.show_message") as dialog, \
                mock.patch("app.utils.upgrade_guard.sys.stdout", None):
            from app.utils.upgrade_guard import run_restore_command
            self.assertEqual(run_restore_command(self.root, None), 1)
        self.assertTrue(dialog.call_args.kwargs["error"])
        self.assertIn("未找到升级前备份", dialog.call_args.args[1])

    def test_dialog_not_shown_when_console_exists(self):
        ensure_upgrade_safe(self.root)
        with mock.patch("app.utils.fatal_notice.show_message") as dialog:
            code, _, _, _ = self._run(["--restore-pre-upgrade"])
        self.assertEqual(code, 0)
        dialog.assert_not_called()

    def test_show_message_picks_info_or_error_flags(self):
        from app.utils.fatal_notice import show_message
        with mock.patch("app.utils.fatal_notice.sys.platform", "linux"), \
                mock.patch("app.utils.fatal_notice.shutil.which", side_effect=lambda n: "/z" if n == "zenity" else None), \
                mock.patch("app.utils.fatal_notice.subprocess.run") as run:
            show_message("t", "m", error=False)
            show_message("t", "m", error=True)
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["--info", "--error"])
        with mock.patch("app.utils.fatal_notice.sys.platform", "linux"), \
                mock.patch("app.utils.fatal_notice.shutil.which", return_value="/x"), \
                mock.patch("app.utils.fatal_notice.subprocess.run", side_effect=OSError("boom")):
            show_message("t", "m", error=True)

    def test_restore_cli_reports_next_step(self):
        backup = ensure_upgrade_safe(self.root)
        code, out, _, guard = self._run(["--restore-pre-upgrade"])
        self.assertEqual(code, 0)
        self.assertIn("已恢复到升级前的数据", out)
        self.assertIn(str(backup), out)
        self.assertIn("请安装 v4.1.1", out)
        guard.release.assert_called_once()

    def test_restore_cli_without_backups_returns_1(self):
        code, _, err, guard = self._run(["--restore-pre-upgrade"])
        self.assertEqual(code, 1)
        self.assertIn(f"未找到升级前备份（{self.root}/data/backups）。", err)
        guard.release.assert_called_once()

    def test_default_prefers_true_pre_upgrade_backup_over_newer_v4_backup(self):
        old = ensure_upgrade_safe(self.root)
        # a crash after the DB swap leaves a newer backup that already holds the v4 database
        newer = self.root / "data" / "backups" / "pre-upgrade-4.2.0-29991231-235959"
        newer.mkdir()
        manifest = {"app_version": "4.2.0", "previous_app_version": "4.2.0", "created_at": "2999-12-31T23:59:59",
                    "config_version": CONFIG_VERSION, "schema_version": SCHEMA_VERSION, "files": {}}
        (newer / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        code, out, _, _ = self._run(["--restore-pre-upgrade"])
        self.assertEqual(code, 0)
        self.assertIn(str(old), out)

    def test_explicit_relative_directory(self):
        backup = ensure_upgrade_safe(self.root)
        cwd = os.getcwd()
        os.chdir(backup.parent)
        try:
            code, out, _, _ = self._run(["--restore-pre-upgrade", backup.name])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0)
        self.assertIn("已恢复到升级前的数据", out)

    def test_bad_explicit_directory_returns_3(self):
        code, _, err, guard = self._run(["--restore-pre-upgrade", str(self.root / "nope")])
        self.assertEqual(code, 3)
        self.assertIn("备份校验失败", err)
        guard.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
