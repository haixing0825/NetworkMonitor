"""V4.4 phase 2: filling in passwords by rule, and the six small faults that phase 1 left. All data here is made up."""
import dataclasses
import http.server
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from app.session_host import autofill_policy as policy
from app.session_host import browser_contract, clipboard, table_reader
from app.utils.ledger_db import _create_tables
from tests.test_v44_session_host_and_vault import ASSET, MASTER, OTHER, HostCase

CSV = "名称,密码\nx,pw-file\n".encode()
DPAPI_MESSAGE = "Windows 本机快捷解锁加密失败，请检查当前 Windows 账户凭据服务。"
DPAPI_UNLOCK_MESSAGE = "Windows 本机快捷解锁解密失败，请改用主密码解锁。"


class MinorTests(HostCase):
    """What phase 1 left open."""

    def setUp(self) -> None:
        super().setUp()
        self.init()

    # ---- 1: an upload that is being read while the vault is locked
    def test_a_file_read_while_the_vault_was_locked_is_not_kept(self) -> None:
        for lock in (self.host.vault.lock, self.host.system_locked):
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            real = table_reader.open_table

            def slow(raw: bytes, name: str, lock=lock, real=real):
                table = real(raw, name)
                lock()
                return table

            with mock.patch.object(table_reader, "open_table", slow):
                self.refused(423, "VAULT_LOCKED", "POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})
            self.assertIsNone(self.host.imports._staged)

    def test_locked_and_opened_again_while_the_file_was_read_is_still_a_lock(self) -> None:
        real = table_reader.open_table

        def slow(raw: bytes, name: str):
            self.host.vault.lock()
            self.host.vault.unlock(MASTER)
            return real(raw, name)

        with mock.patch.object(table_reader, "open_table", slow):
            self.refused(423, "VAULT_LOCKED", "POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})
        self.assertIsNone(self.host.imports._staged)
        self.ok("POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})

    # ---- 2: a backup that is opened while the vault is locked
    def backup(self) -> bytes:
        self.put()
        return self.send("POST", "/vault/backup", {"backup_password": "backup-password", "master_password": MASTER}).content

    def inspect(self, raw: bytes, status: int = 200) -> dict:
        return self.ok("POST", "/vault/restore/inspect", status=status, content=raw, headers={"X-NM-Backup-Password": "backup-password"})

    def test_a_locked_vault_opens_no_backup(self) -> None:
        raw = self.backup()
        self.ok("POST", "/vault/lock", {})
        with mock.patch("app.session_host.backup_file.unpack") as unpack:
            self.assertEqual(self.inspect(raw, 423)["code"], "VAULT_LOCKED")
            unpack.assert_not_called()
        self.assertEqual(self.host._restores, {})

    def test_a_backup_opened_while_the_vault_was_locked_is_not_kept(self) -> None:
        raw = self.backup()
        real = self.host.vault.inspect

        def slow(content):
            self.host.vault.lock()
            return real(content)

        with mock.patch.object(self.host.vault, "inspect", slow):
            self.assertEqual(self.inspect(raw, 423)["code"], "VAULT_LOCKED")
        self.assertEqual(self.host._restores, {})

    # ---- 3: no program for the clipboard
    def test_without_a_program_for_the_clipboard_nothing_is_tried_again(self) -> None:
        with mock.patch.dict("os.environ", {"DISPLAY": "", "WAYLAND_DISPLAY": ""}), mock.patch.object(clipboard.threading, "Timer") as timer:
            for backend in (clipboard.LinuxClipboard(), clipboard.Backend()):
                guard = clipboard.ClipboardGuard(backend)
                with self.assertRaises(clipboard.ClipboardError):
                    guard.copy("pw-one")
                timer.assert_not_called()
                guard.clear()  # there is nothing of ours to clear
                self.assertEqual(guard._ours, [])

    def test_a_program_that_goes_away_ends_the_clearing_too(self) -> None:
        with mock.patch.object(clipboard.threading, "Timer") as timer:
            guard = clipboard.ClipboardGuard(self.board)
            guard.copy("pw-one")
            with mock.patch.object(self.board, "clear_if", side_effect=clipboard.ClipboardUnavailable("weg")):
                timer.call_args.args[1](*timer.call_args.kwargs["args"])
            self.assertEqual(timer.call_count, 1)

    # ---- 4: Windows refuses to keep the key
    def test_windows_refusing_to_keep_the_key_is_said_plainly(self) -> None:
        with mock.patch("app.session_host.dpapi.available", return_value=True):
            with mock.patch("app.session_host.dpapi.protect", side_effect=OSError(5, "CryptProtectData")):
                answer = self.refused(500, "DPAPI_FAILED", "PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})
            self.assertEqual(answer["detail"]["message"], DPAPI_MESSAGE)
            self.assertFalse(self.ok("GET", "/vault/status")["dpapi_enabled"])
            with mock.patch("app.session_host.dpapi.protect", return_value=b"blob"):
                self.ok("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})
            self.ok("POST", "/vault/lock", {})
            with mock.patch("app.session_host.dpapi.unprotect", side_effect=OSError(5, "CryptUnprotectData")):
                self.assertEqual(self.refused(500, "DPAPI_FAILED", "POST", "/vault/unlock", {})["detail"]["message"], DPAPI_UNLOCK_MESSAGE)
            self.assertEqual(self.ok("GET", "/vault/status")["state"], "locked")
            self.assertEqual(self.ok("POST", "/vault/unlock", {"master_password": MASTER})["state"], "unlocked")  # as the text says

    # ---- 5: what a killed copy left behind
    def test_unfinished_copies_are_removed(self) -> None:
        folder = self.data / "ledger-backups"

        def leave(name: str) -> None:
            (folder / name).mkdir(parents=True)
            (folder / name / "vault.db").write_bytes(b"x")

        leave(".vault-tmp-0123456789ab")
        leave(".ledger-tmp-1")  # the ledger's own
        leave("vault-20260101-000000-000000-before-restore")
        self.host.close()
        self.boot()
        kept = {".ledger-tmp-1", "vault-20260101-000000-000000-before-restore"}
        self.assertEqual({path.name for path in folder.iterdir()}, kept)
        leave(".vault-tmp-ffffffffffff")
        self.host.close()
        self.assertEqual({path.name for path in folder.iterdir()}, kept)

    # ---- 6: one count for all that asks for the master password while the vault is open
    def test_all_doors_of_an_open_vault_share_one_count(self) -> None:
        self.put()
        wrong = "wrong password"
        doors = (("POST", "/vault/master-password", {"current_password": wrong, "new_password": OTHER}),
                 ("POST", "/vault/sets/s1/slots/A/reveal", {"master_password": wrong}),
                 ("POST", "/vault/backup", {"backup_password": "backup-password", "master_password": wrong}),
                 ("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": wrong}))
        with mock.patch("app.session_host.dpapi.available", return_value=True):
            for door in (*doors, doors[0]):
                self.refused(403, "WRONG_PASSWORD", *door)
            for door in doors:
                self.refused(429, "RETRY_LATER", *door)
            right = {"current_password": MASTER, "new_password": OTHER}
            self.refused(429, "RETRY_LATER", "POST", "/vault/master-password", right)
            self.clock.now += 30
            self.ok("POST", "/vault/master-password", right)

    def test_a_locked_vault_has_one_count_too(self) -> None:
        self.ok("POST", "/vault/lock", {})
        for _ in range(3):
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/unlock", {"master_password": "wrong password"})
        for _ in range(2):
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/master-password", {"current_password": "wrong password", "new_password": OTHER})
        self.refused(429, "RETRY_LATER", "POST", "/vault/unlock", {"master_password": MASTER})


HERE = "https://192.0.2.1"
GENERIC = policy.BUILTIN_ADAPTERS["generic_password"]
FORM = policy.FormSnapshot(password_fields=1, username_fields=1, same_origin_action=True, captcha=False)


def context(**more) -> policy.GateContext:
    return policy.GateContext(**{"vault_unlocked": True, "expected_origin": HERE, "actual_url": HERE + "/login", "cert_state": policy.CERT_PINNED, "user_triggered": True, **more})


class GateTests(unittest.TestCase):
    """The lines of defence before a password goes into a page."""

    def gate(self, form=FORM, adapter=GENERIC, **more) -> policy.GateDecision:
        return policy.evaluate_autofill_gate(context(**more), adapter, form)

    def blocked(self, state: str, code: str, form=FORM, adapter=GENERIC, **more) -> None:
        decision = self.gate(form, adapter, **more)
        self.assertEqual((decision.allowed, decision.state, decision.code), (False, state, code))
        self.assertTrue(decision.message)
        with self.assertRaises(ValueError):  # and there is no script with the password in it either
            policy.build_atomic_fill_js(decision, adapter, "admin", "pw-secret", submit=True)

    def test_all_is_well(self) -> None:
        self.assertTrue(self.gate().allowed)
        self.assertTrue(self.gate(None).allowed)  # before the page has been looked at
        self.assertTrue(self.gate(cert_state=policy.CERT_TRUSTED).allowed)
        self.assertTrue(self.gate(actual_url="https://192.0.2.1:443/a?b#c", redirect_chain=(HERE + "/", HERE + ":443/x")).allowed)

    def test_0_a_locked_vault(self) -> None:
        self.blocked(policy.VAULT_LOCKED, "VAULT_LOCKED", vault_unlocked=False)

    def test_1_the_very_same_origin(self) -> None:
        for url in ("http://192.0.2.1/login", "https://192.0.2.1:8443/login", "https://192.0.2.2/login", "https://192.0.2.1.evil.example/", "https://evil.example/https://192.0.2.1/",
                    "https://192.0.2.1@evil.example/", "about:blank", "data:text/html,x", "javascript:0", "", "https://"):
            self.blocked(policy.FORM_UNRECOGNIZED, "ORIGIN_MISMATCH", actual_url=url)

    def test_2_no_way_round_by_another_origin(self) -> None:
        for chain in ((HERE + "/", "https://evil.example/", HERE + "/login"), ("http://192.0.2.1/",), ("nonsense",)):
            self.blocked(policy.FORM_UNRECOGNIZED, "CROSS_ORIGIN_REDIRECT", redirect_chain=chain)

    def test_3_plain_http_only_where_the_device_says_so(self) -> None:
        plain = {"expected_origin": "http://192.0.2.1", "actual_url": "http://192.0.2.1/login", "cert_state": policy.CERT_UNKNOWN}
        self.blocked(policy.HTTP_PLAINTEXT_WARN, "HTTP_AUTOFILL_DISABLED", **plain)
        for almost in (1, "true", None):
            self.blocked(policy.HTTP_PLAINTEXT_WARN, "HTTP_AUTOFILL_DISABLED", allow_http_autofill=almost, **plain)
        allowed = self.gate(allow_http_autofill=True, **plain)
        self.assertEqual((allowed.allowed, allowed.state, allowed.warnings), (True, policy.HTTP_PLAINTEXT_WARN, (policy.HTTP_PLAINTEXT_WARN,)))
        self.assertEqual(self.gate(allow_http_autofill=True).warnings, ())  # HTTPS is not worse for it

    def test_4_the_certificate_first(self) -> None:
        self.blocked(policy.TLS_SELF_SIGNED_FIRST, "CERT_NOT_TRUSTED", cert_state=policy.CERT_FIRST_VISIT)
        self.blocked(policy.TLS_SELF_SIGNED_FIRST, "CERT_NOT_TRUSTED", cert_state=policy.CERT_UNKNOWN)
        self.blocked(policy.TLS_SELF_SIGNED_FIRST, "CERT_NOT_TRUSTED", cert_state="whatever")
        self.blocked(policy.TLS_FINGERPRINT_CHANGED, "CERT_CHANGED", cert_state=policy.CERT_CHANGED)
        a, b = "ab" * 32, "cd" * 32
        for pinned, seen, system, wanted in ((None, a, True, policy.CERT_TRUSTED), (None, a, False, policy.CERT_FIRST_VISIT), (a, a, False, policy.CERT_PINNED),
                                             (a, a.upper(), False, policy.CERT_PINNED), (a, b, False, policy.CERT_CHANGED), (a, b, True, policy.CERT_CHANGED),
                                             (None, "", True, policy.CERT_UNKNOWN), (a, "", False, policy.CERT_UNKNOWN)):
            self.assertEqual(policy.classify_certificate(pinned, seen, system_trusted=system), wanted, (pinned, seen, system))

    def test_5_only_the_page_itself(self) -> None:
        inside = dataclasses.replace(FORM, frame=policy.FRAME_SAME_ORIGIN)
        self.blocked(policy.FORM_UNRECOGNIZED, "IFRAME_NOT_ALLOWED", inside)
        iframes = policy.validate_adapter_config({**GENERIC, "allow_same_origin_iframe": True})
        self.assertTrue(self.gate(inside, iframes).allowed)
        for frame in (policy.FRAME_CROSS_ORIGIN, "?"):
            self.blocked(policy.FORM_UNRECOGNIZED, "CROSS_ORIGIN_IFRAME", dataclasses.replace(FORM, frame=frame), iframes)

    def test_6_one_password_field_one_account_and_an_action_that_stays_here(self) -> None:
        for wrong in ({"password_fields": 0}, {"password_fields": 2}, {"username_fields": 0}, {"same_origin_action": False}):
            self.blocked(policy.FORM_UNRECOGNIZED, "FORM_UNRECOGNIZED", dataclasses.replace(FORM, **wrong))

    def test_7_only_when_somebody_has_clicked(self) -> None:
        self.blocked(policy.DETECTING_FORM, "USER_ACTION_REQUIRED", user_triggered=False)


class MachineTests(unittest.TestCase):
    def test_there_are_ten_states_and_each_has_a_text(self) -> None:
        self.assertEqual(set(policy.BANNERS), {"VAULT_LOCKED", "TLS_SELF_SIGNED_FIRST", "TLS_FINGERPRINT_CHANGED", "HTTP_PLAINTEXT_WARN", "DETECTING_FORM", "FILLED_WAIT_SUBMIT",
                                               "FILLED_WAIT_CAPTCHA", "LOGIN_SUCCEEDED", "LOGIN_FAILED_AUTH", "FORM_UNRECOGNIZED"})
        self.assertTrue(all(banner["message"] and banner["level"] in ("info", "success", "warning", "danger") for banner in policy.BANNERS.values()))
        self.assertEqual(set(policy.EVENTS.values()) | {policy.DETECTING_FORM}, set(policy.BANNERS))

    def walk(self, *events: str) -> str:
        machine = policy.AutofillMachine()
        machine.begin()
        for event in events:
            machine.apply(event)
        return machine.state

    def test_the_ways_through(self) -> None:
        for events, wanted in (((), policy.DETECTING_FORM), (("filled",), policy.FILLED_WAIT_SUBMIT), (("captcha",), policy.FILLED_WAIT_CAPTCHA),
                               (("filled", "login_succeeded"), policy.LOGIN_SUCCEEDED), (("captcha", "login_failed"), policy.LOGIN_FAILED_AUTH),
                               (("filled", "uncertain"), policy.LOGIN_FAILED_AUTH), (("filled", "uncertain", "confirmed_by_user"), policy.LOGIN_SUCCEEDED),
                               (("filled", "login_failed", "login_succeeded"), policy.LOGIN_FAILED_AUTH), (("login_succeeded",), policy.DETECTING_FORM),
                               (("form_unrecognized",), policy.FORM_UNRECOGNIZED), (("http_blocked",), policy.HTTP_PLAINTEXT_WARN),
                               (("filled", "vault_locked", "filled", "tls_trusted"), policy.VAULT_LOCKED), (("vault_locked", "vault_unlocked"), policy.DETECTING_FORM),
                               (("tls_first_visit", "filled", "vault_unlocked"), policy.TLS_SELF_SIGNED_FIRST), (("tls_first_visit", "tls_trusted"), policy.DETECTING_FORM),
                               (("tls_first_visit", "tls_changed", "tls_first_visit"), policy.TLS_FINGERPRINT_CHANGED), (("tls_changed", "tls_trusted"), policy.DETECTING_FORM)):
            self.assertEqual(self.walk(*events), wanted, events)
        with self.assertRaises(ValueError):
            policy.AutofillMachine().apply("whatever")

    def test_one_click_is_one_submit(self) -> None:
        machine = policy.AutofillMachine()
        self.assertFalse(machine.take_submit())  # nobody has clicked
        self.assertTrue(machine.begin())
        self.assertEqual([machine.take_submit() for _ in range(3)], [True, False, False])
        machine.begin()
        machine.reloaded()
        self.assertFalse(machine.take_submit())
        for event in ("captcha", "login_failed", "uncertain", "vault_locked"):
            machine = policy.AutofillMachine()
            machine.begin()
            machine.apply("filled")
            machine.apply(event)
            self.assertFalse(machine.take_submit(), event)

    def test_a_click_does_not_help_against_a_lock_or_a_certificate(self) -> None:
        for event in ("vault_locked", "tls_first_visit", "tls_changed"):
            machine = policy.AutofillMachine()
            machine.apply(event)
            state = machine.state
            self.assertFalse(machine.begin())
            self.assertEqual((machine.state, machine.take_submit()), (state, False))

    def test_only_a_clear_sign_is_a_success(self) -> None:
        seen = policy.Observation
        for observation, wanted in ((seen(success_signal=True), "login_succeeded"), (seen(success_signal=True, password_visible=True), None),
                                    (seen(success_signal=True, failure_signal=True), "login_failed"), (seen(failure_signal=True), "login_failed"),
                                    (seen(navigated=True), None), (seen(navigated=True, timed_out=True), "uncertain"), (seen(timed_out=True), "uncertain"),
                                    (seen(success_signal=True, same_origin=False), "uncertain"), (seen(), None)):
            self.assertEqual(policy.judge_login(observation), wanted, observation)


class AdapterTests(unittest.TestCase):
    def test_the_ones_that_come_along(self) -> None:
        self.assertEqual(set(policy.BUILTIN_ADAPTERS), {"generic_password", "generic_captcha", "huawei_usg", "h3c_secpath", "sangfor_af", "qianxin_wangshen", "topsec", "hillstone"})
        for name, adapter in policy.BUILTIN_ADAPTERS.items():
            self.assertEqual((adapter["id"], policy.validate_adapter_config(adapter)), (name, adapter))
            self.assertEqual(json.loads(json.dumps(adapter)), adapter)
            self.assertFalse(adapter["allow_same_origin_iframe"])
        for name in ("huawei_usg", "h3c_secpath", "sangfor_af", "qianxin_wangshen", "topsec", "hillstone"):
            self.assertTrue(policy.BUILTIN_ADAPTERS[name]["success"]["selector_present"] and policy.BUILTIN_ADAPTERS[name]["failure"]["text_contains"], name)
        self.assertFalse(any(policy.BUILTIN_ADAPTERS["generic_password"]["success"].values()))  # there only the user can tell

    def test_no_template_that_comes_along_clicks_just_any_button(self) -> None:
        for name, adapter in policy.BUILTIN_ADAPTERS.items():
            self.assertFalse({"button", "input", '[type="button"]', 'input[type="button"]'} & set(adapter["selectors"]["submit"]), name)

    def test_no_template_can_bring_a_script(self) -> None:
        for text in ("<script>alert(1)</script>", "< SCRIPT", "javascript:alert(1)", "JaVa\tScript:x", "ｊavascript:x", "eval(x)", "Function('x')", "new Function", "x onclick=alert(1)",
                     "img[onerror=x]", "a[onclick*=logout]", "ONLOAD = x", "\\6a avascript:x", "x\x00y", "vbscript:x", "data:text/html,x", "setTimeout(x)", "a" * 301, "", "  "):
            for config in ({"id": "x", "selectors": {"password": [text]}}, {"id": "x", "name": text}, {"id": "x", "failure": {"text_contains": [text]}},
                           {"id": "x", "success": {"selector_present": [text]}}):
                with self.assertRaises(policy.AdapterError, msg=(text, config)):
                    policy.validate_adapter_config(config)

    def test_only_known_names_and_kinds(self) -> None:
        for config in (None, [], "x", {}, {"id": "a b"}, {"id": 1}, {"id": "x", "script": "x"}, {"id": "x", "selectors": {"onclick": ["a"]}}, {"id": "x", "selectors": {"password": "a"}},
                       {"id": "x", "selectors": {"password": [1]}}, {"id": "x", "selectors": {"password": ["a"] * 21}}, {"id": "x", "selectors": []}, {"id": "x", "allow_same_origin_iframe": 1},
                       {"id": "x", "allow_same_origin_iframe": "true"}, {"id": "x", "success": {"url_contains": ["/index"]}}, {"id": "x", 1: 2}, {"id": "x", "success": {"navigated": True}}):
            with self.assertRaises(policy.AdapterError, msg=config):
                policy.validate_adapter_config(config)
        made = policy.validate_adapter_config({"id": "mine", "selectors": {"password": ["form > input[type=password]"]}})
        self.assertEqual((made["selectors"]["password"], made["selectors"]["username"], made["allow_same_origin_iframe"]), (["form > input[type=password]"], GENERIC["selectors"]["username"], False))
        self.assertEqual(policy.validate_adapter_config(made), made)


class FlowTests(unittest.TestCase):
    """The steps in their order, with a page that answers as told."""

    def run_flow(self, answers: list, *, contexts: list | None = None, submit: bool = True, adapter=GENERIC, machine=None):
        self.scripts: list[str] = []
        self.asked = 0
        contexts = contexts or [context()]

        def run_script(script: str):
            self.scripts.append(script)
            return answers.pop(0)

        def credential() -> tuple[str, str]:
            self.asked += 1
            return "admin", "pw-secret"

        def now() -> policy.GateContext:
            return contexts.pop(0) if len(contexts) > 1 else contexts[0]

        self.machine = machine or policy.AutofillMachine()
        return policy.run_autofill(self.machine, now, adapter, credential, run_script, submit=submit)

    FOUND = {"ok": True, "code": "FORM_FOUND", "password_fields": 1, "username_fields": 1, "same_origin_action": True, "captcha": False, "frame": "top"}

    def test_found_filled_and_sent_once(self) -> None:
        result = self.run_flow([self.FOUND, {"ok": True, "code": "SUBMITTED", "submitted": True}])
        self.assertEqual((result.state, result.submitted, result.move_focus), (policy.FILLED_WAIT_SUBMIT, True, False))
        self.assertNotIn("pw-secret", self.scripts[0])
        self.assertIn("pw-secret", self.scripts[1])
        self.assertIn('"submit":true', self.scripts[1])
        self.assertFalse(self.machine.take_submit())
        self.assertNotIn("pw-secret", repr(result) + json.dumps(result.to_dict()))

    def test_a_captcha_stops_the_sending(self) -> None:
        result = self.run_flow([{**self.FOUND, "captcha": True}, {"ok": True, "code": "WAIT_CAPTCHA", "submitted": False}])
        self.assertEqual((result.state, result.submitted, result.move_focus), (policy.FILLED_WAIT_CAPTCHA, False, True))
        self.assertIn('"submit":false', self.scripts[1])

    def test_without_a_button_that_is_surely_the_right_one_the_user_clicks(self) -> None:
        result = self.run_flow([self.FOUND, {"ok": True, "code": "FILLED", "submitted": False}])
        self.assertEqual((result.state, result.code, result.submitted), (policy.FILLED_WAIT_SUBMIT, "FILLED", False))

    def test_nothing_is_taken_from_the_vault_for_a_page_that_is_not_right(self) -> None:
        for answer in ({**self.FOUND, "password_fields": 2}, {"ok": False, "code": "ORIGIN_MISMATCH"}, None, "x", {}, {"ok": True}, {**self.FOUND, "password_fields": "1"}):
            result = self.run_flow([answer])
            self.assertEqual((result.state, self.asked, len(self.scripts)), (policy.FORM_UNRECOGNIZED, 0, 1), answer)
        result = self.run_flow([], contexts=[context(cert_state=policy.CERT_CHANGED)])
        self.assertEqual((result.state, self.asked, self.scripts), (policy.TLS_FINGERPRINT_CHANGED, 0, []))

    def test_what_changes_on_the_way_counts(self) -> None:
        result = self.run_flow([self.FOUND], contexts=[context(), context(actual_url="https://evil.example/")])
        self.assertEqual((result.state, result.code, self.asked), (policy.FORM_UNRECOGNIZED, "ORIGIN_MISMATCH", 0))
        result = self.run_flow([self.FOUND, {"ok": False, "code": "ORIGIN_MISMATCH"}])
        self.assertEqual((result.state, result.submitted), (policy.FORM_UNRECOGNIZED, False))

    def test_an_answer_that_was_lost_is_not_a_reason_to_send_again(self) -> None:
        result = self.run_flow([self.FOUND, None])
        self.assertEqual((result.state, result.code, result.submitted), (policy.LOGIN_FAILED_AUTH, "RESULT_UNKNOWN", True))
        self.assertFalse(self.machine.take_submit())

    def test_a_page_that_was_loaded_again_meanwhile_is_not_sent(self) -> None:
        machine = policy.AutofillMachine()
        scripts: list[str] = []

        def run_script(script: str) -> dict:
            scripts.append(script)
            machine.reloaded()
            return self.FOUND if len(scripts) == 1 else {"ok": True, "code": "FILLED", "submitted": False}

        result = policy.run_autofill(machine, context, GENERIC, lambda: ("admin", "pw-secret"), run_script, submit=True)
        self.assertIn('"submit":false', scripts[1])
        self.assertEqual((result.state, result.submitted), (policy.FILLED_WAIT_SUBMIT, False))

    def test_the_warning_about_http_stays(self) -> None:
        plain = context(expected_origin="http://192.0.2.1", actual_url="http://192.0.2.1/", allow_http_autofill=True)
        result = self.run_flow([self.FOUND, {"ok": True, "code": "FILLED", "submitted": False}], contexts=[plain], submit=False)
        self.assertEqual((result.state, result.warnings, result.submitted), (policy.FILLED_WAIT_SUBMIT, (policy.HTTP_PLAINTEXT_WARN,), False))

    def test_a_locked_state_is_not_clicked_away(self) -> None:
        machine = policy.AutofillMachine()
        machine.apply("tls_changed")
        result = self.run_flow([], machine=machine)
        self.assertEqual((result.state, self.scripts), (policy.TLS_FINGERPRINT_CHANGED, []))


CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")


@unittest.skipUnless(CHROME, "needs Chrome or Chromium")
class RealPageTests(unittest.TestCase):
    """The scripts in a real browser, on pages that are made up and served on 127.0.0.1."""

    LOGIN = '<form method="post" action="/login">{more}<input name="username"><input type="password" name="pw"><button type="submit">登录</button></form>'

    def setUp(self) -> None:
        self.pages: dict[str, str] = {}
        self.posts: list[tuple[str, str]] = []
        case = self

        class Pages(http.server.BaseHTTPRequestHandler):
            def _send(self, body: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self) -> None:
                self._send(case.pages.get(self.path.partition("?")[0], ""))

            def do_POST(self) -> None:
                case.posts.append((self.path, self.rfile.read(int(self.headers["Content-Length"])).decode()))
                self._send("<p>sent</p>")

            def log_message(self, *_args) -> None:
                pass

        self.servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Pages) for _ in range(2)]
        for server in self.servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.origin, self.other = (f"http://127.0.0.1:{server.server_port}" for server in self.servers)

    def fill(self, body: str, *, adapter=GENERIC, submit: bool = False, origin: str = "", password: str = 'p"w\\</script>é\u2028x', script: str = "", tail: str = "") -> tuple[dict, str]:
        """The answer of the script, and the page as it is then."""
        origin = origin or self.origin
        decision = policy.evaluate_autofill_gate(policy.GateContext(True, origin, origin + "/", allow_http_autofill=True, user_triggered=True), adapter, FORM)
        script = script or policy.build_atomic_fill_js(decision, adapter, "admin", password, submit=submit)
        self.pages["/"] = (f'<!DOCTYPE html><meta charset="utf-8"><body>{body}<pre id="answer"></pre><script>window.addEventListener("load", function () {{'
                           f'var found = {script}; document.getElementById("answer").textContent = JSON.stringify(found);{tail}}});</script></body>')
        with tempfile.TemporaryDirectory() as profile:
            page = subprocess.run([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run", "--disable-background-networking", f"--user-data-dir={profile}",
                                   "--virtual-time-budget=2000", "--dump-dom", self.origin + "/"], capture_output=True, text=True, timeout=60).stdout
        answer = re.search(r'<pre id="answer">(.*?)</pre>', page, re.DOTALL)
        return json.loads(answer[1]) if answer and answer[1] else {}, page

    SHOW = 'document.title = [].map.call(document.querySelectorAll("input"), function (e) { return e.value; }).join("|");'

    def test_it_fills_and_waits(self) -> None:
        answer, page = self.fill(self.LOGIN.format(more=""), tail=self.SHOW)
        self.assertEqual((answer["ok"], answer["code"], answer["submitted"]), (True, "FILLED", False))
        self.assertEqual(self.posts, [])
        import html
        self.assertEqual(html.unescape(re.search(r"<title>(.*?)</title>", page, re.DOTALL)[1]), 'admin|p"w\\</script>é\u2028x')

    def test_it_sends_once(self) -> None:
        self.fill(self.LOGIN.format(more=""), submit=True, password="pw-one")
        self.assertEqual(self.posts, [("/login", "username=admin&pw=pw-one")])

    def test_a_captcha_stops_it(self) -> None:
        for more in ('<input name="captcha">', '<input placeholder="请输入验证码">'):
            answer, page = self.fill(self.LOGIN.format(more=more.replace("<input", '<input data-is="captcha"')), submit=True, tail='document.title = document.activeElement.dataset.is;')
            self.assertEqual((answer["code"], answer["submitted"], self.posts), ("WAIT_CAPTCHA", False, []))
            self.assertIn("<title>captcha</title>", page)  # ready to be typed
        # One that comes up only while the account is typed.
        late = self.LOGIN.format(more="").replace('name="username"', 'name="username" oninput="document.getElementById(\'v\').style.display=\'block\'"')
        answer, _ = self.fill(late + '<input id="v" name="vcode" style="display:none">', submit=True)
        self.assertEqual((answer["code"], self.posts), ("WAIT_CAPTCHA", []))

    def try_all(self, bodies: list[str], *, probe: bool = False, adapter=GENERIC) -> list[dict]:
        """One page after the other in one browser: the answer, what was clicked by the script, and where the keyboard is."""
        decision = policy.evaluate_autofill_gate(policy.GateContext(True, self.origin, self.origin + "/", allow_http_autofill=True, user_triggered=True), adapter, FORM)
        script = policy.build_probe_js(adapter, self.origin, allow_http=True) if probe else policy.build_atomic_fill_js(decision, adapter, "admin", "pw-one", submit=True)
        pages = json.dumps(bodies).replace("<", "\\u003c")
        found, _ = self.fill('<div id="stage"></div>', script=(
            f'{pages}.map(function (body) {{ var clicked = []; document.onclick = function (e) {{ clicked.push(e.target.dataset.is || "?"); }}; document.onsubmit = function () {{ return false; }};'
            f'document.getElementById("stage").innerHTML = body; var answer = {script}; return {{answer: answer, clicked: clicked, focus: document.activeElement.dataset.is || ""}}; }})'))
        self.assertEqual((len(found), self.posts), (len(bodies), []))
        return found

    CODES = ("captcha", "code", "yzm", "randcode", "validatecode", "verifycode", "vcode", "checkcode", "authcode", "kaptcha", "seccode", "smsCode", "sms", "otp", "totp", "token", "LoginToken")

    def test_fields_for_a_code_are_known_by_their_name(self) -> None:
        # Outside of the form, so that only the name tells.
        fields = [f'<input {attribute}="{word}">' for word in self.CODES for attribute in ("name", "id", "placeholder")]
        fields += [f'<input placeholder="{text}">' for text in ("请输入验证码", "校验码", "动态口令", "短信口令")]
        for field, found in zip(fields, self.try_all([self.LOGIN.format(more="") + field for field in fields], probe=True), strict=True):
            self.assertEqual((found["answer"]["username_fields"], found["answer"]["captcha"]), (1, True), field)

    def test_an_account_or_a_password_is_not_taken_for_a_code(self) -> None:
        login = self.LOGIN.format(more="")
        pages = [login.replace('name="username"', other) for other in ('name="account"', 'name="userAccount"', 'name="usercode"', 'name="accountToken"', 'id="usercode"', 'name="user" placeholder="User code"', 'name="code" placeholder="请输入账号"')]
        pages += [login.replace('name="pw"', 'name="passcode"'), login.replace('name="pw"', 'id="tokenPassword"'), login + '<input type="hidden" name="csrf_token">',
                  login + '<input type="checkbox" name="keep_token">']
        for page, found in zip(pages, self.try_all(pages), strict=True):
            self.assertEqual((found["answer"]["code"], found["answer"]["submitted"]), ("SUBMITTED", True), page)

    def test_a_code_is_not_taken_for_the_account(self) -> None:
        pages = [f'<form><input {field}><input type="password"><button type="submit">登录</button></form>' for field in ('name="code"', 'name="randcode"', 'placeholder="验证码"', 'name="userCaptcha"')]
        for page, found in zip(pages, self.try_all(pages), strict=True):
            self.assertEqual((found["answer"]["ok"], found["answer"]["code"]), (False, "FORM_UNRECOGNIZED"), page)

    def test_any_other_field_that_wants_to_be_typed_in_stops_it(self) -> None:
        """Whatever it is called."""
        asks = [f'<input data-is="more" name="x1"{kind}>' for kind in ("", ' type="text"', ' type="number"', ' type="tel"', ' type="email"', ' type="search"', ' type="whatever"', " readonly")]
        bare = '<div><input name="username"><input type="password">{more}</div><button type="submit">登录</button>'
        elsewhere = '<input data-is="more" form="f" name="x1">' + self.LOGIN.format(more="").replace("<form", '<form id="f"')
        pages = [form.format(more=more) for form in (self.LOGIN, bare) for more in asks] + [elsewhere]
        for page, found in zip(pages, self.try_all(pages), strict=True):
            self.assertEqual((found["answer"]["code"], found["answer"]["submitted"], found["clicked"], found["focus"]), ("WAIT_CAPTCHA", False, [], "more"), page)
        for page, found in zip(pages, self.try_all(pages, probe=True), strict=True):
            self.assertTrue(found["answer"]["captcha"], page)

    def test_what_a_template_calls_a_captcha_is_one_whatever_it_is(self) -> None:
        adapter = policy.validate_adapter_config({"id": "mine", "selectors": {"captcha": ["#slide", "[[", "#robot"]}})  # one that is no selector hides no other
        pages = [self.LOGIN.format(more="") + more for more in ('<div id="slide">&gt;&gt;</div>', '<input type="checkbox" id="robot">', '<input name="yzm">')]
        for page, found in zip(pages, self.try_all(pages, adapter=adapter), strict=True):
            self.assertEqual((found["answer"]["code"], found["answer"]["submitted"], found["clicked"]), ("WAIT_CAPTCHA", False, []), page)

    def test_what_is_not_typed_in_does_not_stop_it(self) -> None:
        pages = [self.LOGIN.format(more=more) for more in ('<input type="hidden" name="x1">', '<input type="checkbox" name="x1">', '<input type="radio" name="x1">', '<input type="reset">',
                                                           '<input type="button" value="?">', '<input name="x1" style="display:none">')]
        pages.append(self.LOGIN.format(more="") + '<form><input name="search"></form>')  # of another form
        for page, found in zip(pages, self.try_all(pages), strict=True):
            self.assertEqual((found["answer"]["code"], found["answer"]["submitted"]), ("SUBMITTED", True), page)

    FIELDS = '<input name="username"><input type="password">'

    def test_only_a_button_for_the_login_is_clicked(self) -> None:
        right = ('<button data-is="b" type="submit">Go</button>', '<input data-is="b" type="submit">', '<button data-is="b">登录</button>', '<button data-is="b" type="button">登 录</button>',
                 '<button data-is="b" type="button">Login</button>', '<button data-is="b" type="button"> Log in </button>', '<button data-is="b" type="button">SIGN IN</button>',
                 '<button data-is="b" type="button">Submit</button>', '<input data-is="b" type="button" value="登录">', '<button data-is="b" type="button">立即登录</button>', '<button data-is="b" type="button" id="btnLogin">→</button>',
                 '<button data-is="b" type="button" name="login">→</button>', '<input data-is="b" type="button" name="doLogin" value="→">')
        beside = '<button type="button" data-is="eye">显示密码</button><button type="button" data-is="lang">EN</button>'
        pages = [form.format(self.FIELDS + beside + button) for form in ("<form>{}</form>", "<div>{}</div>") for button in right]
        for page, found in zip(pages, self.try_all(pages), strict=True):
            self.assertEqual((found["answer"]["code"], found["answer"]["submitted"], found["clicked"]), ("SUBMITTED", True, ["b"]), page)

    def test_no_button_is_clicked_by_guessing(self) -> None:
        wrong = ("", '<button type="button">显示密码</button>', "<button>EN</button>", '<button type="button">×</button>', '<input type="button" value="刷新">', '<button type="button">短信登录</button>', '<button type="button">扫码登录</button>',
                 '<button type="button" id="forgotLoginPassword">忘记密码</button>', '<button type="button" id="login-reset">重置</button>',
                 '<button type="button">登录</button><button type="button">Login</button>')
        pages = [form.format(self.FIELDS + button) for form in ("<form>{}</form>", "<div>{}</div>") for button in wrong]
        pages.append(f'<div>{self.FIELDS}</div><form><input name="q"><button type="submit">搜索</button></form>'.replace('<input name="q">', ""))  # the button of another form
        for page, found in zip(pages, self.try_all(pages), strict=True):
            self.assertEqual((found["answer"]["ok"], found["answer"]["code"], found["answer"]["submitted"], found["clicked"]), (True, "FILLED", False, []), page)

    def test_pages_that_are_not_understood_get_nothing(self) -> None:
        self.pages["/frame"] = "<!DOCTYPE html>" + self.LOGIN.format(more="")
        login = self.LOGIN.format(more="")
        for body in (login.replace("/login", self.other + "/login"), login.replace('type="submit"', f'type="submit" formaction="{self.other}/x"'), login + '<input type="password">',
                     "<p>nothing</p>", '<form><input type="password"></form>', login.replace('type="password"', 'type="password" style="display:none"'), '<iframe src="/frame"></iframe>',
                     f'<base href="{self.other}/">' + login.replace("/login", "login")):
            answer, _ = self.fill(body, submit=True, tail=self.SHOW)
            self.assertEqual((answer["ok"], answer["code"], self.posts), (False, "FORM_UNRECOGNIZED", []), body)

    def test_another_origin_gets_nothing(self) -> None:
        answer, page = self.fill(self.LOGIN.format(more=""), origin="http://192.0.2.1", submit=True, tail=self.SHOW)
        self.assertEqual((answer, self.posts), ({"ok": False, "code": "ORIGIN_MISMATCH", "submitted": False}, []))
        self.assertIn("<title>|</title>", page)

    def test_frames_only_where_the_template_says_so_and_never_of_another_origin(self) -> None:
        self.pages["/frame"] = "<!DOCTYPE html>" + self.LOGIN.format(more="")
        iframes = policy.validate_adapter_config({**GENERIC, "allow_same_origin_iframe": True})
        self.assertEqual(self.fill('<iframe src="/frame"></iframe>', adapter=iframes)[0]["code"], "FILLED")
        self.assertEqual(self.fill(f'<iframe src="{self.other}/frame"></iframe>', adapter=iframes)[0]["code"], "FORM_UNRECOGNIZED")

    def test_looking_only(self) -> None:
        script = policy.build_probe_js(GENERIC, self.origin, allow_http=True)
        answer, _ = self.fill(self.LOGIN.format(more='<input name="captcha">'), script=script)
        self.assertEqual(answer, {"ok": True, "code": "FORM_FOUND", "submitted": False, "password_fields": 1, "username_fields": 1, "same_origin_action": True, "captcha": True, "frame": "top"})

    def test_how_it_went(self) -> None:
        adapter = policy.BUILTIN_ADAPTERS["huawei_usg"]
        script = policy.build_outcome_js(adapter, self.origin)
        for body, wanted in (('<a id="logout">x</a>', (True, False, False)), ("<p>用户名或密码错误</p>" + self.LOGIN.format(more=""), (False, True, True)), ("<p>x</p>", (False, False, False)),
                             ('<a id="logout" style="display:none">x</a>', (False, False, False))):
            answer, _ = self.fill(body, script=script)
            self.assertEqual((answer["success_signal"], answer["failure_signal"], answer["password_visible"]), wanted, body)


class FakeBrowser(browser_contract.NullBrowserController):
    """Notes what it is asked to do."""

    def __init__(self) -> None:
        super().__init__("")
        self.calls: list[tuple] = []

    def status(self) -> dict:
        return {"available": True, "engine": "test", "engine_version": "1", "reason": None}

    def _note(self, name: str, *values) -> dict:
        self.calls.append((name, *values))
        return {"tab_id": "t1"}

    def open_tab(self, request):
        return self._note("open", request)

    def list_tabs(self):
        return {"items": [], "active_tab_id": None}

    def activate(self, tab_id):
        return self._note("activate", tab_id)

    def navigate(self, tab_id, action, url):
        return self._note("navigate", tab_id, action, url)

    def close_tab(self, tab_id):
        self._note("close", tab_id)

    def autofill(self, tab_id, request):
        return self._note("autofill", tab_id, request)

    def tofu_decision(self, tab_id, trust, sha256, accept_change):
        return self._note("tofu", tab_id, trust, sha256, accept_change)

    def set_layout(self, layout):
        self._note("layout", layout)

    def clear_all(self):
        self._note("clear")

    def revoke_cert_pin(self, host_port):
        self._note("revoke", host_port)


class BrowserTests(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.init()
        connection = sqlite3.connect(self.data / "ledger.db")
        self.addCleanup(connection.close)
        self.ledger = connection
        _create_tables(connection)
        connection.execute("INSERT INTO asset (asset_id, name, created_at, updated_at) VALUES (?, '防火墙', '', '')", (ASSET,))
        self.endpoint("web1")
        self.endpoint("plain", scheme="http", port=80, allow_http_autofill=1, adapter_id="mine")
        self.endpoint("ssh1", kind="ssh", scheme="ssh", port=22)
        connection.execute("INSERT INTO login_adapter VALUES ('mine', 'x', '', ?, '')", (json.dumps({"id": "mine", "selectors": {"password": ["#p"]}}),))
        connection.commit()

    def endpoint(self, endpoint_id: str, **more) -> None:
        row = {"endpoint_id": endpoint_id, "asset_id": ASSET, "kind": "web", "scheme": "https", "host": "192.0.2.1", "port": 8443, "path": "/ui", "created_at": "", "updated_at": "", **more}
        self.ledger.execute(f"INSERT INTO login_endpoint ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))

    def browser(self) -> FakeBrowser:
        self.host.browser = FakeBrowser()
        return self.host.browser

    def test_without_webview2(self) -> None:
        self.assertIsInstance(self.host.browser, browser_contract.NullBrowserController)
        status = self.ok("GET", "/browser/status")
        self.assertTrue(status.pop("reason"))
        self.assertEqual(status, {"available": False, "engine": None, "engine_version": None, "tabs_count": 0, "active_tab_id": None, "split_mode": False,
                                  "free_memory_mb": None, "soft_limit": 0, "hard_limit": 0})
        for path, body in (("/tabs", {"asset_id": ASSET, "endpoint_id": "web1"}), ("/tabs", {}), ("/tabs/t1/activate", {}), ("/tabs/t1/navigate", {"action": "reload"}), ("/tabs/t1/close", {}),
                           ("/tabs/t1/autofill", {}), ("/tabs/t1/tofu-decision", {"decision": "trust"}), ("/layout", {})):
            self.refused(501, "EMBEDDED_BROWSER_UNAVAILABLE", "POST", "/browser" + path, body)
        self.assertEqual(self.ok("GET", "/browser/tabs"), {"items": [], "active_tab_id": None})
        self.assertEqual(self.ok("POST", "/browser/clear-all", {}), {"cleared": True})

    def test_what_a_tab_may_do_is_in_the_ledger_not_in_the_request(self) -> None:
        browser = self.browser()
        self.ok("POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "web1", "url": "https://192.0.2.1:8443/other"})
        request = browser.calls[-1][1]
        self.assertEqual((request.url, request.expected_origin, request.allow_http_autofill, request.adapter["id"], request.asset_name),
                         ("https://192.0.2.1:8443/other", "https://192.0.2.1:8443", False, "generic_password", "防火墙"))
        self.ok("POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "plain"})
        request = browser.calls[-1][1]
        self.assertEqual((request.url, request.expected_origin, request.allow_http_autofill, request.adapter["selectors"]["password"]), ("http://192.0.2.1/ui", "http://192.0.2.1", True, ["#p"]))
        self.refused(409, "ENDPOINT_CHANGED", "POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "web1", "url": "https://evil.example/"})
        self.refused(404, "ENDPOINT_NOT_FOUND", "POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "none"})
        self.refused(404, "ENDPOINT_NOT_FOUND", "POST", "/browser/tabs", {"asset_id": "c" * 32, "endpoint_id": "web1"})
        self.refused(400, "INVALID_INPUT", "POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "ssh1"})
        self.ledger.execute("UPDATE login_adapter SET config_json = ?", ('{"id": "mine", "script": "alert(1)"}',))
        self.ledger.commit()
        self.refused(422, "ADAPTER_INVALID", "POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "plain"})

    def test_the_other_calls(self) -> None:
        browser = self.browser()
        sha = "ab" * 32
        for path, body, wanted in (("/tabs/t1/activate", {}, ("activate", "t1")), ("/tabs/t1/navigate", {"action": "back"}, ("navigate", "t1", "back", None)),
                                   ("/tabs/t1/navigate", {"url": "https://192.0.2.1/x"}, ("navigate", "t1", "goto", "https://192.0.2.1/x")),
                                   ("/tabs/t1/autofill", {}, ("autofill", "t1", browser_contract.AutofillRequest(None, "", False))),
                                   ("/tabs/t1/autofill", {"auth_slot": "B", "username": "root", "submit": True}, ("autofill", "t1", browser_contract.AutofillRequest("B", "root", True))),
                                   ("/tabs/t1/tofu-decision", {"decision": "trust", "sha256": sha.upper()}, ("tofu", "t1", True, sha, False)),
                                   ("/tabs/t1/tofu-decision", {"decision": "reject"}, ("tofu", "t1", False, None, False)),
                                   ("/layout", {"x": 1, "y": 2.5, "width": 800, "height": 600}, ("layout", browser_contract.Layout(1, 2.5, 800, 600, True, 1.0)))):
            self.ok("POST", "/browser" + path, body)
            self.assertEqual(browser.calls[-1], wanted)
        self.assertEqual(self.ok("POST", "/browser/tabs/t1/close", {}), {"closed": True})
        self.assertEqual(self.ok("POST", "/browser/clear-all", {}), {"cleared": True})
        count = len(browser.calls)
        for path, body in (("/tabs/t1/navigate", {"url": "javascript:alert(1)"}), ("/tabs/t1/navigate", {"url": "file:///etc/passwd"}), ("/tabs/t1/navigate", {"url": "https://a:b@192.0.2.1/"}),
                           ("/tabs/t1/navigate", {"action": "x"}), ("/tabs/t1/navigate", {}), ("/tabs/t1/autofill", {"auth_slot": "key"}), ("/tabs/t1/autofill", {"submit": 1}),
                           ("/tabs/t1/tofu-decision", {"decision": "trust"}), ("/tabs/t1/tofu-decision", {"decision": "yes", "sha256": sha}),
                           ("/tabs/t1/tofu-decision", {"decision": "trust", "sha256": sha, "accept_change": 1}), ("/layout", {"x": 1}), ("/layout", {"x": 0, "y": 0, "width": -1, "height": 5}),
                           ("/layout", {"x": 0, "y": 0, "width": True, "height": 5})):
            self.refused(400, "INVALID_INPUT", "POST", "/browser" + path, body)
        self.assertEqual(len(browser.calls), count)

    def test_a_field_that_is_not_known_is_refused_and_not_passed_over(self) -> None:
        """Else ``{"slot": "B"}`` would send the password of the slot in use."""
        browser = self.browser()
        tab, trust, place = {"asset_id": ASSET, "endpoint_id": "web1"}, {"decision": "trust", "sha256": "ab" * 32}, {"x": 0, "y": 0, "width": 5, "height": 5}
        for path, body, unknown in (("/tabs", tab, ("allow_http_autofill", "title", "adapter", "slot")), ("/tabs/t1/autofill", {"username": "admin"}, ("slot", "auto_submit", "user_triggered", "password")),
                                    ("/tabs/t1/tofu-decision", trust, ("acceptChange", "fingerprint")), ("/tabs/t1/navigate", {"action": "reload"}, ("force",)),
                                    ("/layout", place, ("bounds", "overlayDepth"))):
            self.ok("POST", "/browser" + path, body)
            count = len(browser.calls)
            for name in unknown:
                answer = self.refused(400, "INVALID_INPUT", "POST", "/browser" + path, {**body, name: "pw-in-the-wrong-place"})
                self.assertNotIn("pw-in-the-wrong-place", json.dumps(answer))
            self.assertEqual(len(browser.calls), count, path)

    PLACE = {"x": 0, "y": 0, "width": 800, "height": 600}

    def test_the_whole_layout(self) -> None:
        browser = self.browser()
        usual = browser_contract.Layout(0, 0, 800, 600)
        self.assertEqual((usual.visible, usual.scale, usual.overlay_depth, usual.dragging, usual.dock_width, usual.split), (True, 1.0, 0, False, 0.0, None))
        for more, wanted in (({}, {}), ({"visible": False, "scale": 1.5, "overlay_depth": 2, "dragging": True, "dock_width": 320.5}, None), ({"overlay_depth": 100, "dock_width": 10000}, None),
                             ({"split": None}, {}), ({"split": True}, None), ({"split": False}, None), ({"split": "t2"}, None), ({"split": {"enabled": True, "tab_id": "t2", "ratio": 0.4}}, None),
                             ({"split": {"enabled": True, "tab_id": None}}, None), ({"split": {"enabled": True, "ratio": 0.1}}, None), ({"split": {"enabled": True, "ratio": 0.9}}, None),
                             ({"split": {"enabled": False, "tab_id": None, "ratio": 0.5}}, {"split": None}), ({"split": {"enabled": False}}, {"split": None})):
            self.ok("POST", "/browser/layout", {**self.PLACE, **more})
            self.assertEqual(browser.calls[-1], ("layout", dataclasses.replace(usual, **(more if wanted is None else wanted))), more)

    def test_a_layout_that_is_not_right(self) -> None:
        browser = self.browser()
        for more in ({"overlay_depth": -1}, {"overlay_depth": 101}, {"overlay_depth": 1.0}, {"overlay_depth": True}, {"overlay_depth": None}, {"dragging": 1}, {"dragging": None}, {"dock_width": -1},
                     {"dock_width": 10001}, {"dock_width": "1"}, {"dock_width": True}, {"split": ""}, {"split": 1}, {"split": []}, {"split": "a b"}, {"split": {}}, {"split": {"tab_id": "t2"}},
                     {"split": {"enabled": 1}}, {"split": {"enabled": True, "tab_id": ""}}, {"split": {"enabled": True, "tab_id": 1}}, {"split": {"enabled": True, "ratio": 0.09}},
                     {"split": {"enabled": True, "ratio": 0.91}}, {"split": {"enabled": True, "ratio": "0.5"}}, {"split": {"enabled": True, "ratio": True}}, {"split": {"enabled": True, "ratio": None}},
                     {"split": {"enabled": True, "left_tab_id": "t1"}}, {"split": {"enabled": False, "right_tab_id": "t1"}}, {"split": {"enabled": False, "ratio": 5}}):
            self.refused(400, "INVALID_INPUT", "POST", "/browser/layout", {**self.PLACE, **more})
        for text in ("NaN", "Infinity", "-Infinity"):  # which Python's JSON lets through
            for name in ('"dock_width": %s', '"split": {"enabled": true, "ratio": %s}'):
                self.refused(400, "INVALID_INPUT", "POST", "/browser/layout", content=('{"x": 0, "y": 0, "width": 1, "height": 1, ' + name % text + "}").encode())
        self.assertEqual(browser.calls, [])

    def test_a_login_without_an_account_is_not_filled_in(self) -> None:
        """It would empty the field that the page has filled itself."""
        self.put("A", "pw-one", username="")
        services = self.host.browser_services
        with mock.patch.object(self.host.vault, "password") as password, self.assertRaises(browser_contract.HostApiError) as refused:
            services.credential(ASSET, "web1", "", "A")
        password.assert_not_called()
        self.assertEqual((refused.exception.status, refused.exception.code), (409, "USERNAME_MISSING"))
        self.assertEqual(services.credential(ASSET, "web1", "root", "A").username, "root")  # the user has said which

    def test_locking_and_leaving_clear_the_browser(self) -> None:
        browser = self.browser()
        for lock in (lambda: self.ok("POST", "/vault/lock", {}), self.host.system_locked, self.host.close):
            browser.calls.clear()
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            lock()
            self.assertIn(("clear",), browser.calls)

    def test_a_browser_that_hangs_or_fails_does_not_keep_the_vault_open(self) -> None:
        browser = self.browser()
        free = threading.Event()
        self.addCleanup(free.set)
        for effect in (lambda: free.wait(20), mock.Mock(side_effect=RuntimeError("x"))):
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            self.ok("POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})
            with mock.patch.object(browser, "clear_all", effect), mock.patch("app.session_host.host.BROWSER_CLEAR_SECONDS", 0.2):
                self.assertEqual(self.ok("POST", "/vault/lock", {})["state"], "locked")
            self.assertIsNone(self.host.imports._staged)

    def test_what_the_windows_part_gets(self) -> None:
        services = self.host.browser_services
        self.put("A", "pw-one")
        self.put("B", "pw-two")
        self.assertEqual(services.credential(ASSET, "web1", "", "B"), browser_contract.Credential("s1", "B", "admin", "pw-two"))
        self.assertNotIn("pw-two", repr(services.credential(ASSET, "web1", "", "B")))
        self.assertEqual(services.certificate_state("192.0.2.1:8443", "ab" * 32, system_trusted=False), policy.CERT_FIRST_VISIT)
        self.assertEqual(services.pins("192.0.2.1:8443"), [])
        services.pin_certificate("192.0.2.1:8443", "ab" * 32, "fw")
        self.assertEqual([(row["host_port"], row["sha256"]) for row in services.pins("192.0.2.1:8443")], [("192.0.2.1:8443", "ab" * 32)])
        self.assertEqual(services.pins("192.0.2.9:8443"), [])
        self.assertEqual(services.certificate_state("192.0.2.1:8443", "ab" * 32, system_trusted=False), policy.CERT_PINNED)
        self.assertEqual(services.certificate_state("192.0.2.1:8443", "cd" * 32, system_trusted=True), policy.CERT_CHANGED)
        with self.assertRaises(browser_contract.HostApiError):  # a changed one only if the user says so
            services.pin_certificate("192.0.2.1:8443", "cd" * 32, "fw")
        services.pin_certificate("192.0.2.1:8443", "cd" * 32, "fw", accept_change=True)
        self.assertTrue(services.vault_unlocked())
        self.host.vault.lock()
        self.assertFalse(services.vault_unlocked())

    # ---- sending the form without a click
    SIGNAL = json.dumps({"id": "signal", "success": {"text_contains": ["系统概览"]}})

    def opened(self, endpoint_id: str) -> browser_contract.TabRequest:
        self.ledger.commit()
        return self.host.browser_services.tab_request({"asset_id": ASSET, "endpoint_id": endpoint_id})

    def test_a_form_is_sent_by_itself_only_where_all_of_it_is_so(self) -> None:
        self.ledger.execute("INSERT INTO login_adapter VALUES ('signal', 'x', '', ?, '')", (self.SIGNAL,))
        self.ledger.execute("INSERT INTO login_adapter VALUES ('generic_captcha', 'x', '', ?, '')", (self.SIGNAL.replace('"signal"', '"generic_captcha"'),))
        for number, (auto_submit, adapter_id, scheme, wanted) in enumerate((
                (1, "huawei_usg", "https", True), (1, "signal", "https", True), (1, "signal", "http", True),
                (0, "huawei_usg", "https", False),  # nobody has turned it on
                (2, "huawei_usg", "https", False),
                (1, None, "https", False), (1, "", "https", False), (1, "generic_password", "https", False),
                (1, "generic_captcha", "https", False),  # a general one, even if the user has given it a signal
                (1, "mine", "https", False),  # does not say what a login looks like that went well
                (1, "gone", "https", False))):  # was deleted: the general one takes its place
            self.endpoint(f"e{number}", scheme=scheme, auto_submit=auto_submit, adapter_id=adapter_id)
            request = self.opened(f"e{number}")
            self.assertIs(request.auto_submit_allowed, wanted, (auto_submit, adapter_id, scheme))
            self.assertEqual(request.adapter_id, adapter_id or "")

    def test_who_says_nothing_allows_nothing(self) -> None:
        request = browser_contract.TabRequest(ASSET, "web1", "x", "https://192.0.2.1/", "https://192.0.2.1", False, {})
        self.assertEqual((request.auto_submit_allowed, request.adapter_id), (False, ""))
        self.assertIs(browser_contract.AutofillRequest(None, "", True).auto_triggered, False)
        self.assertIs(self.opened("web1").auto_submit_allowed, False)

    def test_a_ledger_from_before_the_switch_allows_nothing(self) -> None:
        self.endpoint("old", adapter_id="huawei_usg", auto_submit=1)
        self.assertIs(self.opened("old").auto_submit_allowed, True)
        self.ledger.execute("ALTER TABLE login_endpoint DROP COLUMN auto_submit")
        request = self.opened("old")
        self.assertEqual((request.auto_submit_allowed, request.adapter_id, request.adapter["id"]), (False, "huawei_usg", "huawei_usg"))

    def test_the_page_says_whether_somebody_has_clicked(self) -> None:
        browser = self.browser()
        for body, wanted in (({}, False), ({"auto_triggered": False}, False), ({"auto_triggered": True}, True)):
            self.ok("POST", "/browser/tabs/t1/autofill", {"auth_slot": "A", "username": "root", "submit": True, **body})
            self.assertEqual(browser.calls[-1], ("autofill", "t1", browser_contract.AutofillRequest("A", "root", True, auto_triggered=wanted)))
        count = len(browser.calls)
        for body in ({"auto_triggered": 1}, {"auto_triggered": "true"}, {"auto_triggered": None}, {"auto_submit_allowed": True}, {"auto_triggered": True, "adapter_id": "huawei_usg"}):
            self.refused(400, "INVALID_INPUT", "POST", "/browser/tabs/t1/autofill", body)
        self.refused(400, "INVALID_INPUT", "POST", "/browser/tabs", {"asset_id": ASSET, "endpoint_id": "web1", "auto_submit_allowed": True})
        self.assertEqual(len(browser.calls), count)

    # ---- which password has worked
    def slots(self) -> dict[str, tuple]:
        """Slot: when it was changed, and when it last worked."""
        return {slot: (changed, worked) for slot, changed, worked in self.sql("SELECT slot, changed_at, last_success_at FROM credential_slot WHERE set_id = 's1' AND state = 'active'")}

    def two_slots(self) -> browser_contract.BrowserServices:
        self.put("A", "pw-one")
        self.put("B", "pw-two")
        self.sql("UPDATE credential_slot SET changed_at = '2020-01-01T00:00:00'")  # so that a new time is seen as one
        self.assertEqual((self.sets()[0]["active_slot"], self.slots()), ("unknown", {"A": ("2020-01-01T00:00:00", None), "B": ("2020-01-01T00:00:00", None)}))
        return self.host.browser_services

    def test_a_login_that_went_well_is_noted_and_used_the_next_time(self) -> None:
        services = self.two_slots()
        self.assertEqual(services.credential(ASSET, "web1", "admin", None).slot, "A")
        shown = services.record_login_result("s1", "B")
        self.assertEqual((shown["set_id"], shown["active_slot"]), ("s1", "B"))
        found = self.slots()
        self.assertEqual((found["A"], found["B"][0]), (("2020-01-01T00:00:00", None), "2020-01-01T00:00:00"))  # no password was changed
        self.assertTrue(found["B"][1])
        self.ok("POST", "/vault/lock", {})
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        again = services.credential(ASSET, "web1", "admin", None)
        self.assertEqual((again.slot, again.password), ("B", "pw-two"))

    def test_a_login_that_failed_or_is_uncertain_changes_nothing(self) -> None:
        services = self.two_slots()
        services.credential(ASSET, "web1", "admin", "B")  # filled in, and nobody knows how it went
        self.assertEqual((self.sets()[0]["active_slot"], self.slots()["B"]), ("unknown", ("2020-01-01T00:00:00", None)))
        services.record_login_result("s1", "B", True)
        before = self.slots()
        services.record_login_result("s1", "A", False)
        self.assertEqual((self.sets()[0]["active_slot"], self.slots()), ("B", before))
        self.assertEqual(services.credential(ASSET, "web1", "admin", None).slot, "B")

    def test_the_user_may_say_that_it_went_well(self) -> None:
        services = self.two_slots()
        self.assertEqual(self.ok("POST", "/vault/sets/s1/login-result", {"slot": "B", "success": True})["active_slot"], "B")
        self.assertEqual((self.slots()["B"][0], bool(self.slots()["B"][1]), self.slots()["A"][1]), ("2020-01-01T00:00:00", True, None))
        self.assertEqual(services.credential(ASSET, "web1", "admin", None).slot, "B")

    def test_a_result_goes_to_the_set_it_is_of_and_not_past_the_lock(self) -> None:
        services = self.two_slots()
        self.put("A", "pw-x", set_id="s2", username="other")
        self.put("B", "pw-y", set_id="s2", username="other")
        services.record_login_result("s2", "B")
        self.assertEqual({row["set_id"]: row["active_slot"] for row in self.sets()}, {"s1": "unknown", "s2": "B"})
        self.assertEqual({worked for _changed, worked in self.slots().values()}, {None})
        self.host.vault.lock()
        with self.assertRaises(browser_contract.HostApiError) as refused:
            services.record_login_result("s1", "B")
        self.assertEqual(refused.exception.code, "VAULT_LOCKED")

    # ---- a browser that could not be cleared when the vault was locked
    GUARDED = (("/tabs", {"asset_id": ASSET, "endpoint_id": "web1"}), ("/tabs/t1/activate", {}), ("/tabs/t1/autofill", {}), ("/tabs/t1/navigate", {"action": "reload"}),
               ("/tabs/t1/tofu-decision", {"decision": "reject"}), ("/layout", PLACE))

    def lock_with(self, browser: FakeBrowser, clear) -> None:
        with mock.patch.object(browser, "clear_all", clear), mock.patch("app.session_host.host.BROWSER_CLEAR_SECONDS", 0.2):
            self.ok("POST", "/vault/lock", {})
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        browser.calls.clear()

    def test_what_was_not_cleared_is_not_shown_until_it_is(self) -> None:
        browser = self.browser()
        fails = mock.Mock(side_effect=RuntimeError("x"))
        self.lock_with(browser, fails)
        with mock.patch.object(browser, "clear_all", fails):
            for number, (path, body) in enumerate(self.GUARDED, 2):
                self.refused(503, "BROWSER_CLEANUP_PENDING", "POST", "/browser" + path, body)
                self.assertEqual(fails.call_count, number)  # it was tried again
            self.ok("POST", "/browser/layout", {**self.PLACE, "visible": False})  # to hide it is always right
            self.ok("POST", "/browser/tabs/t1/close", {})
        self.assertEqual([call[0] for call in browser.calls], ["layout", "close"])
        for path, body in self.GUARDED:
            self.lock_with(browser, fails)
            self.ok("POST", "/browser" + path, body)
            self.ok("POST", "/browser" + path, body)
            self.assertEqual([call[0] for call in browser.calls][0::2][:1] + [len(browser.calls)], ["clear", 3], path)  # once, and before anything else

    def test_a_browser_that_was_too_slow_is_cleared_again(self) -> None:
        browser, free = self.browser(), threading.Event()
        self.addCleanup(free.set)
        self.lock_with(browser, lambda: free.wait(20))
        with mock.patch.object(browser, "clear_all", lambda: free.wait(20)), mock.patch("app.session_host.host.BROWSER_CLEAR_SECONDS", 0.2):
            self.refused(503, "BROWSER_CLEANUP_PENDING", "POST", "/browser/tabs", self.GUARDED[0][1])
        self.ok("POST", "/browser/tabs", self.GUARDED[0][1])
        self.assertEqual([call[0] for call in browser.calls], ["clear", "open"])

    def test_a_browser_that_was_cleared_is_not_cleared_again(self) -> None:
        browser = self.browser()
        self.lock_with(browser, lambda: None)
        self.ok("POST", "/browser/tabs", self.GUARDED[0][1])
        self.assertEqual([call[0] for call in browser.calls], ["open"])

    def test_only_the_last_clearing_counts(self) -> None:
        """One that ends late says nothing of what was opened after it had begun."""
        browser, free, ended = self.browser(), threading.Event(), threading.Event()
        self.addCleanup(free.set)
        self.lock_with(browser, lambda: (free.wait(20), ended.set()))
        self.lock_with(browser, mock.Mock(side_effect=RuntimeError("x")))
        free.set()
        self.assertTrue(ended.wait(5))
        for thread in threading.enumerate():
            if thread.name == "nm-browser-clear":
                thread.join(5)
        self.ok("POST", "/browser/tabs", self.GUARDED[0][1])
        self.assertEqual([call[0] for call in browser.calls], ["clear", "open"])

    def test_those_that_wait_for_a_clearing_share_its_end(self) -> None:
        browser, free = self.browser(), threading.Event()
        self.addCleanup(free.set)
        self.lock_with(browser, mock.Mock(side_effect=RuntimeError("x")))
        fails, codes = mock.Mock(side_effect=lambda: free.wait(20) and 1 / 0), []

        def ask() -> None:
            try:
                self.host.ensure_browser_clean()
            except browser_contract.HostApiError as error:
                codes.append(error.code)

        with mock.patch.object(browser, "clear_all", fails):
            threads = [threading.Thread(target=ask) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(0.2)  # all of them wait now
            free.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual((codes, fails.call_count), (["BROWSER_CLEANUP_PENDING"] * 4, 1))

    def test_which_browser_is_loaded(self) -> None:
        services, null = self.host.browser_services, browser_contract.NullBrowserController
        name = "app.session_host.browser_win"
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(sys.modules, {name: types.SimpleNamespace(create_controller=lambda _services: FakeBrowser())}):
            self.assertIs(type(browser_contract.load_browser(services)), null)
        with mock.patch.object(browser_contract.sys, "platform", "win32"):
            with mock.patch.dict(sys.modules, {name: None}):
                self.assertIs(type(browser_contract.load_browser(services)), null)
            given = []
            with mock.patch.dict(sys.modules, {name: types.SimpleNamespace(create_controller=lambda found: given.append(found) or FakeBrowser())}):
                self.assertIsInstance(browser_contract.load_browser(services), FakeBrowser)
            self.assertEqual(given, [services])

            def fails(_services):
                raise browser_contract.BrowserUnavailable("没有安装 WebView2 运行时。")

            with mock.patch.dict(sys.modules, {name: types.SimpleNamespace(create_controller=fails)}):
                self.assertEqual(browser_contract.load_browser(services).status()["reason"], "没有安装 WebView2 运行时。")
            with mock.patch.dict(sys.modules, {name: types.SimpleNamespace(create_controller=mock.Mock(side_effect=OSError("x")))}):
                self.assertIs(type(browser_contract.load_browser(services)), null)


if __name__ == "__main__":
    unittest.main()
