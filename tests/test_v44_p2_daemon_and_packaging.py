"""V4.4 phase 2, the daemon's side: the page may reach the terminal, round groups, seen conflicts, templates for login
pages, what this computer can do, where a login opens, and what the installers must hold."""
import ast
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from fastapi.testclient import TestClient

from app.core import capabilities, client_launcher
from app.core.ledger_service import MAX_ROUND_GROUPS
from app.session_host.autofill_policy import BUILTIN_ADAPTERS
from app.utils.config import ConfigManager
from app.web.security_shared import spa_content_security_policy
from tests.test_v44_launcher_capabilities import Desktop
from tests.test_v44_ledger_and_rollback import SW, WEB, WIN, LedgerApi

ROOT = Path(__file__).resolve().parents[1]
GB = 1024 ** 3
VENDORS = {"huawei_usg", "h3c_secpath", "sangfor_af", "qianxin_wangshen", "topsec", "hillstone"}
WEB_FEATURES = ("embedded_tabs", "isolated_session", "web_autofill", "cert_pinning")
TERMINAL_MODULES = ("wsproto", "wsproto.events", "wsproto.connection", "h11", "uvicorn.protocols.websockets.wsproto_impl")


# ---------------------------------------------------------------------- content security policy
def directives(policy: str) -> dict[str, list[str]]:
    return {name: values for name, *values in (part.split() for part in policy.split(";") if part.strip())}


class PolicyTests(unittest.TestCase):
    def test_the_terminal_of_this_host_may_be_reached_and_nothing_else(self) -> None:
        found = directives(spa_content_security_policy("n", "http://127.0.0.1:45678"))
        self.assertEqual(found["connect-src"], ["'self'", "http://127.0.0.1:45678", "ws://127.0.0.1:45678"])
        plain = directives(spa_content_security_policy("n"))
        self.assertEqual(plain["connect-src"], ["'self'"])
        self.assertEqual({**found, "connect-src": []}, {**plain, "connect-src": []})
        # Stricter than 'self': what is not named may not load at all.
        self.assertEqual((found["default-src"], found["base-uri"], found["frame-ancestors"]), (["'none'"], ["'none'"], ["'self'"]))

    def test_an_address_that_is_not_the_host_opens_nothing(self) -> None:
        for url in ("http://192.0.2.1:80", "http://127.0.0.1", "https://127.0.0.1:1", "http://127.0.0.1:0", "http://127.0.0.1:70000", "http://127.0.0.1:1 *",
                    "http://127.0.0.1:1; script-src *", "http://127.0.0.1:1/", "http://127.0.0.1:1\n", "*", "ws://127.0.0.1:1"):
            self.assertEqual(directives(spa_content_security_policy("n", url)), directives(spa_content_security_policy("n")), url)


class PageTests(LedgerApi):
    def test_the_header_of_the_page_names_the_port_of_the_host(self) -> None:
        port = self.host().port
        self.assertEqual(directives(self.client.get("/").headers["Content-Security-Policy"])["connect-src"],
                         ["'self'", f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}"])


# ---------------------------------------------------------------------- the ledger
class RoundGroupTests(LedgerApi):
    def create(self, **body) -> dict:
        return self.call("POST", "/round-groups", body, 201)["group"]

    def test_from_the_first_to_the_last(self) -> None:
        self.assertEqual(self.call("GET", "/round-groups"), {"items": []})
        group = self.create(name=" 早班 ", asset_ids=[WEB, SW, WEB])
        self.assertEqual(set(group), {"group_id", "name", "asset_ids", "created_at", "updated_at"})
        self.assertEqual((group["name"], group["asset_ids"]), ("早班", [WEB, SW]))  # the order of the user, each once
        other = self.create(name="晚班", asset_ids=[])
        self.assertEqual(self.call("GET", "/round-groups")["items"], [group, other])
        path = f"/round-groups/{group['group_id']}"
        renamed = self.call("PATCH", path, {"name": "白班"})["group"]
        self.assertEqual((renamed["name"], renamed["asset_ids"], renamed["created_at"]), ("白班", [WEB, SW], group["created_at"]))
        self.assertEqual(self.call("PATCH", path, {"asset_ids": [WIN]})["group"]["asset_ids"], [WIN])
        self.assertEqual(self.call("DELETE", path), {"deleted": True})
        self.assertEqual(self.call("GET", "/round-groups")["items"], [other])

    def test_what_is_not_there(self) -> None:
        for method, body in (("PATCH", {"name": "x"}), ("DELETE", None)):
            self.assertEqual(self.call(method, "/round-groups/nope", body, 404)["code"], "ROUND_GROUP_NOT_FOUND")

    def test_wrong_input_changes_nothing(self) -> None:
        group = self.create(name="早班", asset_ids=[SW])
        path = f"/round-groups/{group['group_id']}"
        wrong = ({"name": ""}, {"name": "  "}, {"name": "x" * 101}, {"name": 5}, {"name": None}, {"name": "a\nb"}, {"asset_ids": "x"}, {"asset_ids": None}, {"asset_ids": [1]},
                 {"asset_ids": [""]}, {"asset_ids": ["x" * 81]}, {"asset_ids": [[SW]]}, {"asset_ids": [f"{n:032x}" for n in range(1001)]}, {"group_id": "x"})
        for change in wrong:
            self.call("POST", "/round-groups", {"name": "x", "asset_ids": [], **change}, 400)
            self.call("PATCH", path, change, 400)
        self.call("POST", "/round-groups", {"name": "x"}, 400)
        self.call("POST", "/round-groups", {"asset_ids": []}, 400)
        self.call("PATCH", path, {}, 400)
        self.assertEqual(self.call("GET", "/round-groups")["items"], [group])

    def test_there_can_be_only_so_many(self) -> None:
        for number in range(MAX_ROUND_GROUPS - 1):
            self.sql("INSERT INTO round_group (group_id, name, asset_ids_json, created_at, updated_at) VALUES (?, 'x', '[]', '2026-01-01', '2026-01-01')", f"{number:032x}")
        last = self.create(name="最后一个", asset_ids=[SW])
        answer = self.call("POST", "/round-groups", {"name": "多出的", "asset_ids": []}, 400)
        self.assertEqual(answer["code"], "INVALID_INPUT")
        self.assertIn(f"最多 {MAX_ROUND_GROUPS} 个", answer["detail"]["message"])
        self.assertEqual(len(self.call("GET", "/round-groups")["items"]), MAX_ROUND_GROUPS)
        path = f"/round-groups/{last['group_id']}"
        self.assertEqual(self.call("PATCH", path, {"name": "仍可修改"})["group"]["name"], "仍可修改")
        self.call("DELETE", path)
        self.create(name="又有位置", asset_ids=[])

    def test_the_file_is_still_one_of_phase_1(self) -> None:
        self.create(name="早班", asset_ids=[SW])
        self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])
        self.boot()
        self.assertEqual(self.call("GET", "/round-groups")["items"][0]["asset_ids"], [SW])


