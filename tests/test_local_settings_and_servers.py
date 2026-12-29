import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient

from tests._local_session import login


class LocalSettingsAndServersTests(unittest.TestCase):
    def test_settings_mask_preservation_c1_guard_channel_test_and_topology_save(self) -> None:
        # Review Focus #1: 未修改的掩码占位符不覆盖真实密钥；补齐渠道测试与拓扑坐标保存接口测试
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager
        from app.web.routers.settings_system import MASK_PLACEHOLDER

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            notifier = mock.Mock()
            notifier.send_test_channel.return_value = (True, "ok")
            settings = {**DEFAULT_SETTINGS, "wechat_webhook": "https://qyapi.weixin.qq.com/real-secret"}
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[]),
                alert_engine=mock.Mock(settings=settings), notifier=notifier,
                event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=settings, tray=None,
            )
            auth = LocalAuthManager(expected_port=19200)
            app = create_local_app(rt, auth, on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            client = TestClient(app, base_url="http://127.0.0.1:19200", client=("127.0.0.1", 50000))
            login(client, auth)
            hdrs = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19200"}

            got = client.get("/api/local/settings").json()
            self.assertEqual(got["wechat_webhook"], MASK_PLACEHOLDER)

            # C1: 0.0.0.0 无密码必须返回 400
            bad = client.put("/api/local/settings", json={**got, "web_dashboard_enabled": True, "web_dashboard_host": "0.0.0.0", "web_dashboard_password": ""}, headers=hdrs)
            self.assertEqual(bad.status_code, 400)

            # 原样回传 MASK_PLACEHOLDER 保存其他字段时，真实 Webhook 不丢失
            ok = client.put("/api/local/settings", json={**got, "ping_count": 4}, headers=hdrs)
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(rt.get_state_snapshot()["settings"]["wechat_webhook"], "https://qyapi.weixin.qq.com/real-secret")
            self.assertEqual(rt.get_state_snapshot()["settings"]["ping_count"], 4)

            # 保存拓扑坐标
            topo_res = client.put("/api/local/topology/layout", json={"CoreSW": {"x": 120.0, "y": 80.0}}, headers=hdrs)
            self.assertEqual(topo_res.status_code, 200)
            self.assertEqual(cfg.load_topology_layout()["CoreSW"]["x"], 120.0)


class SettingsSystemRouteTests(unittest.TestCase):
    PORT = 19210

    def setUp(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg = ConfigManager(self.tmp)
        self.cfg.ensure_files()
        self.settings = {**DEFAULT_SETTINGS, "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=tok",
                         "dingtalk_secret": "SECdd", "web_dashboard_password": "2468"}
        self.saved_hook = mock.Mock()
        self.rt = MonitorRuntime(
            config=self.cfg, database=MonitorDatabase(self.tmp / "m.db"),
            monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[]),
            alert_engine=mock.Mock(), notifier=mock.Mock(), event_queue=queue.Queue(), logger=mock.Mock(),
            targets=[{"name": "SRV", "address": "10.0.0.8", "check_type": "ping"},
                     {"name": "Web", "address": "https://intra.example.test/a", "check_type": "http"}],
            settings=dict(self.settings), tray=None, on_settings_saved=self.saved_hook,
        )
        auth = LocalAuthManager(expected_port=self.PORT)
        self.app = create_local_app(self.rt, auth, on_show_window=lambda: None)
        auth.issue_bootstrap_file(self.tmp)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        login(self.client, auth)
        self.hdrs = {"X-NM-Requested-With": "1", "Origin": f"http://127.0.0.1:{self.PORT}"}

    def put(self, **changes):
        got = self.client.get("/api/local/settings").json()
        return self.client.put("/api/local/settings", json={**got, **changes}, headers=self.hdrs)

    def test_every_secret_is_masked_and_survives_a_round_trip(self) -> None:
        from app.web.routers.settings_system import MASK_PLACEHOLDER

        got = self.client.get("/api/local/settings").json()
        for key in ("dingtalk_webhook", "dingtalk_secret", "web_dashboard_password"):
            self.assertEqual(got[key], MASK_PLACEHOLDER, key)
        self.assertEqual(self.put().status_code, 200)
        saved = self.rt.get_state_snapshot()["settings"]
        self.assertEqual(saved["dingtalk_secret"], "SECdd")
        self.assertEqual(self.cfg.load_settings()["dingtalk_secret"], "SECdd")
        self.saved_hook.assert_called()

    def test_a_typed_secret_replaces_and_an_empty_one_clears(self) -> None:
        self.assertEqual(self.put(dingtalk_secret="SECnew", feishu_secret="").status_code, 200)
        saved = self.rt.get_state_snapshot()["settings"]
        self.assertEqual((saved["dingtalk_secret"], saved["feishu_secret"]), ("SECnew", ""))

    def test_out_of_range_values_are_refused_and_nothing_is_saved(self) -> None:
        for change in ({"ping_count": 11}, {"ping_timeout_ms": 50}, {"history_retention_days": 0},
                       {"snmp_cpu_threshold": 101}, {"snmp_temp_threshold": 151}, {"daily_report_time": "25:00"},
                       {"web_dashboard_port": 70000}, {"ping_count": "many"}, {"cooldown_minutes": -1},
                       {"custom_webhook_enabled": True, "custom_webhook_headers": "not a header"}):
            res = self.put(**change)
            self.assertEqual(res.status_code, 400, change)
            self.assertTrue(res.json()["detail"])
        self.assertEqual(self.rt.get_state_snapshot()["settings"]["ping_count"], self.settings["ping_count"])

    def test_unknown_keys_are_ignored(self) -> None:
        self.assertEqual(self.put(evil_flag=True).status_code, 200)
        self.assertNotIn("evil_flag", self.rt.get_state_snapshot()["settings"])

    def test_exposed_lan_dashboard_keeps_its_saved_password(self) -> None:
        res = self.put(web_dashboard_enabled=True, web_dashboard_host="0.0.0.0")
        self.assertEqual(res.status_code, 200)

    def test_autostart_toggle_calls_set_autostart_and_reports_a_failure(self) -> None:
        with mock.patch("app.web.routers.settings_system.set_autostart", return_value=(False, "无权限")) as auto:
            res = self.put(autostart_enabled=True)
        self.assertEqual(res.status_code, 200)
        auto.assert_called_once_with(True)
        self.assertIn("无权限", res.json()["warnings"])

    def test_channel_test_uses_saved_secrets_behind_masks(self) -> None:
        got = self.client.get("/api/local/settings").json()
        with mock.patch("app.web.routers.settings_system.test_single_channel", return_value=(True, "已发送")) as send:
            res = self.client.post("/api/local/settings/test-channel", json={"channel": "dingtalk", "settings": got}, headers=self.hdrs)
        self.assertEqual(res.json(), {"ok": True, "message": "已发送"})
        draft = send.call_args.args[1]
        self.assertEqual(draft["dingtalk_secret"], "SECdd")
        bad = self.client.post("/api/local/settings/test-channel", json={"channel": "sms", "settings": got}, headers=self.hdrs)
        self.assertEqual(bad.status_code, 400)

    def test_topology_layout_rejects_non_numeric_positions(self) -> None:
        bad = self.client.put("/api/local/topology/layout", json={"A": {"x": "left", "y": 1}}, headers=self.hdrs)
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.put("/api/local/topology/layout", json=[1], headers=self.hdrs).status_code, 400)

    def test_launch_client_resolves_targets_and_refuses_unsafe_input(self) -> None:
        with mock.patch("app.web.routers.settings_system.client_launcher") as launcher:
            launcher.launch_ssh.return_value = (True, "ok")
            launcher.open_url.return_value = (True, "ok")
            r1 = self.client.post("/api/local/system/launch-client", json={"kind": "ssh", "target_key": "SRV|10.0.0.8|ping"}, headers=self.hdrs)
            r2 = self.client.post("/api/local/system/launch-client", json={"kind": "browser", "target_key": "Web|https://intra.example.test/a|http"}, headers=self.hdrs)
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        launcher.launch_ssh.assert_called_once_with("10.0.0.8")
        launcher.open_url.assert_called_once_with("https://intra.example.test/a")
        for body in ({"kind": "telnet", "target_key": "SRV|10.0.0.8|ping"}, {"kind": "ssh", "address": "-oProxyCommand=x"},
                     {"kind": "browser", "address": "file:///etc/passwd"}, {"kind": "ssh", "target_key": "nope"}):
            self.assertIn(self.client.post("/api/local/system/launch-client", json=body, headers=self.hdrs).status_code, (400, 404), body)

    def test_open_lan_dashboard_requires_it_enabled(self) -> None:
        with mock.patch("app.web.routers.settings_system.client_launcher") as launcher:
            launcher.open_url.return_value = (True, "ok")
            self.assertEqual(self.client.post("/api/local/system/open-lan-dashboard", headers=self.hdrs).status_code, 409)
            self.put(web_dashboard_enabled=True, web_dashboard_host="0.0.0.0", web_dashboard_port=8800)
            self.assertEqual(self.client.post("/api/local/system/open-lan-dashboard", headers=self.hdrs).status_code, 200)
        launcher.open_url.assert_called_once_with("http://127.0.0.1:8800/")

    def test_quit_from_the_ui_takes_the_tray_exit_path(self) -> None:
        # Deferred minor #9: without a working tray the daemon had no way to be quit from the UI.
        self.assertEqual(self.client.post("/api/local/system/quit").status_code, 403)  # CSRF guard
        self.assertTrue(self.rt.event_queue.empty())
        response = self.client.post("/api/local/system/quit", headers=self.hdrs)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rt.event_queue.get_nowait(), {"event": "tray_exit"})

    def test_create_shortcut_only_for_the_packaged_program(self) -> None:
        self.assertEqual(self.client.post("/api/local/system/create-shortcut", headers=self.hdrs).status_code, 409)
        with mock.patch("app.web.routers.settings_system.sys") as fake_sys, \
             mock.patch("app.web.routers.settings_system.create_desktop_shortcut", return_value=True) as make:
            fake_sys.frozen = True
            fake_sys.executable = "/opt/nm/NetworkMonitor"
            self.assertEqual(self.client.post("/api/local/system/create-shortcut", headers=self.hdrs).status_code, 200)
        make.assert_called_once_with(Path("/opt/nm/NetworkMonitor"))


class DualWebServerManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.servers import DualWebServerManager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = ConfigManager(Path(tmp.name))
        cfg.ensure_files()
        self.rt = MonitorRuntime(
            config=cfg, database=MonitorDatabase(Path(tmp.name) / "m.db"),
            monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None), alert_engine=mock.Mock(),
            notifier=mock.Mock(), event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=dict(DEFAULT_SETTINGS),
        )
        self.mgr = DualWebServerManager(self.rt, on_show_window=lambda: None, logger=mock.Mock())
        self.addCleanup(self.mgr.stop_all)

    @staticmethod
    def free_port() -> int:
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @staticmethod
    def get(url: str) -> int:
        import httpx

        try:
            # These loopback probes need the server's own response, even on a PC with a proxy.
            return httpx.get(url, timeout=3, trust_env=False).status_code
        except httpx.HTTPError:
            return -1

    def test_loopback_lan_dashboard_refuses_a_rebound_host_name(self) -> None:
        # Deferred minor #4: bound to 127.0.0.1 without a password, a page on evil.example
        # re-resolved to 127.0.0.1 (DNS rebinding) could read the whole inventory.
        import httpx

        port = self.free_port()
        self.assertTrue(self.mgr.apply_lan_settings({"web_dashboard_enabled": True, "web_dashboard_host": "127.0.0.1",
                                                     "web_dashboard_port": port, "web_dashboard_password": ""})[0])
        url = f"http://127.0.0.1:{port}/api/targets"
        with httpx.Client(trust_env=False, timeout=3) as client:
            self.assertEqual(client.get(url, headers={"Host": f"evil.example:{port}"}).status_code, 403)
            for host in (f"127.0.0.1:{port}", f"localhost:{port}", "localhost"):
                self.assertEqual(client.get(url, headers={"Host": host}).status_code, 200, host)

    def test_local_server_binds_an_ephemeral_loopback_port_with_matching_auth(self) -> None:
        port = self.mgr.start_local()
        self.assertGreater(port, 0)
        self.assertEqual(self.mgr.auth.expected_port, port)
        self.assertEqual(self.get(f"http://127.0.0.1:{port}/api/health"), 200)
        self.assertEqual(self.get(f"http://127.0.0.1:{port}/api/local/targets"), 401)

    def test_lan_server_starts_hot_restarts_refuses_exposure_and_stops(self) -> None:
        port = self.free_port()
        base = {"web_dashboard_enabled": True, "web_dashboard_host": "127.0.0.1", "web_dashboard_port": port, "web_dashboard_password": ""}
        self.assertEqual(self.mgr.apply_lan_settings(base)[0], True)
        self.assertEqual(self.get(f"http://127.0.0.1:{port}/api/health"), 200)
        self.assertEqual(self.get(f"http://127.0.0.1:{port}/api/targets"), 200)
        first = self.mgr._lan_server
        self.mgr.apply_lan_settings(dict(base))
        self.assertIs(self.mgr._lan_server, first)  # unchanged settings: no restart
        self.mgr.apply_lan_settings({**base, "web_dashboard_password": "2468"})
        self.assertIsNot(self.mgr._lan_server, first)
        self.assertEqual(self.get(f"http://127.0.0.1:{port}/api/targets"), 401)
        ok, msg = self.mgr.apply_lan_settings({**base, "web_dashboard_host": "0.0.0.0"})
        self.assertFalse(ok)
        self.assertTrue(msg)
        self.assertEqual(self.get(f"http://127.0.0.1:{port}/api/health"), -1)
        self.assertEqual(self.mgr.lan_status()["running"], False)

    def test_lan_port_in_use_is_reported_not_raised(self) -> None:
        import socket

        with socket.socket() as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen()
            port = blocker.getsockname()[1]
            ok, msg = self.mgr.apply_lan_settings({"web_dashboard_enabled": True, "web_dashboard_host": "127.0.0.1",
                                                   "web_dashboard_port": port, "web_dashboard_password": ""})
        self.assertFalse(ok)
        self.assertIn(str(port), msg)
