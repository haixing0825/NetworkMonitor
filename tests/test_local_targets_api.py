import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient

from tests._local_session import login


class LocalTargetsApiTests(unittest.TestCase):
    def test_target_crud_duplicate_maintenance_mute_and_critical_ports(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[]),
                alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=dict(DEFAULT_SETTINGS), tray=None,
            )
            auth = LocalAuthManager(expected_port=19100)
            app = create_local_app(rt, auth, on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            client = TestClient(app, base_url="http://127.0.0.1:19100", client=("127.0.0.1", 50000))
            login(client, auth)
            hdrs = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19100"}

            # 新建目标
            r1 = client.post("/api/local/targets", json={"name": "接入SW", "address": "10.0.3.1", "check_type": "snmp"}, headers=hdrs)
            self.assertEqual(r1.status_code, 200)
            key = "接入SW|10.0.3.1|snmp"

            # 复制目标
            r_dup = client.post(f"/api/local/targets/{key}/duplicate", headers=hdrs)
            self.assertEqual(r_dup.status_code, 200)
            self.assertEqual(len(rt.get_state_snapshot()["targets"]), 2)

            # 维护时段静默
            r_mute = client.post(f"/api/local/targets/{key}/mute", json={"until_iso": "2099-01-01T00:00:00"}, headers=hdrs)
            self.assertEqual(r_mute.status_code, 200)

            # 更新关键端口与运维备注
            r_meta = client.patch(f"/api/local/targets/{key}/quick-meta", json={"snmp_critical_ports": "1,24", "notes": "上联核心"}, headers=hdrs)
            self.assertEqual(r_meta.status_code, 200)
            saved = next(t for t in rt.get_state_snapshot()["targets"] if t["name"] == "接入SW")
            self.assertEqual(saved["snmp_critical_ports"], "1,24")
            self.assertEqual(saved["notes"], "上联核心")


class LocalApiHarness(unittest.TestCase):
    PORT = 19110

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
        self.db = MonitorDatabase(self.tmp / "data" / "monitor.db")
        self.targets = [
            {"name": "核心SW", "address": "10.0.0.1", "check_type": "snmp", "snmp_community": "s3cret",
             "snmp_v3_auth_key": "authkey", "enabled": True},
            {"name": "门户", "address": "https://portal.example.test/login", "check_type": "http", "enabled": True},
        ]
        self.monitor = mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[])
        self.monitor.check_now.return_value = 2
        self.rt = MonitorRuntime(
            config=self.cfg, database=self.db, monitor=self.monitor,
            alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
            event_queue=queue.Queue(), logger=mock.Mock(), targets=[dict(t) for t in self.targets],
            settings=dict(DEFAULT_SETTINGS), tray=None,
        )
        self.shown = mock.Mock()
        self.auth = LocalAuthManager(expected_port=self.PORT)
        self.app = create_local_app(self.rt, self.auth, on_show_window=self.shown)
        self.auth.issue_bootstrap_file(self.tmp)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        login(self.client, self.auth)
        self.hdrs = {"X-NM-Requested-With": "1", "Origin": f"http://127.0.0.1:{self.PORT}"}

    def stored(self, name: str) -> dict:
        return next(t for t in self.rt.get_state_snapshot()["targets"] if t["name"] == name)