class ReadonlyTests(LedgerApi):
    NEW = (("GET", "round-groups"), ("POST", "round-groups"), ("PATCH", "round-groups/x"), ("DELETE", "round-groups/x"), ("POST", "conflicts/ack"),
           ("GET", "adapters"), ("PUT", "adapters/x"), ("DELETE", "adapters/x"))

    def test_the_lan_has_none_of_these_routes(self) -> None:
        from app.web.readonly_app import create_readonly_app

        lan = TestClient(create_readonly_app(self.rt.build_legacy_web_state, password=""))
        for method, path in self.NEW:
            self.assertIn(lan.request(method, f"/api/local/ledger/{path}", json={}).status_code, (404, 405), (method, path))

    def test_without_the_header_of_the_page_nothing_is_changed(self) -> None:
        for method, path in self.NEW:
            if method != "GET":
                self.assertEqual(self.client.request(method, f"/api/local/ledger/{path}", json={}).status_code, 403, (method, path))

    def test_without_a_login_nothing_is_told(self) -> None:
        stranger = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50001))
        for method, path in self.NEW:
            self.assertEqual(stranger.request(method, f"/api/local/ledger/{path}", json={}, headers=self.hdrs).status_code, 401, (method, path))


class SeenConflictTests(LedgerApi):
    def changed_outside(self, *asset_ids: str) -> None:
        """As V4.3 or an editor would change targets.json while V4.4 is not running."""
        config = ConfigManager(self.root)
        config.save_targets([{**target, "location": "外部位置"} if target["asset_id"] in asset_ids else target for target in config.load_targets()])
        self.boot()
        self.assertEqual({asset_id for asset_id in (SW, WEB, WIN) if self.asset(asset_id)["conflict"]}, set(asset_ids))

    def test_all_or_only_those_that_are_named(self) -> None:
        self.changed_outside(SW, WEB, WIN)
        before = (self.root / "config" / "targets.json").read_bytes()
        self.assertEqual(self.call("POST", "/conflicts/ack", {"asset_ids": []}), {"ok": True, "acknowledged": 0})
        self.assertEqual(self.call("POST", "/conflicts/ack", {"asset_ids": [SW, SW, "nope"]}), {"ok": True, "acknowledged": 1})
        self.assertEqual([bool(self.asset(asset_id)["conflict"]) for asset_id in (SW, WEB, WIN)], [False, True, True])
        self.assertEqual(self.call("POST", "/conflicts/ack", {}), {"ok": True, "acknowledged": 2})
        self.assertEqual(self.call("POST", "/conflicts/ack", {}), {"ok": True, "acknowledged": 0})
        self.assertEqual((self.root / "config" / "targets.json").read_bytes(), before)
        self.assertEqual(self.asset(SW)["location"], "A 柜")  # neither side was overwritten
        self.boot()
        self.assertIsNone(self.asset(SW)["conflict"])

    def test_wrong_input(self) -> None:
        for body in ({"asset_ids": "x"}, {"asset_ids": None}, {"asset_ids": [1]}, {"all": True}):
            self.call("POST", "/conflicts/ack", body, 400)

    def test_what_was_left_different_stays_so_when_the_ledger_changes_something_else(self) -> None:
        self.changed_outside(SW)
        self.call("POST", "/conflicts/ack", {})
        self.call("PATCH", f"/assets/{SW}", {"revision": self.asset(SW)["revision"], "owner": "乙"})
        self.assertEqual({(target["owner"], target["location"]) for target in self.config_targets()[:2]}, {("乙", "外部位置")})
        self.assertEqual((self.asset(SW)["location"], self.asset(SW)["conflict"]), ("A 柜", None))

    def test_what_was_left_different_stays_so_when_the_monitoring_changes_something_else(self) -> None:
        self.changed_outside(SW)
        self.call("POST", "/conflicts/ack", {})
        self.rt.update_targets([{**target, "owner": "乙"} if target["asset_id"] == SW else target for target in self.ledger.targets()])
        self.assertEqual([self.asset(SW)[name] for name in ("owner", "location", "conflict")], ["乙", "A 柜", None])


