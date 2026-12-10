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
