"""A fresh install ships no public-Internet sample targets (C3)."""
from __future__ import annotations

import ipaddress
import tempfile
import unittest
from pathlib import Path

from app.utils.config import ConfigManager


class DefaultTargetsTests(unittest.TestCase):
    def test_fresh_install_only_has_private_network_samples(self) -> None:
        # Regression: the 8.8.8.8 sample showed as down, and alerted, on
        # every offline intranet install.
        with tempfile.TemporaryDirectory() as tmp:
            targets = ConfigManager(Path(tmp)).load_targets()
        self.assertTrue(targets)
        for target in targets:
            self.assertTrue(ipaddress.ip_address(target["address"]).is_private, target["address"])


if __name__ == "__main__":
    unittest.main()
