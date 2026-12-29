import json
import queue
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.integrations.delivery import DeliveryOutcome
from tests._local_session import login
from tests.test_v42_stale_results import finish


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class PlatformHealthApiTests(unittest.TestCase):
    PORT = 19331

    def setUp(self) -> None:
        from app.core.alert import AlertEngine
        from app.core.monitor import MonitorEngine
        from app.core.runtime import MonitorRuntime
        from app.integrations.notifiers import MultiChannelNotifier
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        cfg = ConfigManager(self.root)
        cfg.ensure_files()
        self.db = MonitorDatabase(self.root / "data" / "monitor.db")
        self.targets = [
            {"name": "网关", "address": "10.0.0.1", "check_type": "ping", "enabled": True, "interval": 60},
            {"name": "官网", "address": "http://x", "check_type": "http", "enabled": True, "interval": 60},
            {"name": "老设备", "address": "10.0.0.3", "check_type": "ping", "enabled": True, "interval": 60},
            {"name": "停用", "address": "10.0.0.4", "check_type": "ping", "enabled": False, "interval": 60},
        ]
        settings = dict(DEFAULT_SETTINGS)
        self.alert = AlertEngine(settings, mock.Mock(), mock.Mock())
        self.notifier = MultiChannelNotifier({"wechat_webhook": "https://example.invalid/hook?key=SECRET"}, mock.Mock())
        self.monitor = MonitorEngine(self.targets, self.db, self.alert, queue.Queue(), mock.Mock())
        self.addCleanup(finish, self.monitor)
        self.rt = MonitorRuntime(
            config=cfg, database=self.db, monitor=self.monitor, alert_engine=self.alert, notifier=self.notifier,
            event_queue=queue.Queue(), logger=mock.Mock(), targets=self.targets, settings=settings, tray=None,
        )
        self.auth = LocalAuthManager(expected_port=self.PORT)
        app = create_local_app(self.rt, self.auth, on_show_window=lambda: None)
        self.auth.issue_bootstrap_file(self.root)
        self.client = TestClient(app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        self.app = app

    def _login(self) -> None:
        login(self.client, self.auth)

    def _save(self, index: int, status: str, kind: str, when: datetime | None = None, **extra) -> None:
        self.db.save_result(self.targets[index], {
            "status": status, "latency": None, "error_msg": "", "error_kind": kind,
            "check_time": (when or datetime.now()).isoformat(timespec="seconds"), **extra,
        })

    def test_health_requires_local_session(self) -> None:
        response = self.client.get("/api/local/platform-health")
        self.assertIn(response.status_code, (401, 403))

    def test_not_exposed_on_readonly_lan_app(self) -> None:
        from app.web.readonly_app import create_readonly_app
        client = TestClient(create_readonly_app(lambda: {}, password="2468"), client=("192.168.1.40", 51000))
        self.assertIn(client.get("/api/local/platform-health").status_code, (404, 401, 403))
        self.assertEqual(client.get("/api/local/platform-health").status_code, 404)

    def test_all_top_level_fields(self) -> None:
        self._login()
        self._save(0, "up", "ok")
        self._save(1, "unknown", "dns_fail")
        self._save(2, "up", "ok", datetime.now() - timedelta(hours=3))
        body = self.client.get("/api/local/platform-health").json()
        self.assertEqual(
            set(body),
            {"scheduler", "last_success_at", "storage_errors", "disk", "latest_backup", "notifications",
             "collection", "platform_events", "credential_url_warnings"},
        )
        self.assertEqual(set(body["scheduler"]), {"heartbeat_at", "heartbeat_age_s", "in_flight", "due_backlog"})
        self.assertTrue(body["last_success_at"])
        self.assertEqual(body["storage_errors"], {"count": 0, "last": None})
        self.assertGreater(body["disk"]["total_bytes"], 0)
        self.assertEqual(Path(body["disk"]["path"]), self.root / "data")
        self.assertIsNone(body["latest_backup"])
        self.assertEqual(body["notifications"], {"count_24h": 0, "last": None, "channels": []})
        self.assertEqual(body["platform_events"], {"open": [], "recent": []})

    def test_collection_counts_and_unknown_list(self) -> None:
        from app.core.result_kinds import KIND_LABELS
        self._login()
        self._save(0, "up", "ok")
        self._save(1, "unknown", "dns_fail")
        self._save(2, "up", "ok", datetime.now() - timedelta(hours=3))  # stale
        collection = self.client.get("/api/local/platform-health").json()["collection"]
        self.assertEqual(set(collection["by_kind"]), set(KIND_LABELS))
        self.assertEqual(collection["by_kind"]["ok"], 1)
        self.assertEqual(collection["by_kind"]["dns_fail"], 1)
        self.assertEqual(collection["stale"], 1)
        self.assertEqual(sum(collection["by_kind"].values()), 2)
        self.assertEqual(len(collection["unknown_checks"]), 1)
        item = collection["unknown_checks"][0]
        self.assertEqual((item["name"], item["check_type"], item["error_kind"]), ("官网", "http", "dns_fail"))
        self.assertTrue(item["label"] and item["hint"])

    def test_latest_backup_and_events(self) -> None:
        from app.core.platform_events import PlatformEvent
        self._login()
        backup = self.root / "data" / "backups"
        for stamp, version in (("20260101-000000", "4.0.0"), ("20260201-000000", "4.1.1")):
            from app.utils import upgrade_guard
            directory = backup / f"{upgrade_guard._BACKUP_PREFIX}{stamp}"
            directory.mkdir(parents=True)
            (directory / "manifest.json").write_text(json.dumps(
                {"app_version": version, "created_at": f"{stamp}", "files": {}}), encoding="utf-8")
        old = PlatformEvent("common:dns_fail:ping", "旧事件", ("a",))
        self.db.open_platform_event(old, "2026-01-01T00:00:00")
        self.db.close_platform_event("common:dns_fail:ping", "2026-01-01T01:00:00")
        self.db.open_platform_event(PlatformEvent("unknown:global", "进行中", ("b",)), "2026-01-02T00:00:00")
        body = self.client.get("/api/local/platform-health").json()
        self.assertEqual(body["latest_backup"]["app_version"], "4.1.1")
        self.assertEqual([e["title"] for e in body["platform_events"]["recent"]], ["旧事件"])

    def test_latest_backup_is_the_one_restore_would_use(self) -> None:
        from app.utils import upgrade_guard
        from app.utils.database import SCHEMA_VERSION
        self._login()
        backups = self.root / "data" / "backups"
        for stamp, schema in (("20260101-000000", SCHEMA_VERSION - 1), ("20260201-000000", SCHEMA_VERSION)):
            directory = backups / f"{upgrade_guard._BACKUP_PREFIX}{stamp}"
            directory.mkdir(parents=True)
            (directory / "manifest.json").write_text(json.dumps(
                {"app_version": stamp, "created_at": stamp, "schema_version": schema, "files": {}}), encoding="utf-8")
        body = self.client.get("/api/local/platform-health").json()
        self.assertEqual(body["latest_backup"]["app_version"], "20260101-000000")
        self.assertEqual(Path(body["latest_backup"]["path"]), upgrade_guard._pick_backup(self.root, None))

    def test_latest_backup_says_when_it_holds_the_config_only(self) -> None:
        from app.utils import upgrade_guard
        from app.utils.config import CONFIG_VERSION
        from app.utils.database import SCHEMA_VERSION
        self._login()
        directory = self.root / "data" / "backups" / f"{upgrade_guard._BACKUP_PREFIX}20260101-000000"
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(json.dumps(
            {"app_version": "4.2.0", "created_at": "20260101-000000", "schema_version": SCHEMA_VERSION,
             "config_version": CONFIG_VERSION - 1, "components": ["config"], "files": {}}), encoding="utf-8")
        latest = self.client.get("/api/local/platform-health").json()["latest_backup"]
        self.assertEqual(Path(latest["path"]), directory)
        self.assertIs(latest["config_only"], True)

    def test_unreadable_backups_directory_does_not_break_the_page(self) -> None:
        self._login()
        (self.root / "data" / "backups").mkdir(parents=True, exist_ok=True)
        with mock.patch("pathlib.Path.iterdir", side_effect=PermissionError("denied")):
            response = self.client.get("/api/local/platform-health")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["latest_backup"])

    def test_last_success_ignores_dns_failures_and_old_rows(self) -> None:
        self._login()
        self._save(0, "up", "ok", datetime.now() - timedelta(minutes=10))
        self._save(1, "unknown", "dns_fail")
        value = self.client.get("/api/local/platform-health").json()["last_success_at"]
        self.assertLess(datetime.fromisoformat(value), datetime.now() - timedelta(minutes=9))
        self.assertIsNone(self.db.last_success_time(datetime.now() + timedelta(days=30)))

    def test_last_success_query_uses_time_index(self) -> None:
        connection = self.db._connect()
        try:
            plan = " ".join(str(row) for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT check_time FROM check_history WHERE check_time >= ? "
                "AND (error_kind IS NULL OR error_kind IN ('ok','timeout','refused')) "
                "ORDER BY check_time DESC LIMIT 1", ("2026-01-01T00:00:00",)))
        finally:
            connection.close()
        self.assertIn("idx_history_time", plan)
        self.assertNotIn("SCAN check_history", plan)

    def test_storage_errors_summary(self) -> None:
        self._login()
        self.rt._handle_result(self.targets[0], {"status": "up", "check_time": _now()}, "disk full")
        body = self.client.get("/api/local/platform-health").json()["storage_errors"]
        self.assertEqual(body["count"], 1)
        self.assertEqual((body["last"]["target"], body["last"]["error"]), ("网关", "disk full"))
        self.rt._handle_result(self.targets[0], {"status": "up", "check_time": _now()}, "")
        body = self.client.get("/api/local/platform-health").json()["storage_errors"]
        self.assertEqual(body["count"], 0)
        self.assertEqual(body["last"]["error"], "disk full")

    def test_notifier_failure_is_recorded(self) -> None:
        self._login()
        adapter = mock.Mock()
        adapter.send_markdown_detailed.return_value = DeliveryOutcome("failed", True, "发送失败")
        with mock.patch.object(self.notifier, "_active_adapters", return_value=[("企业微信", adapter)]):
            self.assertFalse(self.notifier.send_markdown("x"))
        self.assertEqual(self.notifier.failure_summary()["count_24h"], 1)
        body = self.client.get("/api/local/platform-health").json()["notifications"]
        self.assertEqual(body["count_24h"], 1)
        self.assertEqual(body["last"]["channel"], "企业微信")

    def test_notifier_exception_error_has_no_url(self) -> None:
        adapter = mock.Mock()
        adapter.send_markdown_detailed.side_effect = RuntimeError("POST https://oapi.example.com/send?access_token=SECRET failed")
        with mock.patch.object(self.notifier, "_active_adapters", return_value=[("钉钉", adapter)]):
            self.notifier.send_markdown("x")
        stored = json.dumps(self.notifier.failure_summary()["last"], ensure_ascii=False)
        self.assertNotIn("SECRET", stored)
        self.assertNotIn("https://", stored)

    def test_heartbeat_age_grows_when_loop_stalls(self) -> None:
        now = [1000.0]
        self.monitor.clock = lambda: now[0]
        self.assertIsNone(self.monitor.health()["heartbeat_at"])
        self.monitor._heartbeat = now[0]
        self.assertEqual(self.monitor.health()["heartbeat_age_s"], 0.0)
        now[0] += 42
        health = self.monitor.health()
        self.assertEqual(health["heartbeat_age_s"], 42.0)
        self.assertTrue(health["heartbeat_at"])

    def _run_loop(self, iterations: int):
        """Drive the real scheduler loop for ``iterations`` passes."""
        import threading
        stop = threading.Event()
        passes = [0]
        original = self.monitor._wake_event.wait

        def counting_wait(timeout=None):
            passes[0] += 1
            if passes[0] >= iterations:
                stop.set()
            return original(0)

        with mock.patch.object(self.monitor._wake_event, "wait", side_effect=counting_wait):
            self.monitor._run(stop)

    def test_backlog_persists_while_check_is_hung_then_clears(self) -> None:
        import threading
        self.monitor.targets = self.targets[:1]
        release = threading.Event()
        started = threading.Event()

        def hung(task_target, stop_event):
            started.set()
            release.wait(10)

        self.addCleanup(release.set)
        self.addCleanup(self.monitor._executor.shutdown, wait=False)
        with mock.patch.object(self.monitor, "_check_target", side_effect=hung):
            self._run_loop(1)
            self.assertTrue(started.wait(5))
            self.assertEqual(self.monitor.health()["in_flight"], 1)
            self.assertEqual(self.monitor.health()["due_backlog"], 0)
            # The target comes due again while its check is still running.
            self.monitor._next_run.clear()
            self._run_loop(1)
            self.assertEqual(self.monitor.health()["due_backlog"], 1)
            # Nothing is due for several passes; the backlog must not flicker away.
            self._run_loop(5)
            self.assertEqual(self.monitor.health()["due_backlog"], 1)
            release.set()
            for _ in range(100):
                if self.monitor.health()["in_flight"] == 0:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(self.monitor.health()["due_backlog"], 0)

    def test_loop_records_heartbeat(self) -> None:
        with mock.patch.object(self.monitor, "_check_target"):
            self._run_loop(1)
        self.assertIsNotNone(self.monitor.health()["heartbeat_at"])
        self.monitor._executor.shutdown(wait=True)

    def test_never_checked_target_is_not_stale(self) -> None:
        self._login()
        self._save(0, "up", "ok")
        collection = self.client.get("/api/local/platform-health").json()["collection"]
        self.assertEqual(collection["stale"], 0)
        self.assertEqual(sum(collection["by_kind"].values()), 1)

    def test_raised_error_with_configured_secret_is_redacted(self) -> None:
        adapter = mock.Mock()
        adapter.send_markdown_detailed.side_effect = RuntimeError("bad token SECRET")
        self.notifier.update_settings({"dingtalk_secret": "SECRETVALUE", "wechat_webhook": "https://h/x?key=abc"})
        adapter.send_markdown_detailed.side_effect = RuntimeError("signing SECRETVALUE failed")
        with mock.patch.object(self.notifier, "_active_adapters", return_value=[("钉钉", adapter)]):
            self.notifier.send_markdown("x")
        self.assertNotIn("SECRETVALUE", self.notifier.failure_summary()["last"]["error"])

    def test_storage_error_last_is_scrubbed_and_truncated(self) -> None:
        self.rt._handle_result(self.targets[0], {"status": "up", "check_time": _now()},
                               "write to https://h/x?key=abc failed " + "z" * 500)
        last = self.rt.storage_error_summary()["last"]["error"]
        self.assertNotIn("https://", last)
        self.assertLessEqual(len(last), 200)


if __name__ == "__main__":
    unittest.main()
