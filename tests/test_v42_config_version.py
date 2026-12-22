"""The upgrade guard reads config_version exactly as ConfigManager does (one shared parser)."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.utils import config as config_module
from app.utils.config import CONFIG_VERSION, ConfigManager
from app.utils.upgrade_guard import UpgradeBlocked, ensure_upgrade_safe, inspect_upgrade

_MISSING = object()


class ParseConfigVersionTests(unittest.TestCase):
    def test_values(self):
        self.assertEqual(config_module.parse_config_version("4"), 4)
        self.assertEqual(config_module.parse_config_version(4), 4)
        self.assertEqual(config_module.parse_config_version("3"), 3)
        self.assertEqual(config_module.parse_config_version(" 3 "), 3)
        self.assertEqual(config_module.parse_config_version(3.0), 3)
        self.assertEqual(config_module.parse_config_version(None), 1)  # files from before versioning

    def test_unparseable_values_raise(self):
        for raw in ("abc", True, False, "", "3.5", 3.5, [3], {"v": 3}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                config_module.parse_config_version(raw)


class GuardUsesTheSharedParserTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.root = Path(base) / "数据 目录"
        (self.root / "config").mkdir(parents=True)
        (self.root / "data").mkdir()
        self.settings = self.root / "config" / "settings.json"

    def _write(self, raw):
        body = {"k": "v"} if raw is _MISSING else {"config_version": raw, "k": "v"}
        self.settings.write_text(json.dumps(body), encoding="utf-8")

    def test_newer_config_blocks_whether_number_or_string(self):
        for raw in (CONFIG_VERSION + 1, str(CONFIG_VERSION + 1)):
            with self.subTest(raw=raw):
                self._write(raw)
                before = self.settings.read_bytes()
                with self.assertRaises(UpgradeBlocked) as cm:
                    ensure_upgrade_safe(self.root)
                self.assertIn("数据来自更新版本的网哨", cm.exception.reason)
                self.assertIn(f"配置 v{CONFIG_VERSION + 1}", cm.exception.reason)
                self.assertEqual(self.settings.read_bytes(), before)

    def test_current_string_version_needs_no_upgrade(self):
        self._write(str(CONFIG_VERSION))
        plan = inspect_upgrade(self.root)
        self.assertEqual(plan.config_from, CONFIG_VERSION)
        self.assertFalse(plan.needs_upgrade)
        settings = ConfigManager(self.root).load_settings()  # ConfigManager agrees: nothing to migrate
        self.assertEqual(settings["config_version"], str(CONFIG_VERSION))
        self.assertFalse((self.root / "config" / "backups").exists())

    def test_missing_version_is_v1(self):
        for raw in (_MISSING, None):
            with self.subTest(raw=raw):
                self._write(raw)
                self.assertEqual(inspect_upgrade(self.root).config_from, 1)

    def test_unparseable_version_blocks_with_an_actionable_message(self):
        for raw in ("abc", True):
            with self.subTest(raw=raw):
                self._write(raw)
                before = self.settings.read_bytes()
                with self.assertRaises(UpgradeBlocked) as cm:
                    ensure_upgrade_safe(self.root)
                self.assertIn(str(self.settings), cm.exception.reason)
                self.assertIn("config_version 无法识别", cm.exception.reason)
                self.assertIn(json.dumps(raw, ensure_ascii=False), cm.exception.reason)
                self.assertIn("整数", cm.exception.hint)
                self.assertIn("原配置与数据未做任何修改", cm.exception.hint)
                self.assertEqual(self.settings.read_bytes(), before)
                with self.assertRaises(UpgradeBlocked):  # never silently treated as an old config
                    ConfigManager(self.root).load_settings()
                self.assertEqual(self.settings.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
