"""I1: a long upgrade is visible (log, notice, marker) and a second launch is told to wait."""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from app.utils import db_migration, fatal_notice
from app.utils.config import CONFIG_VERSION
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe
from tests._v3_database import create_v3_database

NOTICE_TEXT = "正在升级数据，可能需要数分钟，请勿关闭程序。"


def _linux(display: bool = True, tools: tuple[str, ...] = ("zenity",)):
    env = {"DISPLAY": ":0"} if display else {}
    return (
        mock.patch("app.utils.fatal_notice.sys.platform", "linux"),
        mock.patch.dict(os.environ, env, clear=False),
        mock.patch("app.utils.fatal_notice.shutil.which", side_effect=lambda n: f"/usr/bin/{n}" if n in tools else None),
    )


class ProgressNoticeLinuxTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("DISPLAY", "WAYLAND_DISPLAY"):
            os.environ.pop(name, None)

    def _show(self, **kwargs):
        platform, env, which = _linux(**kwargs)
        with platform, env, which, mock.patch("app.utils.fatal_notice.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = None  # still showing
            notice = fatal_notice.show_progress_notice("网哨数据升级", NOTICE_TEXT)
            notice.close()
        return popen

    def test_zenity_info_is_started_and_terminated(self):
        popen = self._show()
        self.assertEqual(popen.call_args.args[0], ["zenity", "--info", "--title", "网哨数据升级", "--text", NOTICE_TEXT])
        popen.return_value.terminate.assert_called_once()

    def test_notify_send_fallback(self):
        popen = self._show(tools=("notify-send",))
        self.assertEqual(popen.call_args.args[0], ["notify-send", "网哨数据升级", NOTICE_TEXT])

    def test_noop_when_headless_or_nothing_available(self):
        self.assertFalse(self._show(display=False).called)
        self.assertFalse(self._show(tools=()).called)

    def test_failures_never_raise(self):
        platform, env, which = _linux()
        with platform, env, which, \
                mock.patch("app.utils.fatal_notice.subprocess.Popen", side_effect=OSError("boom")):
            fatal_notice.show_progress_notice("t", "m").close()
        with platform, env, which, mock.patch("app.utils.fatal_notice.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = None
            popen.return_value.terminate.side_effect = OSError("gone")
            fatal_notice.show_progress_notice("t", "m").close()


class ProgressNoticeWindowsTests(unittest.TestCase):
    def test_message_box_runs_in_a_thread_and_is_closed(self):
        closed = threading.Event()
        user32 = mock.Mock()
        user32.MessageBoxW.side_effect = lambda *_args: closed.wait(5)
        user32.FindWindowW.return_value = 4242
        user32.PostMessageW.side_effect = lambda *_args: closed.set()
        windll = mock.Mock(user32=user32)
        with mock.patch("app.utils.fatal_notice.sys.platform", "win32"), \
                mock.patch("ctypes.windll", windll, create=True):
            notice = fatal_notice.show_progress_notice("网哨数据升级", NOTICE_TEXT)
            notice.close()
        self.assertEqual(user32.MessageBoxW.call_args.args[1:3], (NOTICE_TEXT, "网哨数据升级"))
        user32.FindWindowW.assert_called_with("#32770", "网哨数据升级")
        self.assertEqual(user32.PostMessageW.call_args.args, (4242, 0x0010, 0, 0))
        self.assertTrue(closed.is_set())

    def test_windows_failure_never_raises(self):
        with mock.patch("app.utils.fatal_notice.sys.platform", "win32"), \
                mock.patch("ctypes.windll", None, create=True):
            fatal_notice.show_progress_notice("t", "m").close()


class _Root(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION - 1}), encoding="utf-8")
        self.db = self.root / "data" / "monitor.db"
        create_v3_database(self.db, history_rows=20)
        self.marker = self.root / "data" / "upgrade-in-progress"

    def _config_current(self):
        # Config migration runs later (ConfigManager.load_settings); simulate it.
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"config_version": CONFIG_VERSION}), encoding="utf-8")