class LinkedCheckTests(LedgerApi):
    """An asset with several checks, the linked one not being the first: what is shown, seen and written is all about that one."""
    LINKED, OTHER = "1" * 32, "2" * 32

    def setUp(self) -> None:
        super().setUp()
        self.outside(lambda targets: [targets[1], targets[0], *targets[2:]])
        self.assertEqual([target["check_id"] for target in self.config_targets()[:2]], [self.OTHER, self.LINKED])
        self.assertEqual((self.asset(SW)["monitor"]["check_id"], self.asset(SW)["conflict"]), (self.LINKED, None))

    def outside(self, change) -> None:
        config = ConfigManager(self.root)
        config.save_targets(change(config.load_targets()))
        self.boot()

    def moved(self, check_id: str) -> None:
        self.outside(lambda targets: [{**target, "location": "外部位置"} if target["check_id"] == check_id else target for target in targets])

    def patch(self, status: int = 200, **change) -> dict:
        return self.call("PATCH", f"/assets/{SW}", {"revision": self.asset(SW)["revision"], **change}, status)

    def test_after_a_conflict_was_seen_another_field_can_be_changed(self) -> None:
        self.moved(self.LINKED)
        self.assertEqual([field["field"] for field in self.asset(SW)["conflict"]["fields"]], ["location"])
        self.assertEqual(self.patch(409, owner="乙")["code"], "SYNC_CONFLICT")
        self.assertEqual(self.call("POST", "/conflicts/ack", {"asset_ids": [SW]}), {"ok": True, "acknowledged": 1})
        self.patch(owner="乙")
        self.assertEqual([self.asset(SW)[name] for name in ("owner", "location", "conflict")], ["乙", "A 柜", None])
        self.assertEqual({(target["owner"], target["location"]) for target in self.config_targets()[:2]}, {("乙", "外部位置")})

    def test_what_was_seen_is_not_told_again_after_a_restart(self) -> None:
        self.moved(self.LINKED)
        self.call("POST", "/conflicts/ack", {})
        self.boot()
        self.assertIsNone(self.asset(SW)["conflict"])
        self.patch(owner="乙")

    def test_after_a_conflict_was_seen_the_ledger_still_follows_the_monitoring(self) -> None:
        self.moved(self.LINKED)
        self.call("POST", "/conflicts/ack", {})
        self.rt.update_targets([{**target, "owner": "乙"} if target["asset_id"] == SW else target for target in self.ledger.targets()])
        self.assertEqual([self.asset(SW)[name] for name in ("owner", "location", "conflict")], ["乙", "A 柜", None])

    def test_the_other_check_makes_no_conflict_that_nobody_can_see(self) -> None:
        self.moved(self.OTHER)
        self.assertIsNone(self.asset(SW)["conflict"])
        self.patch(owner="乙")
        self.assertEqual({(target["owner"], target["location"]) for target in self.config_targets()[:2]}, {("乙", "A 柜")})

    def test_the_conflict_is_settled_with_the_linked_check(self) -> None:
        self.moved(self.LINKED)
        self.patch(conflict_action="use_monitor")
        self.assertEqual((self.asset(SW)["location"], self.asset(SW)["conflict"]), ("外部位置", None))
        self.assertEqual({target["location"] for target in self.config_targets()[:2]}, {"外部位置"})

    def test_without_the_linked_check_the_first_one_counts(self) -> None:
        self.moved(self.OTHER)
        self.sql("UPDATE asset SET monitor_check_id = 'gone' WHERE asset_id = ?", SW)
        self.assertEqual(self.asset(SW)["monitor"]["check_id"], self.OTHER)
        self.assertEqual(self.patch(409, owner="乙")["code"], "SYNC_CONFLICT")
        self.assertEqual(self.call("POST", "/conflicts/ack", {}), {"ok": True, "acknowledged": 1})
        self.patch(owner="乙")