class LocalTargetsDetailTests(LocalApiHarness):
    def test_keys_with_fully_encoded_slashes_reach_their_target(self) -> None:
        # Deferred minor #6: the UI now sends "/" in a target key as %2F (so "/../" in an
        # HTTP URL cannot be normalised away); the {key:path} routes must still match it.
        from urllib.parse import quote

        key = quote("门户|https://portal.example.test/login|http", safe="")
        self.assertNotIn("/", key)
        self.assertEqual(self.client.get(f"/api/local/targets/{key}/detail?hours=6").status_code, 200)

    def test_routes_need_the_local_session(self) -> None:
        anon = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50001))
        self.assertEqual(anon.get("/api/local/targets").status_code, 401)
        self.assertEqual(anon.get("/api/local/bootstrap-state").status_code, 401)

    def test_target_reads_mask_secrets_and_a_masked_put_keeps_the_original(self) -> None:
        rows = self.client.get("/api/local/targets").json()
        core = next(r for r in rows if r["name"] == "核心SW")
        self.assertEqual(core["key"], "核心SW|10.0.0.1|snmp")
        self.assertNotIn("s3cret", str(rows))
        self.assertNotIn("authkey", str(rows))
        core["location"] = "A01"
        res = self.client.put(f"/api/local/targets/{core['key']}", json=core, headers=self.hdrs)
        self.assertEqual(res.status_code, 200, res.text)
        saved = self.stored("核心SW")
        self.assertEqual(saved["snmp_community"], "s3cret")
        self.assertEqual(saved["snmp_v3_auth_key"], "authkey")
        self.assertEqual(saved["location"], "A01")
        self.assertEqual(self.cfg.load_targets()[0]["location"], "A01")

    def test_baseline_flag_round_trips_through_create_update_duplicate_and_rows(self) -> None:
        body = {"name": "网关", "address": "192.168.1.1", "check_type": "ping", "baseline": True}
        res = self.client.post("/api/local/targets", json=body, headers=self.hdrs)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIs(self.stored("网关")["baseline"], True)
        rows = {r["name"]: r for r in self.client.get("/api/local/targets").json()}
        self.assertIs(rows["网关"]["baseline"], True)
        self.assertIs(rows["门户"]["baseline"], False)
        key = rows["网关"]["key"]
        res = self.client.post(f"/api/local/targets/{key}/duplicate", headers=self.hdrs)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIs(res.json()["target"]["baseline"], True)
        self.assertIs(self.stored("网关 - 副本")["baseline"], True)
        rows["网关"]["baseline"] = False
        res = self.client.put(f"/api/local/targets/{key}", json=rows["网关"], headers=self.hdrs)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIs(self.stored("网关")["baseline"], False)
        self.assertIs(next(t for t in self.cfg.load_targets() if t["name"] == "网关")["baseline"], False)

    def test_invalid_targets_are_refused_with_a_message(self) -> None:
        cases = [
            {"name": "", "address": "10.0.0.9", "check_type": "ping"},
            {"name": "核心SW", "address": "10.0.0.9", "check_type": "ping"},
            {"name": "x", "address": "", "check_type": "ping"},
            {"name": "x", "address": "-oProxyCommand=id", "check_type": "ping"},
            {"name": "x", "address": "10.0.0.9", "check_type": "telnet"},
            {"name": "x", "address": "10.0.0.9", "check_type": "snmp", "snmp_port": 70000},
            {"name": "x", "address": "https://a.test", "check_type": "http", "http_timeout_seconds": 99},
            {"name": "x", "address": "10.0.0.9", "check_type": "ping", "warranty_until": "明年"},
        ]
        for body in cases:
            res = self.client.post("/api/local/targets", json=body, headers=self.hdrs)
            self.assertEqual(res.status_code, 400, body)
            self.assertTrue(res.json()["detail"], body)
        self.assertEqual(len(self.rt.get_state_snapshot()["targets"]), 2)

    def test_rename_cannot_collide_and_keys_with_slashes_route(self) -> None:
        key = "门户|https://portal.example.test/login|http"
        body = {"name": "核心SW", "address": "https://portal.example.test/login", "check_type": "http"}
        self.assertEqual(self.client.put(f"/api/local/targets/{key}", json=body, headers=self.hdrs).status_code, 400)
        self.assertEqual(self.client.post(f"/api/local/targets/{key}/duplicate", headers=self.hdrs).status_code, 200)
        self.assertEqual(self.client.post(f"/api/local/targets/{key}/duplicate", headers=self.hdrs).json()["target"]["name"],
                         "门户 - 副本 2")
        self.assertEqual(self.client.delete(f"/api/local/targets/{key}", headers=self.hdrs).status_code, 200)
        names = [t["name"] for t in self.rt.get_state_snapshot()["targets"]]
        self.assertEqual(names, ["核心SW", "门户 - 副本", "门户 - 副本 2"])
        self.assertEqual(self.client.delete(f"/api/local/targets/{key}", headers=self.hdrs).status_code, 404)

    def test_mute_for_minutes_cancel_and_reject_past_or_bad_times(self) -> None:
        key = "核心SW|10.0.0.1|snmp"
        self.assertEqual(self.client.post(f"/api/local/targets/{key}/mute", json={"minutes": 30}, headers=self.hdrs).status_code, 200)
        self.assertEqual([w["ref"] for w in self.rt.get_state_snapshot()["settings"]["maintenance_windows"]], [key])
        self.assertTrue(self.client.get("/api/local/targets").json()[0]["muted"])
        self.assertEqual(self.client.post(f"/api/local/targets/{key}/mute", json={"minutes": 0}, headers=self.hdrs).status_code, 200)
        self.assertEqual(self.rt.get_state_snapshot()["settings"]["maintenance_windows"], [])
        self.assertFalse(self.client.get("/api/local/targets").json()[0]["muted"])
        for body in ({"until_iso": "2000-01-01T00:00:00"}, {"until_iso": "soon"}, {}):
            self.assertEqual(self.client.post(f"/api/local/targets/{key}/mute", json=body, headers=self.hdrs).status_code, 400, body)

    def test_quick_meta_only_touches_whitelisted_fields(self) -> None:
        key = "核心SW|10.0.0.1|snmp"
        res = self.client.patch(f"/api/local/targets/{key}/quick-meta",
                                json={"owner": "值班", "address": "10.9.9.9", "warranty_until": "2030-01-31"}, headers=self.hdrs)
        self.assertEqual(res.status_code, 200)
        saved = self.stored("核心SW")
        self.assertEqual((saved["owner"], saved["address"], saved["warranty_until"]), ("值班", "10.0.0.1", "2030-01-31"))
        bad = self.client.patch(f"/api/local/targets/{key}/quick-meta", json={"warranty_until": "x"}, headers=self.hdrs)
        self.assertEqual(bad.status_code, 400)

    def test_batch_import_reports_created_skipped_and_errors(self) -> None:
        text = "核心SW,10.0.0.1\n核心SW,10.0.0.1,snmp\n汇聚,10.0.1.1,tcp\n坏行,10.0.1.2,telnet\n10.0.2.1-2"
        res = self.client.post("/api/local/targets/batch-import", json={"text": text, "default_group": "二楼"}, headers=self.hdrs)
        body = res.json()
        self.assertEqual(res.status_code, 200)
        # The same name with another check may be that device, or not: it is taken in and marked.
        self.assertEqual(body["created"], ["核心SW (10.0.0.1)", "汇聚", "10.0.2.1", "10.0.2.2"])
        self.assertEqual((body["unclaimed"], body["skipped"]), (["核心SW (10.0.0.1)"], ["核心SW"]))
        self.assertEqual(len(body["errors"]), 1)
        self.assertEqual(self.stored("汇聚")["group"], "二楼")

    def test_test_connection_uses_stored_secret_for_a_masked_draft(self) -> None:
        rows = self.client.get("/api/local/targets").json()
        draft = next(r for r in rows if r["name"] == "核心SW")
        with mock.patch("app.web.routers.targets.probe_target_once",
                        return_value={"status": "up", "latency": 3.0, "error_msg": "", "detail": "设备名：CORE-1，运行"}) as probe:
            res = self.client.post("/api/local/targets/test-connection",
                                   json={**draft, "source_key": draft["key"]}, headers=self.hdrs)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(probe.call_args.args[0]["snmp_community"], "s3cret")
        self.assertEqual(res.json()["suggested_name"], "CORE-1")

    def test_detail_returns_history_summary_and_transitions(self) -> None:
        target = self.stored("核心SW")
        from datetime import datetime, timedelta

        now = datetime.now()
        self.db.save_result(target, {"status": "up", "latency": 2.0, "error_msg": "", "detail": "", "metrics": {"cpu": 10},
                                     "check_time": (now - timedelta(minutes=2)).isoformat(timespec="seconds")})
        self.db.save_result(target, {"status": "down", "latency": None, "error_msg": "timeout", "detail": "",
                                     "check_time": (now - timedelta(minutes=1)).isoformat(timespec="seconds")})
        res = self.client.get("/api/local/targets/核心SW|10.0.0.1|snmp/detail?hours=6")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["hours"], 6)
        self.assertEqual(body["summary"]["total"], 2)
        self.assertEqual(len(body["history"]), 2)
        self.assertEqual(body["transitions"][0]["to_status"], "down")
        self.assertNotIn("s3cret", str(body))
        self.assertEqual(self.client.get("/api/local/targets/核心SW|10.0.0.1|snmp/detail?hours=5").status_code, 400)

    def test_monitor_controls_drive_the_runtime(self) -> None:
        self.assertEqual(self.client.post("/api/local/monitor/pause", headers=self.hdrs).status_code, 200)
        self.monitor.pause.assert_called_once()
        self.assertEqual(self.client.post("/api/local/monitor/resume", headers=self.hdrs).status_code, 200)
        self.monitor.resume.assert_called_once()
        self.assertEqual(self.client.post("/api/local/monitor/check-now", headers=self.hdrs).status_code, 200)
        self.monitor.check_now.assert_called_once()
        with mock.patch.object(self.rt, "start_website_inspection", return_value=(True, "ok")) as inspect:
            res = self.client.post("/api/local/monitor/inspect-websites", json={"retry_only": True}, headers=self.hdrs)
        self.assertEqual(res.status_code, 200)
        inspect.assert_called_once_with(retry_only=True)

    def test_bootstrap_state_has_targets_overview_and_alerts(self) -> None:
        body = self.client.get("/api/local/bootstrap-state").json()
        for key in ("targets", "settings", "overview", "warranty_warnings", "active_alerts", "paused", "monitoring_running"):
            self.assertIn(key, body)
        self.assertNotIn("s3cret", str(body))

    def test_show_window_needs_the_wakeup_token_and_spawns_when_no_window_listens(self) -> None:
        anon = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50002))
        self.assertEqual(anon.post("/api/local/show-window", headers={"X-NM-Wakeup-Token": "nope"}).status_code, 403)
        self.assertEqual(anon.post("/api/local/show-window", headers={"X-NM-Wakeup-Token": self.auth.wakeup_token}).status_code, 200)
        self.shown.assert_called_once()
        lan = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("10.1.1.1", 50003))
        self.assertEqual(lan.get("/api/local/window-events", headers={"X-NM-Wakeup-Token": self.auth.wakeup_token}).status_code, 403)

    def test_window_hub_focuses_a_listening_window_instead_of_spawning(self) -> None:
        import asyncio

        hub = self.app.state.window_events

        async def run() -> list[str]:
            stream = hub.stream(heartbeat_seconds=30)
            first = asyncio.ensure_future(stream.__anext__())
            await asyncio.sleep(0.05)
            self.app.state.request_show_window()
            got = [await asyncio.wait_for(first, 5)]
            hub.broadcast("shutdown_window")
            got += [chunk async for chunk in stream]
            return got

        chunks = asyncio.run(run())
        self.assertIn("event: focus_window", chunks[0])
        self.assertIn("event: shutdown_window", chunks[-1])
        self.shown.assert_not_called()

    def test_browser_event_stream_forwards_runtime_messages_and_unsubscribes(self) -> None:
        import asyncio

        from app.web.local_app import runtime_event_stream

        async def run() -> list[str]:
            disconnected = {"flag": False}

            async def is_disconnected() -> bool:
                return disconnected["flag"]

            stream = runtime_event_stream(self.rt, is_disconnected, heartbeat_seconds=0.1)
            out = [await stream.__anext__()]  # opening comment
            self.rt.broadcast({"type": "state_changed", "reason": "config"})
            out.append(await asyncio.wait_for(stream.__anext__(), 5))
            out.append(await asyncio.wait_for(stream.__anext__(), 5))  # heartbeat
            disconnected["flag"] = True
            out += [chunk async for chunk in stream]
            return out

        chunks = asyncio.run(run())
        self.assertIn("event: state_changed", chunks[1])
        self.assertIn('"reason": "config"', chunks[1])
        self.assertIn("event: heartbeat", chunks[2])
        self.assertEqual(self.rt._subscribers, {})


