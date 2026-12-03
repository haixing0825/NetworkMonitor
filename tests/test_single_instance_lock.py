"""Linux single-instance lock location and failure handling (S2)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.utils.autostart import SingleInstanceGuard, default_lock_path


@unittest.skipUnless(sys.platform.startswith("linux"), "flock-based guard is Linux only")
class SingleInstanceLockTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_prefers_private_xdg_runtime_dir(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.dir)}):
            self.assertEqual(default_lock_path(), self.dir / "network-monitor.lock")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.dir / "missing")}):
            self.assertEqual(default_lock_path().name, f"network-monitor-{os.getuid()}.lock")

    def test_second_instance_is_refused_and_does_not_wipe_the_pid(self) -> None:
        lock = self.dir / "nm.lock"
        first = SingleInstanceGuard(lock_path=lock)
        self.assertTrue(first.acquire())
        self.addCleanup(first.release)
        self.assertFalse(SingleInstanceGuard(lock_path=lock).acquire())
        # Regression: the old code opened with "w" before locking, erasing it.
        self.assertEqual(lock.read_text(encoding="utf-8"), str(os.getpid()))
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_planted_symlink_is_not_followed_and_failure_is_logged(self) -> None:
        # Regression: errors were swallowed silently (return True, no log).
        victim = self.dir / "victim.txt"
        victim.write_text("keep me", encoding="utf-8")
        lock = self.dir / "nm.lock"
        lock.symlink_to(victim)
        with self.assertLogs("network_monitor", level="WARNING") as logs:
            self.assertTrue(SingleInstanceGuard(lock_path=lock).acquire())
        self.assertIn("防多开", "".join(logs.output))
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep me")


if __name__ == "__main__":
    unittest.main()
