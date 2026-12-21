from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from app.utils.fatal_notice import show_fatal_notice
from app.utils.upgrade_guard import UpgradeBlocked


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


if __name__ == "__main__":
    unittest.main()
