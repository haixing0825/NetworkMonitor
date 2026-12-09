import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class LegacyRuntimeBridgeTests(unittest.TestCase):
    def test_legacy_web_server_reads_directly_from_runtime_without_web_state_holder(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.core.web_server import ReadOnlyWebDashboardServer
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        import urllib.request
        import json

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            targets = [{"name": "SW-Bridge", "address": "127.0.0.1", "check_type": "ping", "enabled": True}]
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=targets),
                alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=targets, settings=dict(DEFAULT_SETTINGS), tray=None,
            )
            server = ReadOnlyWebDashboardServer(get_state=rt.build_legacy_web_state, logger=mock.Mock())
            ok, _ = server.start("127.0.0.1", 0, "")
            self.addCleanup(server.stop)
            self.assertTrue(ok)
            url = f"http://127.0.0.1:{server.port}/api/targets"
            with urllib.request.urlopen(url, timeout=3) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(rows[0]["name"], "SW-Bridge")


class MainWindowRuntimeModeTests(unittest.TestCase):
    """With a runtime, the Tk window is a view: it never consumes the monitor queue,
    never runs its own alarm state machine, and saves through the runtime."""

    def setUp(self) -> None:
        import gc
        import tkinter as tk

        from app.core.runtime import MonitorRuntime
        from app.gui.main_window import MainWindow
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = ConfigManager(Path(tmp.name))
        self.cfg.ensure_files()
        db = MonitorDatabase(Path(tmp.name) / "data" / "monitor.db")
        self.target = {"name": "CoreSW", "address": "10.0.0.1", "check_type": "ping", "enabled": True, "alert_enabled": True}
        self.settings = {**DEFAULT_SETTINGS, "failure_threshold": 1}
        self.event_queue: queue.Queue[dict] = queue.Queue()
        monitor = mock.Mock(is_running=True, is_paused=False, paused_at=None, last_inspection_run_id=None)
        beep = mock.patch("app.core.runtime.play_alert_beep")
        beep.start()
        self.addCleanup(beep.stop)
        self.rt = MonitorRuntime(
            config=self.cfg, database=db, monitor=monitor, alert_engine=mock.Mock(), notifier=mock.Mock(),
            event_queue=self.event_queue, logger=mock.Mock(), targets=[dict(self.target)], settings=self.settings,
        )
        tray_args: dict = {}

        class FakeTray:
            paused = False

            def __init__(self, *args: object, **kwargs: object) -> None:
                tray_args.update(kwargs)

            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

            def update_status(self, _count: int) -> None:
                pass

            def notify(self, *_a: object) -> None:
                pass

        self.tray_args = tray_args
        self.addCleanup(gc.collect)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        with mock.patch("app.gui.main_window.TrayIcon", FakeTray):
            self.window = MainWindow(
                self.root, [dict(self.target)], dict(self.settings), db, monitor, self.event_queue,
                mock.Mock(side_effect=AssertionError("must save through the runtime")), mock.Mock(),
                config_manager=self.cfg, runtime=self.rt,
            )

    def test_window_leaves_the_monitor_queue_to_the_runtime(self) -> None:
        self.event_queue.put({"event": "noop"})
        self.window._poll_events()
        self.assertEqual(self.event_queue.qsize(), 1)

    def test_runtime_alert_reaches_window_without_window_sound(self) -> None:
        self.window._play_desktop_alert_sound = mock.Mock()
        self.rt._handle_event({"event": "result", "target": dict(self.target),
                               "result": {"status": "down", "error_msg": "timeout"}})
        self.window._poll_events()
        self.assertIn("CoreSW|10.0.0.1|ping", self.window._active_desktop_alerts)
        self.window._play_desktop_alert_sound.assert_not_called()

    def test_save_config_and_topology_go_through_runtime(self) -> None:
        self.window._save_config([], dict(self.settings), notify=False)
        self.assertEqual(self.rt.get_state_snapshot()["targets"], [])
        self.assertEqual(self.cfg.load_targets(), [])
        self.window._save_topology_layout({"A": {"x": 1, "y": 2}})
        self.assertEqual(self.rt.get_state_snapshot()["topology_positions"], {"A": {"x": 1.0, "y": 2.0}})

    def test_tray_pause_item_routes_through_the_runtime_queue(self) -> None:
        toggle = self.tray_args.get("toggle_pause")
        self.assertTrue(callable(toggle))
        toggle()
        self.assertEqual(self.event_queue.get_nowait(), {"event": "tray_toggle_pause"})
