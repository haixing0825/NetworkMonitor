"""Behaviour of MonitorRuntime beyond the plan's smoke test."""
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core.runtime import SUBSCRIBER_QUEUE_SIZE, MonitorRuntime
from app.utils.config import DEFAULT_SETTINGS, ConfigManager
from app.utils.database import MonitorDatabase

TARGET = {"name": "CoreSW", "address": "10.0.0.1", "check_type": "ping", "enabled": True, "alert_enabled": True}
KEY = "CoreSW|10.0.0.1|ping"


class RuntimeFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.cfg = ConfigManager(root)
        self.cfg.ensure_files()
        self.db = MonitorDatabase(root / "data" / "monitor.db")
        self.settings = {**DEFAULT_SETTINGS, "failure_threshold": 1}
        self.monitor = mock.Mock(is_running=True, is_paused=False, paused_at=None)
        self.tray = mock.Mock()
        self.on_saved = mock.Mock()
        beep = mock.patch("app.core.runtime.play_alert_beep")
        self.beep = beep.start()
        self.addCleanup(beep.stop)
        self.rt = MonitorRuntime(
            config=self.cfg, database=self.db, monitor=self.monitor, alert_engine=mock.Mock(),
            notifier=mock.Mock(), event_queue=queue.Queue(), logger=mock.Mock(),
            targets=[dict(TARGET)], settings=self.settings, tray=self.tray, on_settings_saved=self.on_saved,
        )

    def down(self, target: dict | None = None) -> None:
        self.rt._handle_event({"event": "result", "target": target or dict(TARGET),
                               "result": {"status": "down", "error_msg": "timeout"}})


class RuntimeBehaviourTests(RuntimeFixture):
    def test_result_for_deleted_target_is_ignored(self) -> None:
        self.down({**TARGET, "name": "Gone"})
        self.assertEqual(self.rt.get_state_snapshot()["active_alerts"], {})
        self.beep.assert_not_called()

    def test_sound_setting_off_suppresses_beep_but_alert_still_recorded(self) -> None:
        self.rt.update_settings({**self.settings, "desktop_alert_sound_enabled": False})
        self.down()
        self.assertIn(KEY, self.rt.get_state_snapshot()["active_alerts"])
        self.beep.assert_not_called()

    def test_recovery_clears_alert_and_notifies_tray(self) -> None:
        self.down()
        self.rt._handle_event({"event": "result", "target": dict(TARGET), "result": {"status": "up"}})
        self.assertEqual(self.rt.get_state_snapshot()["active_alerts"], {})
        titles = [c.args[0] for c in self.tray.notify.call_args_list]
        self.assertEqual(titles, ["网络断开告警", "网络恢复"])

    def test_saving_config_persists_prunes_alerts_and_calls_listener(self) -> None:
        self.down()
        self.rt.save_targets_and_settings([], {**self.settings, "log_level": "BOGUS"})
        self.assertEqual(self.cfg.load_targets(), [])
        snap = self.rt.get_state_snapshot()
        self.assertEqual(snap["active_alerts"], {})
        self.assertEqual(snap["targets"], [])
        self.monitor.update_targets.assert_called_with([])
        self.on_saved.assert_called_once()

    def test_failed_write_leaves_memory_unchanged(self) -> None:
        with mock.patch.object(self.cfg, "save_targets", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.rt.update_targets([])
        self.assertEqual(len(self.rt.get_state_snapshot()["targets"]), 1)

    def test_pause_and_resume_drive_monitor_and_tray_label(self) -> None:
        _, sub = self.rt.subscribe_events()
        self.rt.pause_monitoring()
        self.monitor.pause.assert_called_once()
        self.assertTrue(self.tray.paused)
        self.assertEqual(sub.get_nowait()["reason"], "paused")
        self.rt.resume_monitoring()
        self.monitor.resume.assert_called_once()
        self.assertFalse(self.tray.paused)

    def test_tray_toggle_event_pauses_when_running(self) -> None:
        self.rt._handle_event({"event": "tray_toggle_pause"})
        self.monitor.pause.assert_called_once()

    def test_slow_subscriber_drops_oldest_instead_of_blocking(self) -> None:
        _, sub = self.rt.subscribe_events()
        for i in range(SUBSCRIBER_QUEUE_SIZE + 5):
            self.rt.broadcast({"n": i})
        self.assertEqual(sub.qsize(), SUBSCRIBER_QUEUE_SIZE)
        self.assertEqual(sub.get_nowait()["n"], 5)

    def test_inspection_events_update_state(self) -> None:
        self.rt._handle_event({"event": "inspection_progress", "summary": {"completed": 1, "total": 4, "down": 0}})
        state = self.rt.get_state_snapshot()["inspection_state"]
        self.assertEqual(state["status"], "progress")
        self.assertEqual(state["summary"]["total"], 4)

    def test_topology_positions_round_trip_and_skip_bad_entries(self) -> None:
        self.rt.save_topology_positions({"A": {"x": 1.26, "y": 2}, "B": {"x": "bad"}})
        self.assertEqual(self.cfg.load_topology_layout(), {"A": {"x": 1.3, "y": 2.0}})
        self.assertEqual(self.rt.get_state_snapshot()["topology_positions"], {"A": {"x": 1.3, "y": 2.0}})


class AlertBeepTests(unittest.TestCase):
    def test_linux_uses_paplay_with_clean_env(self) -> None:
        from app.core import sound

        with mock.patch.object(sound, "winsound", None), mock.patch("sys.platform", "linux"), \
                mock.patch.object(sound.shutil, "which", side_effect=lambda n: "/usr/bin/paplay" if n == "paplay" else None), \
                mock.patch.object(sound, "spawn_clean") as spawn:
            sound.play_alert_beep(mock.Mock())
        args = spawn.call_args.args[0]
        self.assertEqual(args[0], "/usr/bin/paplay")
        self.assertTrue(args[1].endswith("alert_beep.wav"))

    def test_no_player_is_silent(self) -> None:
        from app.core import sound

        with mock.patch.object(sound, "winsound", None), mock.patch("sys.platform", "linux"), \
                mock.patch.object(sound.shutil, "which", return_value=None), \
                mock.patch.object(sound, "spawn_clean") as spawn:
            sound.play_alert_beep(mock.Mock())
        spawn.assert_not_called()

    def test_beep_asset_is_small(self) -> None:
        wav = Path(__file__).resolve().parents[1] / "assets" / "alert_beep.wav"
        self.assertLess(wav.stat().st_size, 20 * 1024)