class UpgradeVisibilityTests(_Root):
    def test_notice_shown_only_while_an_upgrade_runs(self):
        with mock.patch("app.utils.fatal_notice.show_progress_notice") as show:
            ensure_upgrade_safe(self.root, show_notice=True)
            show.assert_called_once_with("网哨数据升级", NOTICE_TEXT)
            show.return_value.close.assert_called_once()
            show.reset_mock()
            self._config_current()
            self.assertIsNone(ensure_upgrade_safe(self.root, show_notice=True))  # nothing left to upgrade
            show.assert_not_called()

    def test_notice_is_off_by_default_and_closed_on_failure(self):
        with mock.patch("app.utils.fatal_notice.show_progress_notice") as show:
            ensure_upgrade_safe(self.root)
            show.assert_not_called()
        create_v3_database(self.root / "other" / "data" / "monitor.db", history_rows=1)
        with mock.patch("app.utils.fatal_notice.show_progress_notice") as show, \
                mock.patch("app.utils.upgrade_guard.create_verified_backup", side_effect=UpgradeBlocked("r", "h")), \
                self.assertRaises(UpgradeBlocked):
            ensure_upgrade_safe(self.root / "other", show_notice=True)
        show.return_value.close.assert_called_once()

    def test_build_monitor_core_asks_for_the_notice(self):
        from app.core import assembly
        with mock.patch.object(assembly, "ensure_upgrade_safe", side_effect=UpgradeBlocked("r", "h")) as guard, \
                mock.patch.object(assembly, "setup_logging"), self.assertRaises(UpgradeBlocked):
            assembly.build_monitor_core(mock.Mock(root=self.root))
        self.assertEqual(guard.call_args.kwargs, {"show_notice": True})

    def test_marker_exists_during_the_upgrade_and_is_removed_after(self):
        seen = {}

        def hook(point):
            if point == "migrated":
                seen.update(json.loads(self.marker.read_text("utf-8")))

        with mock.patch.object(db_migration, "FAULT_HOOK", hook):
            ensure_upgrade_safe(self.root)
        self.assertEqual(seen["pid"], os.getpid())
        self.assertIn("started_at", seen)
        self.assertFalse(self.marker.exists())

    def test_marker_removed_when_the_upgrade_fails(self):
        with mock.patch("app.utils.upgrade_guard.create_verified_backup", side_effect=UpgradeBlocked("r", "h")), \
                self.assertRaises(UpgradeBlocked):
            ensure_upgrade_safe(self.root)
        self.assertFalse(self.marker.exists())

    def test_stale_marker_from_a_killed_run_is_cleared(self):
        ensure_upgrade_safe(self.root)
        self._config_current()
        self.marker.write_text('{"pid": 1}', encoding="utf-8")
        self.assertIsNone(ensure_upgrade_safe(self.root))
        self.assertFalse(self.marker.exists())

    def test_every_phase_is_logged_with_elapsed_time(self):
        with self.assertLogs("network_monitor.upgrade", "INFO") as logs:
            ensure_upgrade_safe(self.root)
        text = "\n".join(logs.output)
        for phase in ("升级前检查", "开始升级前备份", "升级前备份完成", "备份校验通过", "复制到迁移副本",
                      "表结构升级", "副本核对通过", "切换", "数据升级完成"):
            self.assertIn(phase, text)
        self.assertIn("MB", text)
        self.assertGreaterEqual(text.count("秒"), 6)


class SecondLaunchTests(_Root):
    def _second_launch(self, argv=()):
        from app import main
        err = io.StringIO()
        with mock.patch("app.main.SingleInstanceGuard") as guard_cls, \
                mock.patch("app.main.notify_existing_instance_to_show", return_value=False), \
                mock.patch("app.utils.config.application_root", return_value=self.root), \
                mock.patch("app.utils.fatal_notice.show_message") as dialog, redirect_stderr(err):
            guard_cls.return_value.acquire.return_value = False
            code = main.run(list(argv))
        return code, dialog, err.getvalue()

    def test_second_launch_during_upgrade_is_told_to_wait(self):
        self.marker.write_text(json.dumps({"pid": 1, "started_at": "x"}), encoding="utf-8")
        code, dialog, _ = self._second_launch()
        self.assertEqual(code, 0)
        dialog.assert_called_once_with("网哨", "正在升级数据，请稍候完成后再打开。", error=False)

    def test_second_launch_without_upgrade_keeps_the_old_message(self):
        code, dialog, err = self._second_launch()
        self.assertEqual(code, 1)
        dialog.assert_not_called()
        self.assertIn("网哨已在运行", err)


if __name__ == "__main__":
    unittest.main()
