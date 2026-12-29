"""V4.4 Q4-B: no login, note or incident review reaches a screen, a message or a file that is shown to others.

Every secret is a random canary. One canary in one answer is a failure, whatever field it is in.
"""
import contextlib
import csv
import io
import json
import logging
import queue
import secrets
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import requests
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.core.maintenance import Window, window_to_dict
from app.core.target_schema import extract_host, validate_target
from app.utils.address import AddressError, format_host_port, has_login, login_parts, parse_address, strip_login
from app.utils.config import DEFAULT_SETTINGS, ConfigManager, export_config_bundle
from app.utils.database import MonitorDatabase
from app.utils.redaction import redact_text, safe_address, without_login
from tests._local_session import login


def canary(kind: str) -> str:
    return f"{kind}{secrets.token_hex(6)}"


class AddressParserTests(unittest.TestCase):
    def test_parts_of_an_address(self) -> None:
        for text, scheme, host, port, path in (
            ("192.0.2.1", "", "192.0.2.1", None, ""), ("192.0.2.1:8443", "", "192.0.2.1", 8443, ""),
            ("2001:db8::1", "", "2001:db8::1", None, ""), ("[2001:db8::1]:8443", "", "2001:db8::1", 8443, ""),
            ("https://[2001:db8::1]:8443/a?b=c", "https", "2001:db8::1", 8443, "/a?b=c"),
            ("http://portal.example.test", "http", "portal.example.test", None, ""),
            ("http://192.0.2.1:8080/x@y", "http", "192.0.2.1", 8080, "/x@y"),
        ):
            with self.subTest(text=text):
                got = parse_address(text)
                self.assertEqual((got.scheme, got.host, got.port, got.path), (scheme, host, port, path))

    def test_an_error_never_repeats_the_address(self) -> None:
        for text in ("http://h:99999/", "http://h:0/", "http://h:abc/", "http://h:/", "http://[2001:db8::1", "http://[nope]/", "[2001:db8::1]x"):
            with self.subTest(text=text), self.assertRaises(AddressError) as caught:
                parse_address(text)
            self.assertNotIn(text, str(caught.exception))

    def test_host_and_port_can_be_put_together_again(self) -> None:
        self.assertEqual(format_host_port("2001:db8::1", 22), "[2001:db8::1]:22")
        self.assertEqual(format_host_port("192.0.2.1", None), "192.0.2.1")

    def test_imports_and_forms_split_ipv6_and_port_the_same_way(self) -> None:
        from app.core.import_conflicts import host_of

        for address in ("[2001:db8::1]:8443", "https://[2001:db8::1]:8443/x", "2001:db8::1"):
            self.assertEqual((host_of({"address": address}), extract_host(address)), ("2001:db8::1",) * 2)


