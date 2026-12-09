import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class ProcEnvAndRuntimeTests(unittest.TestCase):
    def test_clean_subprocess_env_restores_ld_library_path_orig_on_linux(self) -> None:
        # Review Focus #2: 防止 PyInstaller _MEIPASS 动态库污染 WebKitGTK 与外部程序
        from app.utils.proc_env import clean_subprocess_env, spawn_clean

        dirty = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/tmp/_MEI123", "LD_LIBRARY_PATH_ORIG": "/usr/lib"}
        with mock.patch("sys.platform", "linux"):
            cleaned = clean_subprocess_env(dirty)
            self.assertEqual(cleaned["LD_LIBRARY_PATH"], "/usr/lib")
            cleaned_empty = clean_subprocess_env({"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/tmp/_MEI123"})
            self.assertNotIn("LD_LIBRARY_PATH", cleaned_empty)
            with mock.patch("subprocess.Popen") as popen_mock:
                spawn_clean(["paplay", "beep.wav"], env=dirty)
                _, kwargs = popen_mock.call_args
                self.assertTrue(kwargs["close_fds"])
                self.assertEqual(kwargs["env"]["LD_LIBRARY_PATH"], "/usr/lib")

    def test_runtime_processes_events_delivers_alert_and_returns_isolated_snapshots(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            ev_q: queue.Queue[dict] = queue.Queue()
            settings = {**DEFAULT_SETTINGS, "failure_threshold": 1, "desktop_alert_sound_enabled": True}
            targets = [{"name": "CoreSW", "address": "10.0.0.1", "check_type": "ping", "enabled": True, "alert_enabled": True}]
            monitor = mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=targets)
            tray = mock.Mock()
            with mock.patch("app.core.runtime.play_alert_beep") as beep_mock:
                rt = MonitorRuntime(
                    config=cfg, database=db, monitor=monitor, alert_engine=mock.Mock(settings=settings),
                    notifier=mock.Mock(), event_queue=ev_q, logger=mock.Mock(),
                    targets=targets, settings=settings, tray=tray,
                )
                sub_id, sub_q = rt.subscribe_events()
                rt.start_background()
                try:
                    ev_q.put({"event": "result", "target": targets[0], "result": {"status": "down", "error_msg": "timeout"}})
                    pushed = sub_q.get(timeout=3.0)
                    self.assertEqual(pushed["type"], "state_changed")
                    snap = rt.get_state_snapshot()
                    self.assertIn("CoreSW|10.0.0.1|ping", snap["active_alerts"])
                    beep_mock.assert_called_once()
                    # 验证返回的快照是隔离副本，外部篡改不影响内部状态
                    snap["targets"].clear()
                    self.assertEqual(len(rt.get_state_snapshot()["targets"]), 1)
                finally:
                    rt.unsubscribe_events(sub_id)
                    rt.shutdown()
