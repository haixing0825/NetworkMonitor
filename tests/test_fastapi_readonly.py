import re
import unittest
from fastapi.testclient import TestClient


class FastApiReadonlyTests(unittest.TestCase):
    def _state(self) -> dict:
        target = {
            "name": "核心交换机", "address": "10.0.0.1", "check_type": "snmp",
            "snmp_community": "secret_ro", "snmp_v3_auth_key": "priv_key",
            "owner": "张工 13800000000", "location": "A01", "enabled": True,
        }
        return {
            "targets": [target],
            "settings": {"wechat_webhook": "https://qyapi.weixin.qq.com/secret"},
            "snapshot": {
                "status_counts": {"total": 1, "up": 1, "down": 0, "unknown": 0},
                "targets": [{"key": "核心交换机|10.0.0.1|snmp", "status": "up", "latency": 1.5}],
                "exceptions": [], "trends": [], "hourly_history": {"hours": [], "buckets": []},
                "today_inspection": {"status": "not_started", "total": 0},
            },
            "topology_positions": {},
            "monitoring_running": True,
            "database": None,
        }

    def test_lan_readonly_enforces_pin_lockout_strips_owner_and_exposes_no_write_routes(self) -> None:
        from app.web.readonly_app import create_readonly_app

        client = TestClient(create_readonly_app(self._state, password="2468"), client=("192.168.1.25", 51000))
        self.assertEqual(client.get("/api/targets").status_code, 401)
        for _ in range(5):
            client.post("/login", data={"password": "wrong"})
        self.assertEqual(client.post("/login", data={"password": "2468"}).status_code, 429)

        client2 = TestClient(create_readonly_app(self._state, password="2468"), client=("192.168.1.26", 51001))
        login_res = client2.post("/login", data={"password": "2468"}, follow_redirects=False)
        self.assertIn(login_res.status_code, (302, 303))
        self.assertIn("HttpOnly", login_res.headers.get("set-cookie", ""))
        rows = client2.get("/api/targets").json()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("snmp_community", rows[0])
        self.assertNotIn("owner", rows[0])
        self.assertIn(client2.post("/api/local/targets", json={"name": "x"}).status_code, (404, 405))


class ReadonlyAppDetailTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.static = Path(tmp.name) / "web_static"
        (self.static / "assets").mkdir(parents=True)
        (self.static / "index.html").write_text(
            '<html><head><script type="module" src="/assets/app.js"></script>'
            '<link rel="stylesheet" href="/assets/app.css"></head><body></body></html>', encoding="utf-8")
        (self.static / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
        (Path(tmp.name) / "secret.txt").write_text("nope", encoding="utf-8")

    def _client(self, password: str = "2468"):
        from app.web.readonly_app import create_readonly_app

        state = FastApiReadonlyTests._state(None)  # type: ignore[arg-type]
        return TestClient(create_readonly_app(lambda: state, password=password, static_dir=self.static),
                          client=("192.168.1.30", 52000))

    def test_health_needs_no_login_but_data_and_assets_do(self) -> None:
        client = self._client()
        self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertEqual(client.get("/api/overview").status_code, 401)
        self.assertEqual(client.get("/assets/app.js").status_code, 401)
        self.assertEqual(client.get("/", follow_redirects=False).status_code, 303)

    def test_built_spa_is_served_in_readonly_mode_with_nonce_and_self_assets_allowed(self) -> None:
        client = self._client(password="")
        res = client.get("/")
        csp = res.headers["content-security-policy"]
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        self.assertIn(f'<script nonce="{nonce}" type="module"', res.text)
        self.assertIn("window.__NM_MODE__='readonly'", res.text)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertEqual(client.get("/assets/app.js").text, "console.log(1)")

    def test_asset_route_cannot_escape_static_dir(self) -> None:
        client = self._client(password="")
        self.assertEqual(client.get("/assets/..%2F..%2Fsecret.txt").status_code, 404)
        self.assertEqual(client.get("/assets/../../secret.txt").status_code, 404)

    def test_loopback_binding_only_answers_loopback_host_names(self) -> None:
        from app.web.readonly_app import create_readonly_app

        state = FastApiReadonlyTests._state(None)  # type: ignore[arg-type]
        app = create_readonly_app(lambda: state, password="", static_dir=self.static, bind_host="127.0.0.1")
        for base, expected in (("http://evil.example:8765", 403), ("http://127.0.0.1:8765", 200),
                               ("http://localhost:8765", 200), ("http://[::1]:8765", 200)):
            client = TestClient(app, base_url=base, client=("127.0.0.1", 52001))
            self.assertEqual(client.get("/api/health").status_code, expected, base)
        # Bound to a LAN address the Host is whatever name the LAN uses; the password guards it.
        lan = create_readonly_app(lambda: state, password="2468", static_dir=self.static, bind_host="0.0.0.0")
        self.assertEqual(TestClient(lan, base_url="http://monitor.corp:8765").get("/api/health").status_code, 200)

    def test_logout_revokes_the_session(self) -> None:
        client = self._client()
        client.post("/login", data={"password": "2468"})
        self.assertEqual(client.get("/api/overview").status_code, 200)
        client.post("/logout")
        self.assertEqual(client.get("/api/overview").status_code, 401)

    def test_oversized_login_body_is_rejected(self) -> None:
        client = self._client()
        self.assertEqual(client.post("/login", data={"password": "x" * 5000}).status_code, 400)

    def test_topology_nodes_carry_no_contact_details(self) -> None:
        client = self._client(password="")
        nodes = client.get("/api/topology").json()["nodes"]
        self.assertTrue(nodes)
        for node in nodes:
            self.assertNotIn("owner", node)

    def test_chunked_login_body_without_content_length_is_still_capped(self) -> None:
        client = self._client()
        body = iter([b"password=", b"x" * 5000])
        res = client.post("/login", content=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(res.status_code, 400)


class ReadonlyRowsDerivedStateTests(unittest.TestCase):
    def test_lan_rows_carry_root_cause_and_warnings_like_the_local_rows(self) -> None:
        from app.web.readonly_app import create_readonly_app

        targets = [
            {"name": "汇聚", "address": "10.0.3.1", "check_type": "ping", "enabled": True},
            {"name": "接入", "address": "10.0.3.9", "check_type": "ping", "parent": "汇聚", "enabled": True},
            {"name": "OA", "address": "https://oa", "check_type": "http", "enabled": True},
        ]
        state = {
            "targets": targets, "settings": {"slow_warning_threshold_ms": 100}, "topology_positions": {},
            "monitoring_running": True, "database": None,
            "snapshot": {"targets": [
                {"key": "汇聚|10.0.3.1|ping", "status": "down", "stale": False},
                {"key": "接入|10.0.3.9|ping", "status": "down", "stale": False},
                {"key": "OA|https://oa|http", "status": "up", "latency": 900.0, "stale": False},
            ]},
        }
        client = TestClient(create_readonly_app(lambda: state, password=""), client=("192.168.1.30", 52000))
        rows = {r["name"]: r for r in client.get("/api/targets").json()}
        self.assertEqual(rows["接入"]["down_ancestor"], "汇聚")
        self.assertIsNone(rows["汇聚"]["down_ancestor"])
        self.assertTrue(any("响应缓慢" in w for w in rows["OA"]["warnings"]))
        self.assertEqual(rows["汇聚"]["warnings"], [])

    def test_lan_overview_carries_24h_trends_and_pause_time_for_the_wall(self) -> None:
        from app.web.readonly_app import create_readonly_app

        state = FastApiReadonlyTests._state(None)  # type: ignore[arg-type]
        state["snapshot"]["trends"] = [{"key": "核心交换机|10.0.0.1|snmp", "name": "核心交换机", "up": 9, "total": 10}]
        state["paused"], state["paused_at"] = True, "2026-12-09T18:15:00"
        client = TestClient(create_readonly_app(lambda: state, password=""), client=("192.168.1.30", 52000))
        body = client.get("/api/overview").json()
        self.assertEqual(body["trends"][0]["total"], 10)
        self.assertIn("hours", body["hourly_history"])
        self.assertEqual(body["paused_at"], "2026-12-09T18:15:00")

    def test_runtime_lan_state_reports_pause_so_the_lan_wall_can_dim(self) -> None:
        import tempfile
        from datetime import datetime
        from pathlib import Path

        from app.window_gate import _gate_runtime

        with tempfile.TemporaryDirectory() as tmp:
            rt = _gate_runtime(Path(tmp))
            rt.monitor.is_paused = True
            rt.monitor.paused_at = datetime(2026, 12, 9, 18, 15)
            state = rt.build_legacy_web_state()
        self.assertTrue(state["paused"])
        self.assertEqual(state["paused_at"], "2026-12-09T18:15:00")