class LoginInTextTests(unittest.TestCase):
    def test_passwords_that_break_the_address(self) -> None:
        for middle in ("/", "#", "?", ":", "@", "/#", "#/", "%2F", "@/:", "!$&"):
            user, left, right = canary("u"), canary("p"), canary("q")
            for host in ("192.0.2.7", "192.0.2.7:8443", "[2001:db8::7]:8443", "h.example.test"):
                address = f"http://{user}:{left}{middle}{right}@{host}/x"
                for text in (address, f"GET {address} failed", f"web|{address}|http", f"{address} (down)", json.dumps({"a": [address]})):
                    if middle == "@/:":  # a complete address up to the first @: what follows cannot be told from a path
                        continue
                    with self.subTest(text=text):
                        shown = without_login(text)
                        self.assertNotIn(user, shown)
                        self.assertNotIn(left, shown)
                        self.assertNotIn(right, shown)
                        self.assertIn(host, shown)
                self.assertTrue(has_login(address))

    def test_a_whole_address_may_have_spaces_in_its_password(self) -> None:
        self.assertEqual(safe_address("http://u:p q/r@192.0.2.1/x"), "http://***@192.0.2.1/x")
        self.assertEqual(strip_login("http://u:p q/r@192.0.2.1/x"), "http://192.0.2.1/x")
        self.assertEqual(safe_address("root@192.0.2.1"), "***@192.0.2.1")

    def test_a_password_with_a_space_in_any_text(self) -> None:
        for text in ("故障：http://admin:Se cret@192.0.2.1/x、网页", "bad http://admin:Se/x cret#1@192.0.2.1/x"):
            shown = without_login(text)
            for piece in ("admin", "Se", "cret"):
                self.assertNotIn(piece, shown)
            self.assertIn("192.0.2.1/x", shown)
        self.assertEqual(without_login("打开 http://192.0.2.1:8080, 联系 a@b.example"), "打开 http://192.0.2.1:8080, 联系 a@b.example")

    def test_long_texts_take_no_longer_than_they_are_long(self) -> None:
        for part in ("(a:/", "(a:", "a:/@", "(", ":/", "http://a:b", "://", "a:b/c@", "|a:", " x:y/"):
            text = part * (200_000 // len(part))
            began = time.perf_counter()
            without_login(text)
            without_login(text + "@")
            self.assertLess(time.perf_counter() - began, 2.0, part)

    def test_what_is_no_login_stays(self) -> None:
        for text in ("http://h:80/a@b", "https://h/x?m=a@b.c", "10:30 联系 a@b.example", "SW1|192.0.2.1:80|tcp", "[2001:db8::1]:443", ""):
            self.assertEqual(without_login(text), text)
            self.assertFalse(has_login(text) if " " not in text else False)

    def test_pieces_of_a_password_in_the_message_of_a_library(self) -> None:
        address = "http://admin:Se/cret#77@192.0.2.1/"
        self.assertIn("Se/cret#77", login_parts(address))
        shown = redact_text("Failed to parse: 'admin:Se', label cret#77 empty, retry Se/cret#77", address)
        for piece in ("admin", "cret", "Se/"):
            self.assertNotIn(piece, shown)


class NewTargetTests(unittest.TestCase):
    def test_logins_and_bad_ports_are_refused_without_repeating_them(self) -> None:
        secret = canary("pw")
        for address in (f"http://admin:{secret}@192.0.2.1/", f"http://admin:{secret}/x@192.0.2.1/", f"http://admin:{secret}#x@192.0.2.1/",
                        f"https://{secret}@192.0.2.1/", f"http://admin:{secret}@[2001:db8::1]:8443/", f"admin:{secret}@192.0.2.1",
                        "http://192.0.2.1:99999/", "http://192.0.2.1:0/", "http://192.0.2.1:abc/", "http://[2001:db8::1/", "192.0.2.1:70000"):
            with self.subTest(address=address), self.assertRaises(ValueError) as caught:
                validate_target({"name": "n", "address": address, "check_type": "http"})
            self.assertNotIn(secret, str(caught.exception))
            self.assertNotIn("192.0.2.1", str(caught.exception))

    def test_an_old_target_can_be_saved_as_long_as_its_address_is_not_touched(self) -> None:
        old = {"name": "n", "address": "http://admin:pw@192.0.2.1/", "check_type": "http"}
        self.assertEqual(validate_target({**old, "interval": 30}, unchanged_address=old["address"])["address"], old["address"])
        with self.assertRaises(ValueError):
            validate_target({**old, "address": "http://admin:pw@192.0.2.2/"}, unchanged_address=old["address"])


class CanaryHarness(unittest.TestCase):
    """A database with two old targets with logins, an incident with a review, notes, an owner and a maintenance."""
    PORT = 19440

    def setUp(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.user, self.password, self.odd, self.note, self.review, self.owner = (canary(k) for k in ("usr", "pwd", "odd", "note", "rev", "own"))
        self.logins = (self.user, self.password, self.odd)
        self.private = (*self.logins, self.note, self.review, self.owner)
        cfg = ConfigManager(self.tmp)
        cfg.ensure_files()
        self.db = MonitorDatabase(self.tmp / "data" / "monitor.db")
        plain = f"http://{self.user}:{self.password}@192.0.2.10:8080/login"
        broken = f"https://{self.user}:{self.odd}/{self.password}#x@[2001:db8::10]:8443/"
        soon = (datetime.now() + timedelta(days=5)).date().isoformat()
        targets = [
            {"name": "核心", "address": "192.0.2.1", "check_type": "ping", "notes": f"上联口：GE0/0/1 -> 出口:GE0/0/2 {self.note}", "enabled": True},
            {"name": "网页", "address": plain, "check_type": "http", "parent": "核心", "owner": self.owner, "enabled": True,
             "notes": f"上联口：GE0/0/24 {self.note}", "warranty_until": soon, "asset_tag": "A-1", "location": "机房 1"},
            {"name": broken, "address": broken, "check_type": "http", "parent": "核心", "owner": self.owner,
             "notes": f"上联口：{self.note}", "enabled": True},
        ]
        settings = {**DEFAULT_SETTINGS, "warranty_warn_days": 30, "wechat_webhook": "https://example.test/hook"}
        self.monitor = mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[], last_inspection_run_id=None)
        self.monitor.health.return_value = {}
        self.alerts = mock.Mock(settings=settings)
        self.alerts.platform_events.open_events.return_value = []
        self.notifier = mock.Mock()
        self.notifier.failure_summary.return_value = {}
        self.rt = MonitorRuntime(
            config=cfg, database=self.db, monitor=self.monitor, alert_engine=self.alerts, notifier=self.notifier,
            event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=settings, tray=mock.Mock())
        self.rt.update_targets(targets)
        self.targets = self.rt.get_state_snapshot()["targets"]
        now = datetime.now().replace(microsecond=0)
        self.started = {}
        for target in self.targets[1:]:
            for minutes, status in ((50, "up"), (40, "down"), (1, "down")):
                at = (now - timedelta(minutes=minutes)).isoformat()
                self.db.save_result(target, {
                    "status": status, "latency": None, "check_time": at, "detail": f"GET {target['address']}",
                    "error_msg": f"Failed to parse: {target['address']} near '{self.piece(target)}'" if status == "down" else ""})
                if minutes == 40:
                    self.started[target["name"]] = at
        self.key = MonitorDatabase.target_key(self.targets[1])
        self.incident = f"{self.key}|{self.started['网页']}"
        self.db.save_incident_note(self.incident, self.review)
        utc = datetime.now(timezone.utc).replace(microsecond=0)
        window = Window("w1", "target", self.key, utc - timedelta(minutes=5), utc + timedelta(hours=1), note=self.note)
        self.rt.update_settings({**self.rt.get_state_snapshot()["settings"], "maintenance_windows": [window_to_dict(window)]})
        self.db.open_platform_event(mock.Mock(rule_key=f"x|{self.key}", title=f"多项检查异常：{broken}", affected=(broken, "网页")), now.isoformat())
        auth = LocalAuthManager(expected_port=self.PORT)
        self.app = create_local_app(self.rt, auth, on_show_window=lambda: None)
        auth.issue_bootstrap_file(self.tmp)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        login(self.client, auth)
        self.hdrs = {"X-NM-Requested-With": "1", "Origin": f"http://127.0.0.1:{self.PORT}"}

    def piece(self, target: dict) -> str:
        """What urllib3 repeats of an address: the part that it took for the host and port."""
        return target["address"].split("://", 1)[1].split("/")[0].split("@")[0]

    def assertClean(self, text: str, words=None, where: str = "") -> None:
        found = [word[:3] for word in (words or self.private) if word in text or word in json.dumps(text)]
        self.assertEqual(found, [], where or text[:300])


class ReadOnlyScreenTests(CanaryHarness):
    def setUp(self) -> None:
        super().setUp()
        from app.web.readonly_app import create_readonly_app

        self.static = self.tmp / "web_static"
        (self.static / "assets").mkdir(parents=True)
        (self.static / "assets" / "app.js").write_text("1", encoding="utf-8")
        self.readonly = create_readonly_app(self.rt.build_legacy_web_state, password="", static_dir=self.static)
        self.lan = TestClient(self.readonly, client=("192.0.2.200", 40000))

    def test_the_route_table_is_exactly_this(self) -> None:
        table = sorted((method, route.path) for route in self.readonly.routes if isinstance(route, APIRoute) for method in route.methods)
        self.assertEqual(table, [
            ("GET", "/"), ("GET", "/api/health"), ("GET", "/api/incidents"), ("GET", "/api/overview"), ("GET", "/api/platform-events"),
            ("GET", "/api/targets"), ("GET", "/api/topology"), ("GET", "/assets/{relative:path}"), ("GET", "/login"),
            ("POST", "/login"), ("POST", "/logout")])
        self.assertTrue(all(isinstance(route, APIRoute) for route in self.readonly.routes))

    def test_no_canary_on_any_get_route(self) -> None:
        for route in self.readonly.routes:
            if "GET" not in route.methods:
                continue
            response = self.lan.get(route.path.replace("{relative:path}", "app.js"))
            self.assertEqual(response.status_code, 200, route.path)
            self.assertClean(response.text + json.dumps(dict(response.headers)), where=route.path)

    def test_the_fields_of_an_incident_are_a_fixed_list(self) -> None:
        body = self.lan.get("/api/incidents").json()
        self.assertEqual(body["total_incidents"], 2)
        for incident in body["incidents"]:
            self.assertEqual(set(incident), {"key", "name", "address", "check_type", "started_at", "recovered_at", "duration_minutes", "error_msg"})

    def test_rows_go_by_check_id_and_still_show_their_maintenance(self) -> None:
        rows = self.lan.get("/api/targets").json()
        self.assertEqual([row["key"] for row in rows], [target["check_id"] for target in self.targets])
        self.assertEqual([row["muted"] for row in rows], [False, True, False])
        self.assertEqual(rows[1]["address"], "http://***@192.0.2.10:8080/login")
        self.assertEqual([row["status"] for row in rows[1:]], ["down", "down"])
        overview = self.lan.get("/api/overview").json()
        keys = {row["key"] for row in rows}
        self.assertTrue(overview["trends"])
        self.assertLessEqual({trend["key"] for trend in overview["trends"]}, keys)
        self.assertLessEqual({bucket["key"] for bucket in overview["hourly_history"]["buckets"]}, keys)

    def test_a_target_without_an_id_gets_a_key_that_says_nothing(self) -> None:
        from app.core.public_view import PublicView

        target = {"name": "n", "address": "http://u:p@h/", "check_type": "http"}
        one = PublicView([target]).key("n|http://u:p@h/|http")
        self.assertRegex(one, r"^k[0-9a-f]{24}$")
        self.assertEqual(one, PublicView([target]).key("n|http://u:p@h/|http"))

    def test_a_password_alone_is_hidden_in_texts_about_others(self) -> None:
        from app.core.public_view import PublicView

        view = PublicView([
            {"name": "甲", "address": "http://admin:S3cr@192.0.2.1/", "check_type": "http"},
            {"name": "乙", "address": "http://root:S3cret%23Long@192.0.2.2/", "check_type": "http"},
            {"name": "丙", "address": "http://ops:abc@192.0.2.3/", "check_type": "http"},
            {"name": "丁", "address": "192.0.2.4", "check_type": "ping"}])
        event, = view.platform_events([{"title": "登录失败 S3cr，另试 S3cret#Long 与 S3cret%23Long", "affected": ["丁"], "opened_at": "2030-01-01T00:00:00", "closed_at": None}])
        self.assertEqual(event["title"], "登录失败 ***，另试 *** 与 ***")  # the longest first: no rest of it stays
        shown, = view.rows([{"key": "x", "name": "丁", "address": "192.0.2.4", "error_msg": "S3cr rejected", "detail": {"tried": ["S3cret#Long"]}}])
        self.assertEqual((shown["error_msg"], shown["detail"]), ("*** rejected", {"tried": ["***"]}))
        self.assertEqual(view.text("abcdef, admin and root"), "abcdef, admin and root")  # too short, and names of users

    def test_a_password_that_is_an_everyday_word_does_not_spoil_the_screen(self) -> None:
        from app.core.public_view import PublicView

        rows = [{"key": "x", "name": "丁", "address": "192.0.2.4", "check_type": "ping", "status": "down", "device_role": "switch", "check_time": "2030-01-01T00:00:00",
                 "warranty_until": "2030-01-01", "error_kind": "timeout"}]
        for word in ("down", "ping", "2030", "switch", "timeout"):
            view = PublicView([{"name": "甲", "address": f"http://admin:{word}@192.0.2.1/", "check_type": "http"}])
            self.assertEqual([{**row, "key": "x"} for row in view.rows(rows)], rows, word)
            self.assertEqual(view.text(f"tried {word}"), "tried ***")

    def test_only_ports_are_left_of_the_uplink_notes(self) -> None:
        graph = self.lan.get("/api/topology").json()
        self.assertEqual(len(graph["edges"]), 2)
        self.assertEqual(sorted(edge["label"] for edge in graph["edges"]), ["", "GE0/0/24"])
        self.assertEqual({edge["target"] for edge in graph["edges"]} | {edge["source"] for edge in graph["edges"]}, {n["name"] for n in graph["nodes"]})

    def test_the_old_dashboard_server_shows_no_more(self) -> None:
        from app.core.web_server import ReadOnlyWebDashboardServer

        server = ReadOnlyWebDashboardServer(get_state=self.rt.build_legacy_web_state, logger=logging.getLogger("test-v44"))
        self.assertTrue(server.start("127.0.0.1", 0)[0])
        self.addCleanup(server.stop)
        for path in ("/", "/api/overview", "/api/targets", "/api/topology", "/api/incidents"):
            text = requests.get(f"http://127.0.0.1:{server.port}{path}", timeout=5).text
            self.assertClean(text, where=path)
            self.assertNotIn("resolution", text)


class LocalOutputTests(CanaryHarness):
    def get(self, path: str):
        response = self.client.get(f"/api/local{path}")
        self.assertEqual(response.status_code, 200, path)
        return response

    def test_reports_and_tables(self) -> None:
        for path in ("/data/export-history.csv", "/data/export-assets.csv", "/data/export-availability.csv", "/data/ops-report.html"):
            self.assertClean(self.get(path).text, self.logins, path)
        self.assertClean(self.get("/data/ops-report.html").text)
        self.assertIn(self.review, self.get("/data/ops-report.html?include_resolution=true").text)
        graph = self.get("/topology").json()
        for node in graph["nodes"]:
            node.pop("name"), node.pop("key")  # positions are saved by the real name, on this computer only
        self.assertClean(json.dumps([graph["nodes"], [edge["label"] for edge in graph["edges"]]], ensure_ascii=False), self.logins)

    def test_screens_of_this_computer_show_no_login_either(self) -> None:
        quoted = requests.utils.quote(self.key, safe="")

        def texts(value, field=""):
            if isinstance(value, dict):
                for name, item in value.items():
                    yield from texts(item, name)
            elif isinstance(value, list):
                for item in value:
                    yield from texts(item, field)
            elif isinstance(value, str) and field not in ("key", "name", "target_key", "incident_key", "ref", "parent", "target", "source"):
                yield value  # those are what a target goes by when the page asks for a change

        for path in ("/bootstrap-state", "/targets", f"/targets/{quoted}/detail", "/data/incidents", "/topology", "/settings"):
            self.assertClean("\n".join(texts(self.get(path).json())), self.logins, path)
        rows = self.get("/targets").json()
        self.assertEqual([(row["address"], row["credential_url"]) for row in rows[:2]], [("192.0.2.1", False), ("http://***@192.0.2.10:8080/login", True)])
        self.assertEqual({node["key"] for node in self.get("/topology").json()["nodes"]}, {row["key"] for row in rows})

    def test_the_form_can_send_back_what_it_was_shown(self) -> None:
        row = self.get("/targets").json()[1]
        url = f"/api/local/targets/{requests.utils.quote(row['key'], safe='')}"
        response = self.client.put(url, json={"address": row["address"], "interval": 90}, headers=self.hdrs)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["target"]["address"], row["address"])
        saved = self.rt.get_state_snapshot()["targets"][1]
        self.assertEqual((saved["address"], saved["interval"]), (self.targets[1]["address"], 90))
        for address in ("http://***@192.0.2.99/", "http://***@192.0.2.10:8080/other"):
            self.assertEqual(self.client.put(url, json={"address": address}, headers=self.hdrs).status_code, 400)

    def test_a_review_is_still_saved_and_shown_on_this_computer(self) -> None:
        incidents = self.get("/data/incidents").json()["incidents"]
        own = next(i for i in incidents if i["name"] == "网页")
        self.assertEqual(own["resolution"], self.review)
        from urllib.parse import quote
        response = self.client.put(f"/api/local/data/incidents/{quote(own['incident_key'], safe='')}/review", json={"conclusion": "换了电源"}, headers=self.hdrs)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.db.load_incident_notes()[self.incident], "换了电源")

    def test_the_bundle_for_others_is_really_without_logins_and_can_be_read_again(self) -> None:
        data = self.get("/data/config-bundle.zip?redacted=true").content
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            text = "".join(bundle.read(name).decode() for name in bundle.namelist())
            targets, settings = json.loads(bundle.read("targets.json")), json.loads(bundle.read("settings.json"))
        self.assertClean(text, (*self.logins, self.note))
        self.assertEqual(targets[1]["address"], "http://192.0.2.10:8080/login")
        for target in targets:
            validate_target(target)
        self.assertEqual(settings["maintenance_windows"][0]["ref"], MonitorDatabase.target_key(targets[1]))
        with contextlib.closing(zipfile.ZipFile(io.BytesIO(self.get("/data/config-bundle.zip").content))) as full:
            self.assertIn(self.password, full.read("targets.json").decode())  # a backup is a backup

    def test_health_names_the_targets_and_nothing_else(self) -> None:
        body = self.get("/platform-health").json()
        self.assertEqual(body["credential_url_warnings"]["count"], 2)
        self.assertEqual(body["credential_url_warnings"]["names"][0], "网页")
        self.assertClean(json.dumps(body, ensure_ascii=False), self.logins)

    def test_the_browser_message_has_no_address(self) -> None:
        from app.core import client_launcher

        with mock.patch.object(client_launcher, "_spawn") as spawn, mock.patch.object(client_launcher.shutil, "which", return_value="/usr/bin/xdg-open"), \
                mock.patch.object(client_launcher.sys, "platform", "linux"):
            for url in (self.targets[1]["address"], "http://192.0.2.5/?token=" + self.password):
                ok, message = client_launcher.open_url(url)
                self.assertTrue(ok)
                self.assertClean(message, self.logins)
            self.assertNotIn(self.user, str(spawn.call_args_list[0]))
        with mock.patch.object(client_launcher.shutil, "which", return_value=None), mock.patch.object(client_launcher.sys, "platform", "linux"):
            self.assertClean(client_launcher.open_url(self.targets[1]["address"])[1], self.logins)