class TargetRowDerivedStateTests(LocalApiHarness):
    PORT = 19111

    def _save(self, name: str, status: str, latency=None, metrics=None) -> None:
        from datetime import datetime

        target = self.stored(name)
        self.db.save_result(target, {"status": status, "latency": latency, "error_msg": "" if status == "up" else "超时",
                                     "detail": "", "metrics": metrics or {},
                                     "check_time": datetime.now().isoformat(timespec="seconds")})

    def test_rows_carry_upstream_root_cause_and_performance_warnings(self) -> None:
        targets = [dict(t) for t in self.rt.get_state_snapshot()["targets"]]
        targets[1]["parent"] = "核心SW"
        settings = dict(self.rt.get_state_snapshot()["settings"], slow_warning_threshold_ms=100)
        self.rt.save_targets_and_settings(targets, settings)
        self._save("核心SW", "down")
        self._save("门户", "down")
        rows = {r["name"]: r for r in self.client.get("/api/local/targets").json()}
        self.assertEqual(rows["门户"]["down_ancestor"], "核心SW")
        self.assertIsNone(rows["核心SW"]["down_ancestor"])

        self._save("核心SW", "up", latency=250.0, metrics={"cpu": 97})
        rows = {r["name"]: r for r in self.client.get("/api/local/targets").json()}
        self.assertIsNone(rows["门户"]["down_ancestor"])
        warnings = rows["核心SW"]["warnings"]
        self.assertTrue(any("响应缓慢" in w for w in warnings), warnings)
        self.assertTrue(any("CPU" in w for w in warnings), warnings)
        self.assertEqual(rows["门户"]["warnings"], [])


class LocalTopologyTests(LocalApiHarness):
    PORT = 19112

    def test_local_topology_graph_keeps_contact_details_and_marks_impacted_children(self) -> None:
        from datetime import datetime

        targets = [dict(t) for t in self.rt.get_state_snapshot()["targets"]]
        targets[0]["owner"] = "值班 A"
        targets[1]["parent"] = "核心SW"
        self.rt.update_targets(targets)
        for t, status in zip(self.rt.get_state_snapshot()["targets"], ("down", "down"), strict=True):
            self.db.save_result(t, {"status": status, "latency": None, "error_msg": "超时", "detail": "", "metrics": {},
                                    "check_time": datetime.now().isoformat(timespec="seconds")})
        graph = self.client.get("/api/local/topology").json()
        nodes = {n["name"]: n for n in graph["nodes"]}
        self.assertEqual(nodes["核心SW"]["owner"], "值班 A")  # local workbench is trusted
        self.assertEqual(nodes["门户"]["state"], "impacted")
        self.assertEqual(graph["edges"][0]["source"], "核心SW")
        anon = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50001))
        self.assertEqual(anon.get("/api/local/topology").status_code, 401)
