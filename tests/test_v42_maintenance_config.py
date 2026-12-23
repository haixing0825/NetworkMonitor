"""Where maintenance windows are stored, and what becomes of the old per-device mute (V4.2 R3.1)."""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.maintenance import absorb_muted_until, parse_windows
from app.utils.config import CONFIG_VERSION, ConfigManager, export_config_bundle
from tests.test_local_tools_and_data_api import ToolsDataHarness

NOW = datetime(2026, 12, 23, 4, 0, tzinfo=timezone.utc)


def switch(name: str = "SW1", **more: Any) -> dict[str, Any]:
    return {"name": name, "address": "10.0.0.1", "check_type": "ping", **more}


class AbsorbTests(unittest.TestCase):
    def _one(self, raw: Any) -> list[dict[str, Any]]:
        targets, windows, changed = absorb_muted_until([switch(muted_until=raw)], [], NOW)
        self.assertTrue(changed)
        self.assertNotIn("muted_until", targets[0])
        return windows

    def test_naive_value_is_local_time(self) -> None:
        local = (NOW + timedelta(hours=2)).astimezone().replace(tzinfo=None)
        (window,) = self._one(local.isoformat(timespec="seconds"))
        self.assertEqual((window["start_utc"], window["end_utc"]), ("2026-12-23T04:00:00Z", "2026-12-23T06:00:00Z"))
        self.assertEqual((window["scope"], window["ref"], window["quick"], window["repeat"]),
                         ("target", "SW1|10.0.0.1|ping", True, "once"))
        self.assertEqual(parse_windows([window])[1], [])

    def test_aware_value_keeps_its_instant(self) -> None:
        for raw in ("2026-12-23T14:00:00+08:00", "2026-12-23T06:00:00+00:00", "2026-12-23T06:00:00Z"):
            self.assertEqual(self._one(raw)[0]["end_utc"], "2026-12-23T06:00:00Z", raw)

    def test_expired_and_broken_values_are_dropped(self) -> None:
        for raw in ("2020-01-01T00:00:00", "soon", "", None, 5):
            self.assertEqual(self._one(raw), [], raw)

    def test_again_gives_the_same_window_once(self) -> None:
        old = [switch(muted_until="2026-12-23T06:00:00Z")]
        _targets, windows, _changed = absorb_muted_until(old, [], NOW)
        again = absorb_muted_until(old, windows, NOW + timedelta(minutes=5))
        self.assertEqual(again[1], windows)
        self.assertEqual(absorb_muted_until([switch()], windows, NOW), ([switch()], windows, False))


class StartTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = ConfigManager(Path(folder.name) / "数据 目录")
        self.config.ensure_files()
        until = datetime.now() + timedelta(hours=2)
        self.old = [switch(muted_until=until.isoformat(timespec="seconds")), switch("SW2")]
        self.config.save_targets(self.old)

    def _start(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return self.config.absorb_old_mutes(self.config.load_targets(), self.config.load_settings())

    def _stored(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return (json.loads(self.config.targets_path.read_text("utf-8")),
                json.loads(self.config.settings_path.read_text("utf-8"))["maintenance_windows"])

    def test_converted_and_stored(self) -> None:
        targets, settings = self._start()
        self.assertEqual(len(settings["maintenance_windows"]), 1)
        self.assertEqual(self._stored(), (targets, settings["maintenance_windows"]))
        self.assertEqual([t.get("muted_until") for t in targets], [None, None])
        self.assertEqual(settings["config_version"], CONFIG_VERSION)

    def test_interrupted_between_the_two_files(self) -> None:
        with mock.patch.object(self.config, "save_targets", side_effect=OSError("cut")):
            targets, settings = self._start()  # goes on with what it has
        self.assertNotIn("muted_until", targets[0])
        self.assertIn("muted_until", self._stored()[0][0])
        again = self._start()
        self.assertEqual(again[1]["maintenance_windows"], settings["maintenance_windows"])
        self.assertNotIn("muted_until", self._stored()[0][0])

    def test_v411_wrote_again(self) -> None:
        _targets, settings = self._start()
        self.config.save_targets([self.old[0], switch("SW2", muted_until=self.old[0]["muted_until"])])
        windows = self._start()[1]["maintenance_windows"]
        self.assertEqual(windows[0], settings["maintenance_windows"][0])
        self.assertEqual([w["ref"] for w in windows], ["SW1|10.0.0.1|ping", "SW2|10.0.0.1|ping"])

    def test_nothing_to_convert_writes_nothing(self) -> None:
        self._start()
        with mock.patch.object(ConfigManager, "_write_json", side_effect=AssertionError("written")):
            self._start()

    def test_damaged_list_in_the_file(self) -> None:
        self.config.save_settings({**self.config.load_settings(), "maintenance_windows": "text"})
        self.assertEqual(len(self._start()[1]["maintenance_windows"]), 1)


class BundleTests(ToolsDataHarness):
    WINDOW = {"id": "w1", "scope": "global", "ref": "", "start_utc": "2027-01-01T00:00:00Z", "end_utc": "2027-01-01T02:00:00Z",
              "repeat": "once", "days": [], "until_utc": None, "note": "张三割接", "quick": False}

    def _bundle(self, targets: list[dict[str, Any]], **settings: Any) -> bytes:
        path = self.tmp / "in.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("targets.json", json.dumps(targets))
            archive.writestr("settings.json", json.dumps({"config_version": 3, **settings}))
        return path.read_bytes()

    def _import(self, data: bytes) -> dict[str, Any]:
        answer = self.client.post("/api/local/data/config-bundle/import", headers=self.hdrs,
                                  files={"file": ("in.zip", data, "application/zip")})
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()

    def _windows(self) -> list[dict[str, Any]]:
        return self.rt.get_state_snapshot()["settings"]["maintenance_windows"]

    def test_import_of_a_v411_bundle(self) -> None:
        until = (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds")
        self._import(self._bundle([switch(muted_until=until)]))
        self.assertEqual([w["ref"] for w in self._windows()], ["SW1|10.0.0.1|ping"])
        self.assertNotIn("muted_until", self.rt.get_state_snapshot()["targets"][0])

    def test_import_skips_broken_windows_with_a_warning(self) -> None:
        answer = self._import(self._bundle([switch()], maintenance_windows=[self.WINDOW, {"id": "x"}]))
        self.assertEqual(self._windows(), [self.WINDOW])
        self.assertTrue(any("第 2 个维护窗口" in text for text in answer["warnings"]), answer)

    def test_import_tells_which_windows_go(self) -> None:
        self._import(self._bundle([switch()], maintenance_windows=[self.WINDOW]))
        quiet = self._import(self._bundle([switch()], maintenance_windows=[self.WINDOW]))
        self.assertEqual(quiet["warnings"], [])
        answer = self._import(self._bundle([switch()]))
        self.assertTrue(any("1 个维护窗口" in text for text in answer["warnings"]), answer)

    def test_redacted_export_clears_notes(self) -> None:
        path = self.tmp / "out.zip"
        for redacted, note in ((False, "张三割接"), (True, "")):
            export_config_bundle(path, [switch()], {"maintenance_windows": [self.WINDOW]}, redact_secrets=redacted)
            with zipfile.ZipFile(path) as archive:
                stored = json.loads(archive.read("settings.json"))["maintenance_windows"]
            self.assertEqual(stored, [{**self.WINDOW, "note": note}])


if __name__ == "__main__":
    unittest.main()