class NewTargetsThroughTheApiTests(CanaryHarness):
    def post(self, path: str, body: dict):
        return self.client.post(f"/api/local{path}", json=body, headers=self.hdrs)

    def test_every_way_in_refuses_a_login(self) -> None:
        secret = canary("new")
        address = f"http://admin:{secret}@192.0.2.77/"
        before = len(self.targets)
        for response in (self.post("/targets", {"name": "x", "address": address, "check_type": "http"}),
                         self.post("/targets/test-connection", {"address": address, "check_type": "http"})):
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(secret, response.text)
        response = self.client.post(f"/api/local/targets/{requests.utils.quote(self.key, safe='')}/duplicate", headers=self.hdrs)
        self.assertEqual(response.status_code, 400)
        self.assertClean(response.text, self.logins)
        text = f"坏,{address},http\n{address}\n好,192.0.2.78,ping\n又,http://a:{secret},{secret}@192.0.2.1/,http"
        preview = self.post("/targets/batch-import/preview", {"text": text})
        self.assertNotIn(secret, preview.text)
        done = self.post("/targets/batch-import", {"text": text})
        self.assertNotIn(secret, done.text)
        self.assertEqual((done.json()["created"], len(done.json()["errors"])), (["好"], 3))
        self.assertEqual(len(self.rt.get_state_snapshot()["targets"]), before + 1)

    def test_an_old_target_keeps_its_login_until_the_user_moves_it(self) -> None:
        quoted = requests.utils.quote(self.key, safe="")
        response = self.client.put(f"/api/local/targets/{quoted}", json={"interval": 120, "address": self.targets[1]["address"]}, headers=self.hdrs)
        self.assertEqual(response.status_code, 200)
        saved = self.rt.get_state_snapshot()["targets"][1]
        self.assertEqual((saved["address"], saved["interval"]), (self.targets[1]["address"], 120))

    def test_a_bundle_with_bad_addresses_is_taken_in_without_them(self) -> None:
        secret = canary("imp")
        targets = [*self.targets, {"name": "坏", "address": f"http://a:{secret}/x@192.0.2.9/", "check_type": "http"},
                   {"name": f"http://b:{secret}@h/", "address": f"http://b:{secret}@h/", "check_type": "http"},
                   {"name": "半", "address": "http://[2001:db8::1", "check_type": "http"}, {"name": "好", "address": "192.0.2.9", "check_type": "ping"}]
        path = self.tmp / "b.zip"
        export_config_bundle(path, targets, self.rt.get_state_snapshot()["settings"])
        for dry in ("true", "false"):
            response = self.client.post(f"/api/local/data/config-bundle/import?dry_run={dry}", headers=self.hdrs,
                                        files={"file": ("b.zip", path.read_bytes(), "application/zip")})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(secret, response.text)
            self.assertEqual(sum("未导入" in warning for warning in response.json()["warnings"]), 3)
        after = self.rt.get_state_snapshot()["targets"]
        self.assertEqual([t["address"] for t in after], [*(t["address"] for t in self.targets), "192.0.2.9"])


