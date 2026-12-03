"""Files holding secrets are written owner-only (0600) on POSIX (S3).

The atomic writers create their temp file via mkstemp (0600) and rename it
over the target, so the property holds today; this test pins it so a future
switch to plain open("w") (umask-dependent, usually 0644) is caught.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

import paramiko

from app.core.config_backup import _remember_host_key, known_hosts_path
from app.core.snmp_profiles import save_custom_profiles
from app.core.ssh_credentials import save_ssh_credentials
from app.utils.config import ConfigManager


@unittest.skipIf(sys.platform == "win32", "POSIX permission bits")
class SecretFilePermissionTests(unittest.TestCase):
    def test_all_config_files_are_owner_only_even_with_a_permissive_umask(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        with tempfile.TemporaryDirectory() as tmp:
            manager = ConfigManager(Path(tmp))
            manager.ensure_files()
            manager.save_settings(manager.load_settings())  # also writes settings.json.bak
            manager.save_targets(manager.load_targets())
            manager.save_topology_layout({"a|b|ping": {"x": 1.0, "y": 2.0}})
            save_ssh_credentials(
                manager.ssh_credentials_path,
                [{"id": "c1", "name": "RO", "username": "ro", "password": "pw", "port": 22}],
            )
            save_custom_profiles(manager.custom_oid_profiles_path, [])
            _remember_host_key(known_hosts_path(manager.config_dir), "10.0.0.1", paramiko.ECDSAKey.generate())

            modes = {
                str(path.relative_to(tmp)): path.stat().st_mode & 0o777
                for path in manager.config_dir.rglob("*") if path.is_file()
            }
        self.assertGreaterEqual(len(modes), 8, modes)
        self.assertEqual({name: oct(mode) for name, mode in modes.items() if mode != 0o600}, {})


if __name__ == "__main__":
    unittest.main()