class AdapterTests(LedgerApi):
    BODY: ClassVar[dict] = {"vendor": "某厂", "model_pattern": "^USG6\\d+", "config": {"selectors": {"username": ["#u"], "password": ["#p"]}, "failure": {"text_contains": ["密码错误"]}}}

    def items(self) -> dict[str, dict]:
        return {item["adapter_id"]: item for item in self.call("GET", "/adapters")["items"]}

    def put(self, adapter_id: str, status: int = 200, **change) -> dict:
        return self.call("PUT", f"/adapters/{adapter_id}", {**self.BODY, **change}, status)

    def test_what_is_built_in(self) -> None:
        items = self.items()
        self.assertEqual(set(items), set(BUILTIN_ADAPTERS))
        self.assertLessEqual(VENDORS, set(items))
        for adapter_id, item in items.items():
            self.assertEqual(set(item), {"adapter_id", "vendor", "model_pattern", "builtin", "config", "updated_at"})
            self.assertEqual((item["builtin"], item["config"]), (True, BUILTIN_ADAPTERS[adapter_id]))
            self.assertTrue(item["vendor"])

    def test_one_of_the_user(self) -> None:
        adapter = self.put("my.fw-1")["adapter"]
        self.assertEqual((adapter["adapter_id"], adapter["vendor"], adapter["model_pattern"], adapter["builtin"]), ("my.fw-1", "某厂", "^USG6\\d+", False))
        self.assertEqual((adapter["config"]["id"], adapter["config"]["selectors"]["username"]), ("my.fw-1", ["#u"]))
        self.assertEqual(self.items()["my.fw-1"], adapter)
        self.assertEqual(self.put("my.fw-1", vendor="另一厂")["adapter"]["vendor"], "另一厂")
        self.assertEqual(self.call("DELETE", "/adapters/my.fw-1"), {"deleted": True})
        self.assertEqual(self.call("DELETE", "/adapters/my.fw-1", status=404)["code"], "ADAPTER_NOT_FOUND")

    def test_the_built_in_one_comes_back_when_its_replacement_goes(self) -> None:
        self.assertEqual(self.call("DELETE", "/adapters/topsec", status=409)["code"], "ADAPTER_BUILTIN")
        self.put("topsec")
        replaced = self.items()["topsec"]
        self.assertEqual((replaced["builtin"], replaced["config"]["selectors"]["username"]), (False, ["#u"]))
        self.assertEqual(self.call("DELETE", "/adapters/topsec"), {"deleted": True})
        self.assertEqual(self.items()["topsec"]["config"], BUILTIN_ADAPTERS["topsec"])

    def test_the_session_host_reads_what_was_saved(self) -> None:
        from app.session_host.browser_contract import BrowserServices

        self.put("mine")
        asset = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "web", "scheme": "https", "host": "192.0.2.9", "adapter_id": "mine"}]})["asset"]
        services = BrowserServices(mock.Mock(), mock.Mock(), self.root / "data")
        request = services.tab_request({"asset_id": asset["asset_id"], "endpoint_id": asset["endpoints"][0]["endpoint_id"]})
        self.assertEqual(request.adapter, self.items()["mine"]["config"])

    def test_only_selectors_and_texts(self) -> None:
        # The scripts here are texts that have to be refused; none of them is ever run.
        deep: dict = {}
        for _ in range(50):
            deep = {"selectors": deep}
        for config in ({"selectors": {"username": ["<script>alert(1)</script>"]}}, {"selectors": {"username": ["javascript:alert(1)"]}},
                       {"selectors": {"submit": ["a[onclick=x]"]}}, {"success": {"text_contains": ["eval(x)"]}}, {"script": "x"}, {"selectors": {"run": ["x"]}}, deep,
                       {"selectors": {"username": "x"}}, {"allow_same_origin_iframe": "yes"}, {"id": "another"}, "x", [], None):
            answer = self.put("mine", 400, config=config)
            self.assertEqual(answer["code"], "INVALID_ADAPTER", config)
            self.assertRegex(answer["detail"]["message"], "[一-鿿]")
        self.assertEqual(set(self.items()), set(BUILTIN_ADAPTERS))

    def test_the_rest_of_the_request(self) -> None:
        for change in ({"model_pattern": "("}, {"model_pattern": "x" * 201}, {"model_pattern": 5}, {"vendor": ""}, {"vendor": "x" * 101}, {"vendor": "<b>x"}, {"builtin": True}):
            self.assertRegex(self.put("mine", 400, **change)["detail"]["message"], "[一-鿿]")
        for adapter_id in ("a%20b", "x" * 65, "%E5%8E%82"):
            self.put(adapter_id, 400)
        for missing in self.BODY:
            self.call("PUT", "/adapters/mine", {name: value for name, value in self.BODY.items() if name != missing}, 400)
        self.assertEqual(self.put("mine", model_pattern="")["adapter"]["model_pattern"], "")

    def test_a_template_that_something_else_has_spoilt_does_not_hide_the_others(self) -> None:
        self.put("good")
        self.put("bad")
        self.sql("UPDATE login_adapter SET config_json = '{' WHERE adapter_id = 'bad'")
        items = self.items()
        self.assertEqual((items["bad"]["config"], items["good"]["builtin"]), ({}, False))


class AutoSubmitTests(LedgerApi):
    """Whether the form of a login page is sent without a click: for each way in, by the user, and never by itself."""

    SIGNAL: ClassVar[dict] = {"vendor": "某厂", "model_pattern": "", "config": {"success": {"text_contains": ["系统概览"]}}}

    def create(self, *endpoints: dict) -> dict:
        web = {"kind": "web", "scheme": "https", "host": "192.0.2.9"}
        return self.call("POST", "/assets", {"name": "x", "endpoints": [{**web, **endpoint} for endpoint in endpoints]})["asset"]

    def shown(self, asset: dict) -> list[tuple]:
        return [(endpoint["auto_submit"], endpoint["auto_submit_eligible"]) for endpoint in asset["endpoints"]]

    def test_it_is_off_until_somebody_turns_it_on(self) -> None:
        for asset_id in (SW, WEB, WIN):
            self.assertEqual(set(self.shown(self.asset(asset_id))), {(False, False)})
        asset = self.create({"adapter_id": "hillstone"}, {"adapter_id": "hillstone", "auto_submit": False}, {"adapter_id": "hillstone", "auto_submit": True})
        self.assertEqual(self.shown(asset), [(False, False), (False, False), (True, True)])
        self.assertTrue(all(type(value) is bool for pair in self.shown(asset) for value in pair))
        self.assertEqual(self.asset(asset["asset_id"]), asset)
        self.assertEqual(next(item for item in self.call("GET", "/assets")["items"] if item["asset_id"] == asset["asset_id"])["endpoints"], asset["endpoints"])

    def test_a_page_can_change_it_and_send_back_what_it_was_shown(self) -> None:
        asset = self.create({"adapter_id": "hillstone"})
        for wanted in (True, True, False):
            endpoints = [{**asset["endpoints"][0], "auto_submit": wanted}]
            asset = self.call("PATCH", f"/assets/{asset['asset_id']}", {"revision": asset["revision"], "endpoints": endpoints})["asset"]
            self.assertEqual(self.shown(asset), [(wanted, wanted)])
        asset = self.call("PATCH", f"/assets/{asset['asset_id']}", {"revision": asset["revision"], "endpoints": [{**asset["endpoints"][0], "auto_submit_eligible": True}]})["asset"]
        self.assertEqual(self.shown(asset), [(False, False)])  # what is only shown is not taken from a page

    def test_only_true_or_false(self) -> None:
        for wrong in (1, 0, "true", None, [], {}):
            answer = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "web", "host": "192.0.2.9", "auto_submit": wrong}]}, 400)
            self.assertEqual(answer["code"], "INVALID_INPUT", wrong)
            answer = self.call("PATCH", f"/assets/{WEB}", {"revision": 1, "endpoints": [{"kind": "web", "host": "192.0.2.9", "auto_submit": wrong}]}, 400)
            self.assertEqual(answer["code"], "INVALID_INPUT", wrong)
        for wrong in ("x", ["x"], [None], {"auto_submit": True}):  # is still no list of endpoints
            self.assertEqual(self.call("PATCH", f"/assets/{WEB}", {"revision": 1, "endpoints": wrong}, 400)["code"], "INVALID_INPUT")
        self.assertEqual(self.asset(WEB)["revision"], 1)

    def test_the_page_is_told_what_the_session_host_will_allow(self) -> None:
        from app.session_host.browser_contract import BrowserServices

        self.call("PUT", "/adapters/signal", self.SIGNAL)
        self.call("PUT", "/adapters/silent", {**self.SIGNAL, "config": {}})
        self.call("PUT", "/adapters/generic_password", self.SIGNAL)  # a general one, whatever the user puts in it
        wanted = {"signal": True, "hillstone": True, "silent": False, "generic_password": False, "generic_captcha": False, "gone": False, "": False}
        asset = self.create(*({"adapter_id": adapter_id, "auto_submit": True} for adapter_id in wanted), {"adapter_id": "signal"}, {"adapter_id": "signal", "auto_submit": True, "scheme": "http"},
                            {"kind": "ssh", "scheme": "ssh", "adapter_id": "signal", "auto_submit": True})
        self.assertEqual(self.shown(asset), [*((True, allowed) for allowed in wanted.values()), (False, False), (True, True), (True, False)])
        services = BrowserServices(mock.Mock(), mock.Mock(), self.root / "data")
        for endpoint in asset["endpoints"][:-1]:
            request = services.tab_request({"asset_id": asset["asset_id"], "endpoint_id": endpoint["endpoint_id"]})
            self.assertEqual((request.auto_submit_allowed, request.adapter_id), (endpoint["auto_submit_eligible"], endpoint["adapter_id"] or ""))

    def test_a_template_that_is_spoilt_or_a_build_without_the_host_allows_nothing(self) -> None:
        self.call("PUT", "/adapters/signal", self.SIGNAL)
        asset = self.create({"adapter_id": "signal", "auto_submit": True})
        self.assertEqual(self.shown(asset), [(True, True)])
        with mock.patch.dict(sys.modules, {"app.session_host": None, "app.session_host.autofill_policy": None, "app.session_host.ledger_view": None}):
            self.assertEqual(self.shown(self.asset(asset["asset_id"])), [(True, False)])
        self.sql("UPDATE login_adapter SET config_json = '{'")
        self.assertEqual(self.shown(self.asset(asset["asset_id"])), [(True, False)])