class MessagesTests(CanaryHarness):
    def test_alerts(self) -> None:
        from app.core.alert import AlertEngine

        sent: list[str] = []
        notifier = mock.Mock()
        notifier.send_markdown.side_effect = lambda content: sent.append(content) or True
        engine = AlertEngine({**DEFAULT_SETTINGS, "failure_threshold": 1, "correlation_alert_threshold": 0, "slow_warning_threshold_ms": 1,
                              "slow_warning_consecutive": 1}, notifier, mock.Mock())
        for target in self.targets[1:]:
            now = datetime.now().isoformat(timespec="seconds")
            down = {"status": "down", "latency": None, "error_msg": f"Failed: {target['address']} '{self.piece(target)}'",
                    "detail": f"GET {target['address']}", "check_time": now}
            engine.process(target, down)
            engine.process(target, {**down, "status": "up", "latency": 50.0, "error_msg": ""})
            engine.process(target, {**down, "status": "up", "latency": 50.0, "error_msg": ""})
        self.assertGreaterEqual(len(sent), 5)
        names = [target["name"] for target in self.targets]
        spaced = {"name": f"http://{self.user}:12 {self.password}@192.0.2.30/", "address": f"http://{self.user}:12 {self.password}@192.0.2.30/", "check_type": "http"}
        engine.settings["correlation_alert_threshold"] = 1
        engine.process(spaced, {"status": "down", "latency": None, "error_msg": "x", "detail": "", "check_time": now})
        names.append(spaced["name"])
        sent += [AlertEngine._correlation_message(names, ""), AlertEngine._together_message(names)]
        self.assertClean("\n".join(sent))
        self.assertEqual(AlertEngine._key(self.targets[1]), self.key)  # what alerts are told apart by has not changed

    def test_daily_report(self) -> None:
        from app.core.daily_report import build_daily_report

        snapshot = self.db.get_dashboard_snapshot(self.targets)
        self.assertEqual(len(snapshot["exceptions"]), 2)
        self.assertClean(build_daily_report(snapshot, {}, dict(DEFAULT_SETTINGS)))

    def test_tray_and_log(self) -> None:
        self.rt._deliver_alert("alert", self.targets[1], {"error_msg": f"x {self.targets[1]['address']}"}, {"desktop_alert_sound_enabled": False}, True)
        self.rt._deliver_alert("recovery", self.targets[2], {}, {}, True)
        self.assertEqual(self.rt.tray.notify.call_count, 2)
        self.assertClean(str(self.rt.tray.notify.call_args_list) + str(self.rt.logger.method_calls), self.logins)

    def test_everything_that_is_written_to_the_log_file(self) -> None:
        from app.utils.logger import setup_logging

        logger = logging.getLogger("network_monitor")
        before, logger.handlers = logger.handlers, []
        try:
            setup_logging(self.tmp / "logs")
            logger.warning("目标 %s 失败", self.targets[2]["name"])
            try:
                raise ValueError(f"bad url {self.targets[1]['address']}")
            except ValueError:
                logger.exception("检测异常")
            text = (self.tmp / "logs" / "monitor.log").read_text(encoding="utf-8")
        finally:
            for handler in logger.handlers:
                handler.close()
            logger.handlers = before
        self.assertIn("检测异常", text)
        self.assertClean(text, self.logins)

    def test_a_check_does_not_repeat_a_broken_address(self) -> None:
        from app.core import http_check

        for address in (self.targets[2]["address"], f"http://{self.user}:{self.odd}/{self.password}@192.0.2.1:abc/"):
            result = http_check.check(address, timeout_seconds=1)
            self.assertNotEqual(result["status"], "up")
            self.assertClean(str(result), self.logins)


class CsvTests(unittest.TestCase):
    def test_a_row_is_cleaned_with_the_login_of_its_own_address(self) -> None:
        from app.web.routers.tools_data import _csv_stream

        address = "http://root:ab/cd ef@192.0.2.1/"
        text = b"".join(_csv_stream(["名称", "地址", "错误信息"], [("n", address, "bad 'root:ab' cd ef")], address_at=1)).decode("utf-8-sig")
        row = list(csv.reader(io.StringIO(text)))[1]
        self.assertEqual(row[1], "http://***@192.0.2.1/")
        self.assertNotIn("root", text)
        self.assertNotIn("cd ef", text)


if __name__ == "__main__":
    unittest.main()
