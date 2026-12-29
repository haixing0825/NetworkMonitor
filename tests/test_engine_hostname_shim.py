"""The pysnmp hostname shim must be thread-safe and must not affect SSH key derivation."""
from __future__ import annotations

import os
import platform
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core import snmp_check, ssh_credentials


class EngineHostnameShimTests(unittest.TestCase):
    def test_concurrent_shims_always_restore_the_real_platform_node(self) -> None:
        real = platform.node
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(50):
                    with snmp_check._safe_engine_construction():
                        time.sleep(0.0002)
            except BaseException as error:  # pragma: no cover - surfaced below
                errors.append(error)

        with patch.object(snmp_check, "_NEEDS_ASCII_HOSTNAME_SHIM", True):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, [])
        # Previously interleaved swaps could leave the lambda installed forever.
        self.assertIs(platform.node, real)

    def test_shim_is_a_no_op_for_ascii_hostnames(self) -> None:
        real = platform.node
        with patch.object(snmp_check, "_NEEDS_ASCII_HOSTNAME_SHIM", False):
            with snmp_check._safe_engine_construction():
                self.assertIs(platform.node, real)


class CredentialKeyStabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.config_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_secret_round_trips_while_another_thread_holds_the_snmp_shim(self) -> None:
        token = ssh_credentials.encrypt_secret("s3cret!", self.config_dir)
        with patch.object(snmp_check, "_NEEDS_ASCII_HOSTNAME_SHIM", True):
            with snmp_check._safe_engine_construction():
                # platform.node() now lies; derivation must not follow it.
                self.assertEqual(platform.node(), "network-monitor")
                self.assertEqual(ssh_credentials.decrypt_secret(token, self.config_dir), "s3cret!")
                token_during_shim = ssh_credentials.encrypt_secret("other", self.config_dir)
        self.assertEqual(ssh_credentials.decrypt_secret(token_during_shim, self.config_dir), "other")

    def test_key_derivation_survives_missing_controlling_terminal(self) -> None:
        token = ssh_credentials.encrypt_secret("pw", self.config_dir)
        with patch.object(os, "getlogin", side_effect=OSError("no tty")), \
                patch.object(ssh_credentials.getpass, "getuser", return_value=ssh_credentials._login_name()):
            self.assertEqual(ssh_credentials.decrypt_secret(token, self.config_dir), "pw")
        with patch.object(os, "getlogin", side_effect=OSError("no tty")):
            # Must not raise (it used to propagate OSError out of encrypt).
            self.assertTrue(ssh_credentials.encrypt_secret("pw", self.config_dir).startswith("enc:v1:"))


class TestAgentTests(unittest.TestCase):
    def test_the_v3_test_agent_starts_on_a_computer_with_a_chinese_name(self) -> None:
        from tests._snmp_agent import text
        from tests._snmp_v3_agent import MockSnmpV3Agent

        def node() -> str:
            return "运维电脑"

        with (patch.object(platform, "node", node), patch.object(snmp_check, "_REAL_PLATFORM_NODE", node),
              patch.object(snmp_check, "_NEEDS_ASCII_HOSTNAME_SHIM", True),
              MockSnmpV3Agent("reader", "auth-secret", "priv-secret", {snmp_check.SYS_NAME_OID: text("SW")}) as agent):
            self.assertGreater(agent.port, 0)


if __name__ == "__main__":
    unittest.main()