# ---------------------------------------------------------------------- what this computer can do
def computer(platform: str, *, webview2: bool = True, browser: bool = True, dotnet: bool = True, modules: bool = True, memory: int | None = 16 * GB, host: bool = True):
    """Any computer, whatever this one is."""
    patches = (mock.patch.object(capabilities.sys, "platform", platform), mock.patch.object(capabilities, "webview2_version", return_value="131.0.1" if webview2 else ""),
               mock.patch.object(capabilities, "browser_component_installed", return_value=browser), mock.patch.object(capabilities, "terminal_modules_missing",
                                                                                                                   return_value=[] if modules else ["wsproto"]),
               mock.patch.object(capabilities, "browser_modules_missing", return_value=[] if dotnet else ["pythonnet"]),
               mock.patch.object(capabilities, "total_memory_bytes", return_value=memory), mock.patch.object(capabilities, "host_installed", return_value=host))

    class Together:
        def __enter__(self):
            for patch in patches:
                patch.start()

        def __exit__(self, *_error):
            for patch in patches:
                patch.stop()

    return Together()


class CapabilityTests(unittest.TestCase):
    def report(self, platform: str, **what) -> dict:
        with computer(platform, **what), mock.patch.object(capabilities.shutil, "which", return_value=None):
            return capabilities.report()

    def supported(self, report: dict) -> dict[str, bool]:
        return {name: report["features"][name]["supported"] for name in (*WEB_FEATURES, "ssh_embedded")}

    def refused(self, report: dict, names: tuple[str, ...]) -> None:
        for name in names:
            feature = report["features"][name]
            self.assertFalse(feature["supported"], name)
            self.assertNotEqual(feature["reason"], "ok")
            self.assertRegex(feature["message"], "[一-鿿]")
            self.assertEqual(report["degraded_reasons"][name], feature["message"])

    def test_windows_with_webview2(self) -> None:
        report = self.report("win32")
        self.assertEqual(self.supported(report), dict.fromkeys((*WEB_FEATURES, "ssh_embedded"), True))
        self.assertFalse(set(report["degraded_reasons"]) & {*WEB_FEATURES, "ssh_embedded"})

    def test_windows_without_webview2(self) -> None:
        report = self.report("win32", webview2=False)
        self.refused(report, WEB_FEATURES)
        self.assertIn("WebView2", report["features"]["embedded_tabs"]["message"])
        self.assertTrue(report["features"]["ssh_embedded"]["supported"])

    def test_windows_without_the_browser_component_or_the_host(self) -> None:
        # Else a page would open in no window at all: the host has nothing to show it with.
        self.refused(self.report("win32", browser=False), WEB_FEATURES)
        self.refused(self.report("win32", host=False), (*WEB_FEATURES, "ssh_embedded"))

    def test_windows_without_pythonnet(self) -> None:
        report = self.report("win32", dotnet=False)
        self.refused(report, WEB_FEATURES)
        for name in WEB_FEATURES:
            self.assertEqual(report["features"][name]["reason"], "not_installed")
            self.assertIn("pythonnet", report["features"][name]["message"])
        self.assertTrue(report["features"]["ssh_embedded"]["supported"])

    def test_pythonnet_is_there_only_with_both_its_modules(self) -> None:
        for there, missing in (({"clr", "pythonnet"}, []), ({"clr"}, ["pythonnet"]), ({"pythonnet"}, ["clr"]), (set(), ["clr", "pythonnet"])):
            with mock.patch.object(capabilities.importlib.util, "find_spec", side_effect=lambda name, there=there: object() if name in there else None):
                self.assertEqual(capabilities.browser_modules_missing(), missing)

    def test_pythonnet_in_use_is_not_taken_for_missing(self) -> None:
        # Once .NET runs, it puts a module of its own in place of "clr", which has no spec: ``find_spec`` raises ValueError.
        with mock.patch.dict(sys.modules, {"clr": types.ModuleType("clr"), "pythonnet": types.ModuleType("pythonnet")}):
            self.assertEqual(capabilities.browser_modules_missing(), [])

    def test_linux_has_the_terminal_and_no_pages(self) -> None:
        report = self.report("linux")
        self.refused(report, WEB_FEATURES)
        self.assertIn("系统浏览器", report["features"]["embedded_tabs"]["message"])
        self.assertTrue(report["features"]["ssh_embedded"]["supported"])

    def test_the_terminal_needs_its_modules(self) -> None:
        for platform in ("linux", "win32"):
            report = self.report(platform, modules=False)
            self.refused(report, ("ssh_embedded",))
            self.assertIn("wsproto", report["features"]["ssh_embedded"]["message"])

    def test_tabs_go_by_the_memory(self) -> None:
        for memory, tabs in ((8 * GB, (8, 12)), (10 * GB, (8, 12)), (10 * GB + 1, (12, 20)), (16 * GB, (12, 20)), (None, (8, 12))):
            limits = self.report("win32", memory=memory)["limits"]
            self.assertEqual((limits["session_tabs_soft"], limits["session_tabs_max"]), tabs, memory)
            self.assertEqual((limits["min_free_memory_mb"], limits["round_group_batch_limit"]), (1024, 6))

    def test_the_memory_of_this_computer(self) -> None:
        self.assertGreater(capabilities.total_memory_bytes() or 0, 128 * 1024 ** 2)

    def test_webview2_is_looked_up_in_the_registry(self) -> None:
        client = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        there: dict[tuple[str, str], str] = {}

        class Key:
            def __init__(self, value: str) -> None:
                self.value = value

            def __enter__(self):
                return self

            def __exit__(self, *_error) -> None:
                pass

        def open_key(root: str, path: str) -> Key:
            if (root, path) not in there:
                raise FileNotFoundError(path)
            return Key(there[root, path])

        winreg = types.SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", HKEY_CURRENT_USER="HKCU", OpenKey=open_key, QueryValueEx=lambda key, _name: (key.value, 1))
        with mock.patch.dict(sys.modules, {"winreg": winreg}), mock.patch.object(capabilities.sys, "platform", "win32"):
            self.assertEqual(capabilities.webview2_version(), "")
            for root, path in (("HKLM", rf"SOFTWARE\WOW6432Node\{client}"), ("HKLM", rf"SOFTWARE\{client}"), ("HKCU", rf"Software\{client}")):
                there.clear()
                there[root, path] = "0.0.0.0"  # what is left after it was removed
                self.assertEqual(capabilities.webview2_version(), "")
                there[root, path] = "131.0.2903.86"
                self.assertEqual(capabilities.webview2_version(), "131.0.2903.86")

    def test_webview2_is_never_on_linux(self) -> None:
        with mock.patch.object(capabilities.sys, "platform", "linux"):
            self.assertEqual(capabilities.webview2_version(), "")


