"""Private files must stay private even in a portable install shared by local users."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core.snmp_inspection import readonly_guard as guard
from app.utils import private_files


class PrivateFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / guard.HMAC_KEY_FILE

    def test_unverifiable_key_is_not_read_or_reused(self):
        self.path.write_bytes(b"k" * 32)
        with mock.patch.object(guard, "ensure_private_file_permissions", return_value=False), \
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read unverified key")), \
                self.assertLogs("network_monitor.snmp_inspection", "WARNING"):
            first = guard.load_or_create_hmac_key(self.root)
            second = guard.load_or_create_hmac_key(self.root)
        self.assertEqual(len(first), 32)
        self.assertNotEqual(first, second)
        self.assertEqual(self.path.read_bytes(), b"k" * 32)

    def test_failed_fsync_preserves_original_and_removes_temp(self):
        self.path.write_bytes(b"old")
        with mock.patch.object(os, "fsync", side_effect=OSError("flush failed")), self.assertRaises(OSError):
            private_files.write_private_file(self.path, "new")
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits")
    def test_old_key_is_restricted_to_0600(self):
        self.path.write_bytes(b"k" * 32)
        self.path.chmod(0o644)
        self.assertEqual(guard.load_or_create_hmac_key(self.root), b"k" * 32)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    @unittest.skipUnless(sys.platform == "win32", "Windows DACL")
    def test_inherited_users_read_is_replaced_by_protected_dacl(self):
        from app.utils.windows_private_files import _dacl, _private_descriptor

        def icacls(path, *args):
            subprocess.run(["icacls.exe", str(path), *args], capture_output=True, check=True)

        def dacl(path):
            dump = self.root / "permissions.txt"
            icacls(path, "/save", str(dump))
            return dump.read_text(encoding="utf-16-le").splitlines()[1]

        icacls(self.root, "/grant", "*S-1-5-32-545:(OI)(CI)R")  # BUILTIN\Users
        # Canonicalize via Win32 so built-in Administrator (RID 500) matches its SDDL alias "LA".
        with _private_descriptor() as descriptor:
            expected = _dacl(descriptor)
        self.assertTrue(expected.startswith("D:P("), expected)
        self.assertNotIn("BU)", expected)
        session = self.root / "runtime.json"
        session.write_text("old", encoding="utf-8")
        self.assertIn("(A;ID;FR;;;BU)", dacl(session))
        private_files.write_private_file(session, "new")
        self.assertEqual(dacl(session), expected)
        key = guard.load_or_create_hmac_key(self.root)
        self.assertEqual(dacl(self.path), expected)
        icacls(self.path, "/reset")
        self.assertIn("(A;ID;FR;;;BU)", dacl(self.path))
        self.assertEqual(guard.load_or_create_hmac_key(self.root), key)
        self.assertEqual(dacl(self.path), expected)

    @unittest.skipUnless(sys.platform == "win32", "Windows DACL")
    def test_non_persistent_acl_refuses_new_key_and_falls_back_for_existing_key(self):
        from app.utils import windows_private_files

        with mock.patch.object(windows_private_files, "_get_security", side_effect=OSError("ACL unsupported")), \
                self.assertLogs("network_monitor.snmp_inspection", "WARNING"):
            self.assertEqual(len(guard.load_or_create_hmac_key(self.root)), 32)
            self.assertEqual(list(self.root.iterdir()), [])
        # Even a successful API return is insufficient if the new ACL did not stick.
        with mock.patch.object(windows_private_files, "_set_security", return_value=True), \
                self.assertLogs("network_monitor.snmp_inspection", "WARNING"):
            self.path.write_bytes(b"k" * 32)
            self.assertNotEqual(guard.load_or_create_hmac_key(self.root), b"k" * 32)
