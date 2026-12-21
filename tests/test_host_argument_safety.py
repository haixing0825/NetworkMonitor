"""Target addresses must never be interpreted as commands or CLI options."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from app.core import ping_check
from app.utils.netutil import is_safe_host_argument


class HostArgumentSafetyTests(unittest.TestCase):
    def test_accepts_normal_hosts(self) -> None:
        for host in ("192.168.1.1", "core-sw.example.local", "fe80::1", "2001:db8::10", "sw_01", "localhost"):
            self.assertTrue(is_safe_host_argument(host), host)
        self.assertTrue(is_safe_host_argument("admin@10.0.0.1", allow_user=True))

    def test_rejects_shell_metacharacters_and_option_injection(self) -> None:
        for host in (
            "",
            "10.0.0.1 & calc",
            "10.0.0.1&&whoami",
            "10.0.0.1|nc",
            "a;rm -rf /",
            "$(id)",
            "`id`",
            "%COMSPEC%",
            "-oProxyCommand=calc",
            "--help",
            "host name",
            "10.0.0.1\nnext",
            'a"b',
            "a^b",
        ):
            self.assertFalse(is_safe_host_argument(host), host)
        # user@ is only accepted where the caller explicitly allows it.
        self.assertFalse(is_safe_host_argument("admin@10.0.0.1"))
        self.assertFalse(is_safe_host_argument("-l@host", allow_user=True))

    def test_ping_refuses_option_like_address_without_running_ping(self) -> None:
        with patch.object(ping_check.subprocess, "run") as run:
            result = ping_check.check("-f")
        run.assert_not_called()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["error_kind"], "internal")


if __name__ == "__main__":
    unittest.main()