# ---------------------------------------------------------------------- where a login opens
class LauncherTests(LedgerApi):
    PROGRAMS = ("mate-terminal", "xfreerdp", "xdg-open")

    def endpoint(self, asset_id: str, kind: str) -> str:
        return next(endpoint["endpoint_id"] for endpoint in self.asset(asset_id)["endpoints"] if endpoint["kind"] == kind)

    def open(self, asset_id: str, kind: str, mode: str | None = None, status: int = 200) -> dict:
        body = {"endpoint_id": self.endpoint(asset_id, kind), "asset_id": asset_id, **({"mode": mode} if mode else {})}
        response = self.client.post("/api/local/launcher/open", json=body, headers=self.hdrs)
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotIn("pw-secret", response.text)
        return response.json()

    def on(self, platform: str, *programs: str, **what) -> list[list[str]]:
        """What is started on such a computer. The programs are those of Linux, so that they can be named here."""
        desktop = Desktop(self, "linux", *programs)
        together = computer(platform, **what)
        together.__enter__()
        self.addCleanup(together.__exit__)
        if platform == "win32":  # ``sys`` is one for all modules
            for name in ("open_url", "launch_ssh", "launch_rdp"):
                patch = mock.patch.object(client_launcher, name, side_effect=lambda *args, name=name: (desktop.started.append([name, *map(str, args)]), (True, "已打开"))[1])
                patch.start()
                self.addCleanup(patch.stop)
        return desktop.started

    def test_a_page_opens_in_a_tab(self) -> None:
        started = self.on("win32")
        self.call("PUT", "/adapters/mine", AdapterTests.BODY)
        endpoints = [{**endpoint, "adapter_id": "mine"} for endpoint in self.asset(WEB)["endpoints"]]
        for mode in (None, "auto", "embedded"):
            body = self.open(WEB, "web", mode)
            self.assertEqual((body["mode"], body["asset_id"], body["asset_name"], body["degraded_reason"]), ("embedded_tab", WEB, "门户", None))
            self.assertEqual((body["endpoint"]["endpoint_id"], body["endpoint"]["host"]), (self.endpoint(WEB, "web"), "2001:db8::9"))
            self.assertEqual(body["adapter"], BUILTIN_ADAPTERS["generic_password"])
        self.assertEqual(started, [])
        for endpoint in endpoints:
            endpoint.pop("sort_order"), endpoint.pop("url")
        self.call("PATCH", f"/assets/{WEB}", {"revision": self.asset(WEB)["revision"], "endpoints": endpoints})
        self.assertEqual(self.open(WEB, "web")["adapter"]["selectors"]["username"], ["#u"])

    def test_a_vendors_template(self) -> None:
        self.on("win32")
        asset = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "web", "scheme": "https", "host": "192.0.2.9", "adapter_id": "hillstone"}]})["asset"]
        self.assertEqual(self.open(asset["asset_id"], "web")["adapter"], BUILTIN_ADAPTERS["hillstone"])

    def test_the_page_is_told_whether_the_form_is_sent_by_itself(self) -> None:
        self.on("win32")
        for more, wanted in (({}, (False, False)), ({"auto_submit": True}, (True, False)), ({"auto_submit": True, "adapter_id": "hillstone"}, (True, True))):
            asset = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "web", "scheme": "https", "host": "192.0.2.9", **more}]})["asset"]
            for mode in ("embedded", "external"):
                endpoint = self.open(asset["asset_id"], "web", mode)["endpoint"]
                self.assertEqual((endpoint["auto_submit"], endpoint["auto_submit_eligible"]), wanted, mode)

    def test_an_endpoint_that_has_just_gone_is_not_sent_by_itself(self) -> None:
        self.on("win32")
        asset = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "web", "scheme": "https", "host": "192.0.2.9", "adapter_id": "hillstone", "auto_submit": True}]})["asset"]
        row, _asset = self.ledger.find_endpoint(asset["endpoints"][0]["endpoint_id"])
        with mock.patch.object(self.ledger, "find_endpoint", return_value=(row, {**asset, "endpoints": []})):
            endpoint = self.open(asset["asset_id"], "web")["endpoint"]
        self.assertIs(endpoint["auto_submit"], True)
        self.assertIs(endpoint["auto_submit_eligible"], False)

    def test_a_terminal_opens_in_a_tab_on_both_systems(self) -> None:
        for platform in ("win32", "linux"):
            started = self.on(platform, *self.PROGRAMS)
            for mode in (None, "auto", "embedded"):
                body = self.open(SW, "ssh", mode)
                self.assertEqual((body["mode"], body["asset_id"], body["asset_name"], body["endpoint"]["host"], body["degraded_reason"]),
                                 ("embedded_ssh", SW, "核心", "192.0.2.1", None))
            self.assertEqual(started, [])

    def test_external_is_always_outside(self) -> None:
        started = self.on("win32")
        found = [self.open(asset_id, kind, "external") for asset_id, kind in ((WEB, "web"), (SW, "ssh"), (WIN, "rdp"))]
        self.assertEqual([(body["mode"], body["degraded_reason"]) for body in found], [("external_browser", None), ("external_ssh", None), ("external_rdp", None)])
        self.assertEqual([command[0] for command in started], ["open_url", "launch_ssh", "launch_rdp"])

    def test_rdp_is_outside_in_every_mode(self) -> None:
        started = self.on("linux", *self.PROGRAMS)
        for mode in (None, "auto", "embedded"):
            self.assertEqual(self.open(WIN, "rdp", mode)["mode"], "external_rdp")
        self.assertEqual(len(started), 3)

    def test_auto_goes_outside_and_says_why(self) -> None:
        started = self.on("linux", *self.PROGRAMS, modules=False)
        web, ssh = self.open(WEB, "web"), self.open(SW, "ssh", "auto")
        self.assertEqual((web["mode"], ssh["mode"]), ("external_browser", "external_ssh"))
        self.assertEqual([command[0] for command in started], ["xdg-open", "mate-terminal"])
        self.assertIn("系统浏览器", web["degraded_reason"])
        self.assertIn("wsproto", ssh["degraded_reason"])
        self.assertIn(web["degraded_reason"], web["message"])
        self.assertEqual((web["endpoint"]["endpoint_id"], web["asset_name"]), (self.endpoint(WEB, "web"), "门户"))

    def test_embedded_alone_starts_nothing_else(self) -> None:
        started = self.on("linux", *self.PROGRAMS, modules=False)
        for asset_id, kind in ((WEB, "web"), (SW, "ssh")):
            body = self.open(asset_id, kind, "embedded")
            self.assertEqual(body["mode"], "unavailable")
            self.assertRegex(body["degraded_reason"], "[一-鿿]")
            self.assertIn("外部", body["message"])
        self.assertEqual(started, [])

    def test_wrong_requests(self) -> None:
        self.on("linux", *self.PROGRAMS)
        endpoint_id = self.endpoint(SW, "ssh")
        for change in ({"mode": "window"}, {"mode": None}, {"mode": ["auto"]}, {"mode": ""}, {"url": "http://192.0.2.1/"}, {"password": "x"}, {"endpoint_id": 5}, {"asset_id": 5}):
            response = self.client.post("/api/local/launcher/open", json={"endpoint_id": endpoint_id, **change}, headers=self.hdrs)
            self.assertEqual((response.status_code, response.json()["code"]), (400, "INVALID_INPUT"), change)


# ---------------------------------------------------------------------- what the installers hold
class RequirementTests(unittest.TestCase):
    def test_the_terminal_and_nothing_older(self) -> None:
        lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("wsproto>=1.3.2,<2", lines)
        self.assertIn("paramiko>=3.4.0", lines)

    def test_pythonnet_is_the_one_that_was_tried(self) -> None:
        # pywebview asks for any version at all: without this line a build would take the newest.
        lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual([line for line in lines if line.startswith("pythonnet")], ['pythonnet==3.2.1; sys_platform == "win32"'])


class BuildSpecTests(unittest.TestCase):
    SOURCE = (ROOT / "build.spec").read_text(encoding="utf-8")

    def analysis(self, platform: str, webview: Path | None) -> dict:
        """What ``build.spec`` hands to PyInstaller, which is not needed for this."""
        import importlib.util

        given: dict = {}
        hooks = types.ModuleType("PyInstaller.utils.hooks")
        hooks.collect_data_files = lambda *_args, **_more: []
        hooks.collect_submodules = lambda *_args, **_more: []
        spec = types.SimpleNamespace(submodule_search_locations=[str(webview)]) if webview else None
        real = importlib.util.find_spec
        with mock.patch.dict(sys.modules, {"PyInstaller": types.ModuleType("PyInstaller"), "PyInstaller.utils": types.ModuleType("PyInstaller.utils"),
                                           "PyInstaller.utils.hooks": hooks}), mock.patch.object(sys, "platform", platform), \
                mock.patch.object(importlib.util, "find_spec", side_effect=lambda name, *args: spec if name == "webview" else real(name, *args)):
            # Our own file from this repository, run as build_portable.spec runs it.
            exec(compile(self.SOURCE.split("# --- outputs ---")[0], "build.spec", "exec"),  # noqa: S102
                 {"SPECPATH": str(ROOT), "Analysis": lambda *_args, **more: given.update(more)})
        return given

    def test_it_can_be_read(self) -> None:
        ast.parse(self.SOURCE)
        self.assertIn("app.session_host.browser_win", self.SOURCE)

    def test_the_terminal_on_every_system(self) -> None:
        for platform in ("linux", "win32"):
            hidden = self.analysis(platform, None)["hiddenimports"]
            self.assertLessEqual({*TERMINAL_MODULES, "paramiko", "app.session_host.ssh_bridge", "app.session_host.ssh_ws"}, set(hidden), platform)

    def test_the_browser_on_windows_only(self) -> None:
        extra = {"app.session_host.browser_win", "clr", "clr_loader", "pythonnet"}
        self.assertLessEqual(extra, set(self.analysis("win32", None)["hiddenimports"]))
        self.assertFalse({"clr", "clr_loader", "pythonnet"} & set(self.analysis("linux", None)["hiddenimports"]))

    def test_webview2_files_go_where_pywebview_looks_for_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "webview"
            names = ("lib/Microsoft.Web.WebView2.Core.dll", "lib/Microsoft.Web.WebView2.WinForms.dll", "lib/runtimes/win-x64/native/WebView2Loader.dll", "lib/other.txt")
            for name in names:
                (package / name).parent.mkdir(parents=True, exist_ok=True)
                (package / name).write_bytes(b"x")
            datas = {(Path(source).name, Path(where).as_posix()) for source, where in self.analysis("win32", package)["datas"]}
            self.assertLessEqual({("Microsoft.Web.WebView2.Core.dll", "webview/lib"), ("Microsoft.Web.WebView2.WinForms.dll", "webview/lib"),
                                  ("WebView2Loader.dll", "webview/lib/runtimes/win-x64/native")}, datas)
            self.assertFalse([name for name, _where in {(Path(source).name, where) for source, where in self.analysis("linux", package)["datas"]} if "WebView2" in name])
            (package / names[0]).unlink()
            self.assertEqual(sum("WebView2" in source for source, _where in self.analysis("win32", package)["datas"]), 2)  # less is no error

    def test_without_pywebview_there_is_no_fault(self) -> None:
        self.assertFalse([source for source, _where in self.analysis("win32", None)["datas"] if "WebView2" in source])


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "bash build script")
class KylinScriptTests(unittest.TestCase):
    SCRIPT = ROOT / "scripts" / "build_kylin.sh"

    def test_the_syntax(self) -> None:
        self.assertEqual(subprocess.run(["bash", "-n", str(self.SCRIPT)], capture_output=True, text=True, check=False).stderr, "")

    def check(self, spec: str, missing: str = "") -> subprocess.CompletedProcess:
        """Runs the check of the script alone, with a python that lacks one module."""
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            (top / "scripts").mkdir()
            (top / "build.spec").write_text(spec, encoding="utf-8")
            (top / "scripts" / "part.sh").write_text(self.SCRIPT.read_text(encoding="utf-8").split('case "${STAGE}" in')[0] + "\ncheck_terminal_modules\n", encoding="utf-8")
            (top / "bin").mkdir()
            python = top / "bin" / "python"
            python.write_text(f'#!/bin/sh\nfor last; do :; done\n[ "$last" != "{missing}" ]\n')
            python.chmod(0o755)
            return subprocess.run(["bash", str(top / "scripts" / "part.sh")], env={**os.environ, "PATH": f"{top / 'bin'}{os.pathsep}{os.environ['PATH']}"},
                                  capture_output=True, text=True, timeout=60, check=False)

    def test_a_build_without_the_terminal_stops(self) -> None:
        spec = (ROOT / "build.spec").read_text(encoding="utf-8")
        self.assertEqual(self.check(spec).returncode, 0)
        for module in TERMINAL_MODULES:
            for run in (self.check(spec, missing=module), self.check(spec.replace(f'"{module}"', '"x"'))):
                self.assertNotEqual(run.returncode, 0, module)
                self.assertIn(module, run.stderr)

    def test_it_is_checked_before_the_build(self) -> None:
        build = self.SCRIPT.read_text(encoding="utf-8").split("\nbuild() {")[1]
        self.assertLess(build.index("requirements.txt"), build.index("check_terminal_modules"))
        self.assertLess(build.index("check_terminal_modules"), build.index("PyInstaller --clean"))


class VersionTests(unittest.TestCase):
    def test_the_number_is_not_changed_here(self) -> None:
        from app.version import APP_VERSION

        self.assertEqual(APP_VERSION, "4.3.0")


if __name__ == "__main__":
    unittest.main()
