"""Real Windows WebView2, loopback only. No vault, external host or system trust changes."""
from __future__ import annotations

import base64
import ctypes
import datetime as dt
import hashlib
import http.server
import inspect
import ipaddress
import json
import ssl
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.session_host import autofill_policy as policy, browser_win as win
from app.session_host.browser_contract import AutofillRequest, Credential, Layout, TabRequest
from app.session_host.errors import HostApiError

LOGIN = """<!DOCTYPE html><meta charset="utf-8"><link rel="icon" href="data:,"><title>Local login</title>
<form method="post"><input name="username"><input type="password" name="password">
%s<button type="submit">Sign in</button></form>"""


class Page(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_page(self, html):
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except ConnectionError:
            pass  # stop() can cancel a request before its body arrives.

    def do_GET(self):
        if self.path == "/download":
            self.send_response(200)
            self.send_header("Content-Disposition", "attachment; filename=synthetic.txt")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"test")
        else:
            self.send_page(LOGIN % ('<input id="captcha">' if self.path == "/captcha" else ""))

    def do_POST(self):
        self.server.posts += 1
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/wait":
            self.server.received.set()
            self.server.release.wait(5)
        if self.path == "/ambiguous":
            self.send_page("<title>Inside</title><p>Next page</p>")
            return
        if body == b"username=test&password=synthetic":
            self.send_page('<title>Inside</title><a id="logout">Sign out</a>')
        else:
            self.send_page(LOGIN % "" + "Invalid username or password")


def certificate(folder):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=1)).add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem = Path(folder) / "test.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    return ctx, cert.fingerprint(hashes.SHA256()).hex()


class Loopback(http.server.ThreadingHTTPServer):
    tls = None
    posts = 0

    def get_request(self):
        sock, addr = super().get_request()
        if self.tls:
            sock.settimeout(3)
            sock = self.tls.wrap_socket(sock, server_side=True)
        return sock, addr


class Services:
    def __init__(self):
        self.pin = None
        self.checks = []
        self.requests = []
        self.record_login_result = Mock()
        self.lock = threading.Lock()
        self.bad = False

    def vault_unlocked(self):
        with self.lock:
            return True

    def credential(self, asset_id, endpoint_id, username, slot):
        with self.lock:
            self.requests.append((asset_id, endpoint_id, username, slot))
            return Credential("set-" + asset_id, slot or "A", username, "wrong" if self.bad else "synthetic")

    def certificate_state(self, place, digest, *, system_trusted):
        self.checks.append((place, digest, system_trusted))
        return policy.classify_certificate(self.pin, digest, system_trusted=system_trusted)

    def pin_certificate(self, place, digest, cn, *, accept_change):
        if self.pin and digest != self.pin and not accept_change:
            raise AssertionError("unconfirmed replacement")
        self.pin = digest

    def pins(self, place):
        return [{"sha256": self.pin}] if self.pin else []


@unittest.skipUnless(sys.platform == "win32", "Windows WebView2 required")
class WebViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The startup orphan sweep must never touch another session host's data.
        folder = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.object(tempfile, "tempdir", folder))
        cls.b = win.create_controller(Services())
        cls.addClassCleanup(cls.b.shutdown)

    def setUp(self):
        self.server = Loopback(("127.0.0.1", 0), Page)
        threading.Thread(target=self.server.serve_forever, args=(.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.b.clear_all)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.s = self.b.services = Services()
        # Keep real controllers even when the test host is below the soft
        # memory floor. Runtime and limit tests cover the probe and gate.
        self.b.memory_probe = lambda: (16384, 2048)
        self.b.set_layout(Layout(40, 60, 420, 240, True, 1))

    def until(self, fn, timeout=6):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if value := fn():
                return value
            time.sleep(.025)
        self.fail(f"timeout: {self.b.list_tabs()}")

    def row(self, key):
        return next(t for t in self.b.list_tabs()["items"] if t["tab_id"] == key)

    def open(self, label="a", path="/", wait=True, *, auto_submit_allowed=None):
        request = TabRequest(label, "web", label, self.origin + path, self.origin, True,
                             policy.BUILTIN_ADAPTERS["huawei_usg"])
        if auto_submit_allowed is not None:
            request = SimpleNamespace(**{**vars(request), "auto_submit_allowed": auto_submit_allowed})
        key = self.b.open_tab(request)["tab_id"]
        if wait:
            self.loaded(key)
        return key

    def loaded(self, key):
        self.until(lambda: not self.row(key)["loading"] and self.js(key, "document.title") == "Local login")

    def js(self, key, script):
        return self.b._call(self.b._script, key, script)

    def test_runtime(self):
        self.b.memory_probe = win._memory_mb
        status = self.b.status()
        print("WebView2", status["engine_version"], "free MB", status["free_memory_mb"])
        self.assertTrue(status["available"])
        self.assertEqual(status["engine"], "webview2")
        self.assertRegex(status["engine_version"], r"^\d+\.\d+\.")
        self.assertIn((status["soft_limit"], status["hard_limit"]), ((8, 12), (12, 20)))
        self.assertGreater(status["free_memory_mb"], 0)

    def test_private_profiles_and_popup(self):
        a, b = self.open(), self.open("b")
        self.assertNotEqual(self.row(a)["profile_name"], self.row(b)["profile_name"])
        for key, label in ((a, "a"), (b, "b")):
            self.assertTrue(self.b._call(lambda key=key: self.b.tabs[key].profile.IsInPrivateModeEnabled))
            self.js(key, f"document.cookie='id={label}'; localStorage.id='{label}'")
        read = "[document.cookie,localStorage.id]"
        self.assertEqual(self.js(a, read), ["id=a", "a"])
        self.assertEqual(self.js(b, read), ["id=b", "b"])
        self.js(b, "window.open('/popup'); true")
        self.until(lambda: self.js(b, "location.pathname") == "/popup")
        self.assertEqual(self.js(b, read), ["id=b", "b"])
        self.assertEqual(self.open("b"), b)
        path = Path(self.b._call(lambda: self.b.tabs[a].profile.ProfilePath))
        self.b.close_tab(a)
        self.until(lambda: not path.exists())
        self.assertEqual(self.js(b, read), ["id=b", "b"])
        with self.assertRaisesRegex(HostApiError, "TAB_NOT_FOUND"):
            self.b.activate(a)

    def test_tofu_revoke_and_rotate(self):
        with tempfile.TemporaryDirectory() as folder:
            self.server.tls, first = certificate(folder)
            second_context, second = certificate(folder)
        self.origin = self.origin.replace("http:", "https:")
        place = self.origin.split("//")[1]
        a = self.open(wait=False)
        self.until(lambda: self.row(a)["banner_state"] == policy.TLS_SELF_SIGNED_FIRST)
        cert = self.row(a)["certificate"]
        self.assertEqual((cert["host_port"], cert["sha256"], cert["cn"]), (place, first, "localhost"))
        with self.assertRaises(HostApiError):
            self.b.tofu_decision(a, True, second, False)
        self.assertIsNone(self.s.pin)
        self.b.tofu_decision(a, True, first, False)
        self.loaded(a)
        b = self.open("b")
        self.assertGreaterEqual(len(self.s.checks), 2)
        self.b.navigate(b, "goto", self.origin + "/again")
        self.until(lambda: self.row(b)["url"].endswith("/again") and not self.row(b)["loading"])
        filled = self.b.autofill(b, AutofillRequest("A", "test", False))
        self.assertEqual(filled["state"], policy.FILLED_WAIT_SUBMIT)
        self.b.revoke_cert_pin(place)
        # Verify actual renewed callbacks in both profiles with the very same cert.
        self.s.pin = None
        for key in (a, b):
            self.b.navigate(key, "reload", None)
            self.until(lambda key=key: self.row(key)["banner_state"] == policy.TLS_SELF_SIGNED_FIRST)
            self.b.tofu_decision(key, False, None, False)
            self.assertEqual(self.row(key)["banner_state"], policy.TLS_SELF_SIGNED_FIRST)
        self.s.pin = first
        self.server.tls = second_context
        self.b.navigate(b, "goto", self.origin + "/rotated")
        self.until(lambda: self.row(b)["banner_state"] == policy.TLS_FINGERPRINT_CHANGED)
        self.assertEqual(self.row(b)["cert_info"]["sha256"], second)
        self.assertEqual(self.row(b)["cert_info"]["expected_sha256"], first)
        with self.assertRaisesRegex(HostApiError, "CERT_CHANGED"):
            self.b.tofu_decision(b, True, second, False)
        self.assertEqual(self.s.pin, first)
        self.b.tofu_decision(b, True, second, True)
        self.loaded(b)
        self.assertEqual(self.s.pin, second)

    def test_system_trusted_rotation_without_deferral(self):
        origin = self.origin.replace("http:", "https:")
        url = origin + "/"
        place = origin.split("//")[1]
        self.s.pin = old = "1" * 64
        leaf = b"synthetic system-trusted leaf"
        digest = hashlib.sha256(leaf).hexdigest()
        event = SimpleNamespace(ParameterObjectAsJson=json.dumps({"visibleSecurityState": {
            "securityState": "secure", "certificateSecurityState": {
                "subjectName": "localhost", "certificate": [base64.b64encode(leaf).decode()]}}}))
        core = Mock(Source=url)
        core.ClearServerCertificateErrorActionsAsync.return_value = self.b.rt.sys.Threading.Tasks.Task.Delay(0)

        def inject():
            # A CDP event for a trusted leaf has no ServerCertificateErrorDetected deferral.
            request = TabRequest("cert", "web", "test", url, origin, False, {})
            tab = win._Tab(request, url, controller=SimpleNamespace(CoreWebView2=core), loading=False)
            self.b.tabs[tab.id] = tab
            handlers = {}
            with patch.object(tab, "bind", lambda _, name, handler: handlers.update({name: handler})):
                self.b._events(tab)
            handlers["DevToolsProtocolEventReceived"](event)
            return tab.id

        key = self.b._call(inject)
        self.until(lambda: self.row(key)["banner_state"] == policy.TLS_FINGERPRINT_CHANGED)
        cert = self.row(key)["certificate"]
        self.assertEqual((cert["state"], cert["expected_sha256"], cert["sha256"]), (policy.CERT_CHANGED, old, digest))
        self.b.tofu_decision(key, False, None, False)
        self.assertEqual(self.row(key)["banner_state"], policy.TLS_FINGERPRINT_CHANGED)
        with self.assertRaisesRegex(HostApiError, "CERT_CHANGED"):
            self.b.tofu_decision(key, True, digest, False)
        with self.assertRaisesRegex(HostApiError, "INVALID_INPUT"):
            self.b.tofu_decision(key, True, old, True)
        self.assertEqual(self.s.pin, old)
        self.assertFalse(self.s.requests)
        core.Reload.assert_not_called()
        row = self.b.tofu_decision(key, True, digest, True)
        self.assertEqual((self.s.pin, self.b.pins[place]), (digest, digest))
        self.assertEqual(row["certificate"]["state"], policy.CERT_PINNED)
        self.assertEqual(row["banner_state"], policy.DETECTING_FORM)
        core.ClearServerCertificateErrorActionsAsync.assert_called_once()
        core.Reload.assert_called_once()

    def test_submit(self):
        key = self.open()
        with patch.object(policy, "run_autofill", wraps=policy.run_autofill) as run:
            result = self.b.autofill(key, AutofillRequest(None, "test", True))
            run.assert_called_once()
        self.assertEqual(result["banner_state"], policy.LOGIN_SUCCEEDED)
        self.assertEqual(result["auth_slot_used"], "A")
        self.assertEqual(self.server.posts, 1)
        self.assertTrue(result["login_result_recorded"])
        self.s.record_login_result.assert_called_once_with("set-a", "A", True)

    def test_automatic_fill_default_and_opted_in_switch_during_submit(self):
        req = SimpleNamespace(auto_triggered=True, submit=True, username="test", slot="B")
        a = self.open()
        self.assertFalse(self.row(a)["auto_submit_allowed"])
        result = self.b.autofill(a, req)
        self.assertEqual(result["state"], policy.FILLED_WAIT_SUBMIT)
        self.assertEqual(result["credential_set_id"], "set-a")
        self.assertFalse(result["submitted"] or result["login_result_recorded"])
        self.assertTrue(self.js(a, "document.querySelector('input[type=password]').value.length > 0"))
        self.assertEqual(self.server.posts, 0)
        self.s.record_login_result.assert_not_called()

        self.server.received, self.server.release = threading.Event(), threading.Event()
        b = self.open("b", "/wait", auto_submit_allowed=True)
        self.assertTrue(self.row(b)["auto_submit_allowed"])
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.b.autofill, b, req)
            try:
                self.assertTrue(self.server.received.wait(3))
                self.b.activate(a)
            finally:
                self.server.release.set()
            result = future.result(6)
        self.assertTrue(self.row(a)["active"])
        self.assertEqual(result["tab_id"], b)
        self.assertEqual(result["state"], policy.LOGIN_SUCCEEDED)
        self.assertTrue(result["submitted"] and result["login_result_recorded"])
        self.assertEqual((result["credential_set_id"], result["auth_slot_used"]), ("set-b", "B"))
        self.s.record_login_result.assert_called_once_with("set-b", "B", True)
        self.assertEqual(self.server.posts, 1)

    def test_no_success_signal_never_records(self):
        key = self.open(path="/ambiguous")
        result = self.b.autofill(key, AutofillRequest(None, "test", True))
        self.assertTrue(result["submitted"])
        self.assertEqual(self.js(key, "document.title"), "Inside")
        self.assertNotEqual(result["state"], policy.LOGIN_SUCCEEDED)
        self.assertFalse(result["login_result_recorded"])
        self.s.record_login_result.assert_not_called()

    def test_recorder_error_does_not_hide_success(self):
        key = self.open()
        self.s.record_login_result.side_effect = RuntimeError("synthetic sensitive detail")
        with self.assertLogs(win._log, "WARNING") as logs:
            result = self.b.autofill(key, AutofillRequest(None, "test", True))
        self.assertEqual(result["state"], policy.LOGIN_SUCCEEDED)
        self.assertFalse(result["login_result_recorded"])
        self.assertNotIn("synthetic sensitive detail", str(logs.output))
        self.s.record_login_result.assert_called_once_with("set-a", "A", True)

    def test_captcha_focus(self):
        key = self.open(path="/captcha")
        self.b._call(lambda: self.b.form.Activate())
        result = self.b.autofill(key, AutofillRequest("A", "test", True))
        self.assertEqual(result["state"], policy.FILLED_WAIT_CAPTCHA)
        self.assertTrue(result["move_focus"])
        self.assertFalse(result["submitted"])
        self.assertEqual(self.js(key, "document.activeElement.id"), "captcha")
        self.assertTrue(self.js(key, "document.hasFocus()"))
        self.assertEqual(self.server.posts, 0)

    def test_wrong_password(self):
        self.s.bad = True
        result = self.b.autofill(self.open(), AutofillRequest(None, "test", True))
        self.assertEqual(result["state"], policy.LOGIN_FAILED_AUTH)
        self.assertFalse(result["login_result_recorded"])
        self.s.record_login_result.assert_not_called()
        self.assertEqual(self.s.requests, [("a", "web", "test", None)])
        self.assertEqual(self.server.posts, 1)

    def test_layout_and_airspace(self):
        key = self.open()
        for scale in (1, 1.25, 1.5):
            self.b.set_layout(Layout(40, 60, 420, 240, True, scale))
            def geometry():
                form, ctrl = self.b.form, self.b.tabs[key].controller
                return form.Left, form.Top, ctrl.Bounds.Width, ctrl.Bounds.Height, ctrl.IsVisible
            self.assertEqual(self.b._call(geometry), (*(round(i * scale) for i in (40, 60, 420, 240)), True))
        layout = dict(x=40, y=60, width=420, height=240, visible=True, scale=1)
        self.b.set_layout(Layout(**layout))
        def image():
            return self.b._call(lambda: self.b.tabs[key].picture.Image is not None)

        for _ in range(4):
            time.sleep(.15)
            self.b.set_layout(SimpleNamespace(**layout, dragging=True))
            time.sleep(.16)
            if image():
                break
            self.b.set_layout(Layout(**layout))
        else:
            self.fail("no JPEG before deadline")
        capture = self.b.status()["last_capture"]
        self.assertEqual(capture["format"], "jpeg")
        self.assertFalse(capture["fallback"])
        print("JPEG", capture)
        self.b.set_layout(Layout(**layout))
        with patch.object(self.b, "_capture", lambda *_: self.b.rt.sys.Threading.Tasks.Task.Delay(350)):
            start = time.monotonic()
            self.b.set_layout(SimpleNamespace(**layout, dragging=True))
            self.assertLess(time.monotonic() - start, .15)
            self.until(lambda: not self.b._call(geometry)[-1], timeout=.25)
            self.assertGreaterEqual(time.monotonic() - start, .075)
            fallback = self.b.status()["last_capture"]
            print("JPEG delayed 350ms", fallback)
            self.assertTrue(fallback["fallback"])
            self.assertEqual(fallback["format"], "jpeg")
            self.assertGreaterEqual(fallback["ms"], 70)
            self.assertLess(fallback["ms"], 250)
            time.sleep(.38)
            self.assertFalse(image())
            self.assertEqual(self.b.status()["last_capture"], fallback)
        self.b.set_layout(SimpleNamespace(**layout, overlay_depth=1))
        self.assertFalse(self.b._call(lambda: self.b.form.Visible))
        self.b.set_layout(Layout(0, 0, 0, 0, False, 1))
        self.assertFalse(self.b._call(geometry)[-1])
        source = inspect.getsource(win)
        self.assertNotIn("DoEvents(", source)
        self.assertIn("picture.Image.Dispose()", source)
        self.assertIn("CoreWebView2CapturePreviewImageFormat.Jpeg", source)

    def test_limits(self):
        for total, soft, hard in ((8192, 8, 12), (16384, 12, 20)):
            self.b.memory_probe = lambda total=total: (total, 1023)
            status = self.b.status()
            self.assertEqual((status["soft_limit"], status["hard_limit"]), (soft, hard))
            with self.assertRaises(HostApiError) as err:
                self.open()
            self.assertEqual((err.exception.status, err.exception.code), (507, "LOW_MEMORY_BLOCKED"))
        # Exercise thresholds with two actual controls without forcing memory pressure on the PC.
        with patch.object(self.b, "_limits", return_value=(1, 2, 2048)):
            self.assertFalse(self.row(self.open())["warning"])
            self.assertTrue(self.row(self.open("b"))["warning"])
            with self.assertRaises(HostApiError) as err:
                self.open("c")
            self.assertEqual((err.exception.status, err.exception.code), (429, "TAB_LIMIT_REACHED"))

    def test_container_destroyed_and_reopened(self):
        a, b = self.open(), self.open("b")

        def destroy_parent():
            parent = self.b.rt.forms.Form()
            self.b.parent = parent.Handle.ToInt64()
            hwnd = ctypes.c_void_p(self.b.hwnd.ToInt64())
            owner = ctypes.c_void_p(self.b.parent)
            user = ctypes.windll.user32
            try:
                style = user.GetWindowLongW(hwnd, -16)
                user.SetWindowLongW(hwnd, -16, (style & 0x7fffffff) | 0x40000000)
                user.SetParent(hwnd, owner)
                self.assertTrue(user.IsChild(owner, hwnd))
            finally:
                parent.Dispose()
            self.assertFalse(user.IsWindow(owner))
            self.assertFalse(user.IsWindow(hwnd))

        self.b._call(destroy_parent)
        self.b.set_layout(Layout(40, 60, 420, 240))
        self.assertEqual(self.b.parent, 0)
        self.loaded(b)
        self.assertTrue(self.b._call(lambda: self.b.tabs[a].controller is None))
        self.b.activate(a)
        self.loaded(a)
        self.b._call(lambda: setattr(self.b, "parent", -1))
        self.b._call(self.b._attach)
        self.assertEqual(self.b.parent, 0)

    def test_clear_disposed_form_without_services(self):
        self.open()
        root = self.b.root
        self.b._call(lambda: self.b.form.Dispose())
        with patch.object(self.b, "services", Mock()) as services:
            self.b.clear_all()
            self.assertEqual(services.mock_calls, [])
        self.assertIsNone(self.b.env)
        self.assertIsNone(self.b.root)
        self.until(lambda: not root.exists())
        self.assertEqual(self.b.list_tabs()["items"], [])
        self.open("after-lock")

    def test_environment_failure_and_retry(self):
        self.b.clear_all()
        web = Mock()
        web.CoreWebView2Environment.CreateAsync.side_effect = OSError("synthetic failure")
        with patch.object(self.b.rt, "web", web), self.assertLogs(win._log, "WARNING"):
            with self.assertRaises(HostApiError) as caught:
                self.open()
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "EMBEDDED_BROWSER_UNAVAILABLE"))
        self.assertIsNone(self.b.root)
        self.assertEqual(self.b.list_tabs()["items"], [])
        for error in (win.BrowserUnavailable(), win.FutureTimeoutError()):
            with self.assertRaises(HostApiError) as caught:
                self.b._call(Mock(side_effect=error))
            self.assertEqual((caught.exception.status, caught.exception.code), (503, "EMBEDDED_BROWSER_UNAVAILABLE"))
        self.open("recovered")

    def test_late_environment_cannot_replace_new_epoch(self):
        self.b.clear_all()

        def start():
            job = self.b._environment()
            next(job)
            return (job,)

        with patch.object(self.b.rt, "web", Mock()):
            job, = self.b._call(start)
        self.b.clear_all()
        self.open()
        current = self.b.env
        with self.assertRaisesRegex(HostApiError, "EMBEDDED_BROWSER_UNAVAILABLE"):
            self.b._call(job.send, object())
        self.assertIs(self.b.env, current)
        self.assertEqual(self.b.creating, 0)

    def test_locked_directory_is_retired_and_retried(self):
        self.open()
        old = self.b.root
        with (old / "held").open("wb"):
            self.b.clear_all()
            self.assertIsNone(self.b.root)
            self.assertIn(old, self.b._stale_roots)
        self.open("new")
        self.assertNotEqual(self.b.root, old)
        self.until(lambda: not old.exists() and old not in self.b._stale_roots)

    def test_startup_removes_only_orphans(self):
        with tempfile.TemporaryDirectory() as folder:
            orphan, busy, other = (Path(folder) / name for name in ("nm-webview-old", "nm-webview-live", "other"))
            for path in (orphan, busy, other):
                path.mkdir()
            with patch.object(tempfile, "gettempdir", return_value=folder), (busy / ".owner").open("xb"):
                self.b._call(self.b._sweep_orphans)
                self.until(lambda: not orphan.exists())
                self.assertTrue(busy.exists())
                self.assertTrue(other.exists())
            self.b._call(self.b._retry_stale)
            self.until(lambda: not busy.exists())

    def test_clear_while_credential_waits(self):
        key = self.open()
        self.open("b")
        root = self.b.root
        self.assertTrue(root.exists())
        original = self.s.credential
        waiting = threading.Event()

        def blocked(*args):
            waiting.set()
            return original(*args)

        self.s.credential = blocked
        with ThreadPoolExecutor(1) as pool:
            with self.s.lock:
                self.s.vault_unlocked = lambda: True
                worker = pool.submit(self.b.autofill, key, AutofillRequest(None, "test", True))
                self.assertTrue(waiting.wait(3))
                start = time.monotonic()
                self.b.clear_all()
                self.assertLess(time.monotonic() - start, 5)
                self.until(lambda: not root.exists())
                self.assertEqual(self.b.list_tabs(), {"items": [], "active_tab_id": None})
            with self.assertRaisesRegex(HostApiError, "TAB_NOT_FOUND"):
                worker.result(3)
        self.assertEqual(self.server.posts, 0)

    def test_slow_clear_hides_before_dispatch_coalesces_and_rebuilds(self):
        key = self.open()
        self.js(key, "localStorage.id='old'")
        old = self.b.root
        hwnd = ctypes.c_void_p(self.b.hwnd.ToInt64())
        user = ctypes.windll.user32
        self.assertTrue(user.IsWindowVisible(hwnd) and user.IsWindowEnabled(hwnd))
        dispatch = self.b._dispatch
        hide = self.b._hide_native
        rmtree = win.shutil.rmtree
        observed, deleting, release = threading.Event(), threading.Event(), threading.Event()
        timings = {}

        def native():
            timings["gate"] = (time.perf_counter() - start) * 1000
            self.assertTrue(self.b._force_hidden.is_set())
            hide()
            timings["native"] = (time.perf_counter() - start) * 1000

        def submit(future, fn, args):
            if fn == self.b._clear:
                self.assertFalse(user.IsWindowVisible(hwnd) or user.IsWindowEnabled(hwnd))
                observed.set()
            dispatch(future, fn, args)

        def slow_delete(path, *args, **kwargs):
            if path == old:
                deleting.set()
                release.wait(5)
            return rmtree(path, *args, **kwargs)

        def lock():
            nonlocal start
            start = time.perf_counter()
            self.b.clear_all()
            return time.perf_counter() - start

        start = 0
        with patch.object(self.b, "_hide_native", native), patch.object(self.b, "_dispatch", submit), \
                patch.object(self.b, "_clear_actions", return_value=SimpleNamespace(IsCompleted=False)) as clear, \
                patch.object(win.shutil, "rmtree", slow_delete), ThreadPoolExecutor(8) as pool:
            try:
                first = pool.submit(lock)
                self.assertTrue(observed.wait(1))
                others = [pool.submit(self.b.clear_all) for _ in range(7)]
                self.until(lambda: self.b.clearing)
                self.b.set_layout(Layout(40, 60, 420, 240))
                self.assertFalse(user.IsWindowVisible(hwnd) or user.IsWindowEnabled(hwnd))
                with self.assertRaisesRegex(HostApiError, "BROWSER_CLEARING"):
                    self.b.activate(key)
                with self.assertRaisesRegex(HostApiError, "BROWSER_CLEARING"):
                    self.open("blocked")
                elapsed = first.result(3)
                for other in others:
                    other.result(1)
                clear.assert_called_once()
                print("lock x8 ms", {k: round(v, 3) for k, v in timings.items()}, "total", round(elapsed * 1000, 2))
                self.assertLess(timings["gate"], 1)
                self.assertLess(elapsed, 1.8)
                self.assertFalse(self.b._force_hidden.is_set())
                self.assertIsNone(self.b.env)
                self.assertIsNone(self.b.root)
                self.assertEqual(self.b.status()["tabs_count"], 0)
                self.assertTrue(deleting.wait(1))
                self.assertIn(old, self.b._stale_roots)
                new = self.open("after")
                self.assertNotEqual(old, self.b.root)
                self.assertTrue(user.IsWindowVisible(hwnd) and user.IsWindowEnabled(hwnd))
                self.assertIsNone(self.js(new, "localStorage.getItem('id')"))
            finally:
                release.set()
            self.until(lambda: old not in self.b._stale_roots and not old.exists())

    def test_timed_out_caller_does_not_cancel_queued_teardown(self):
        self.open()
        old = self.b.root
        queued = []

        def defer(future, fn, args):
            queued.append((future, fn, args))
            future.result = Mock(side_effect=win.FutureTimeoutError)

        with patch.object(self.b, "_dispatch", defer), self.assertRaisesRegex(HostApiError, "EMBEDDED_BROWSER_UNAVAILABLE"):
            self.b.clear_all()
        future, fn, args = queued[0]
        del future.result
        self.assertFalse(future.cancelled())
        self.assertTrue(self.b._force_hidden.is_set())
        self.b._call(self.b._arrange)
        self.assertFalse(ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(self.b.hwnd.ToInt64())))
        self.b._dispatch(future, fn, args)
        future.result(3)
        self.assertFalse(self.b._force_hidden.is_set())
        self.assertIsNone(self.b.root)
        self.until(lambda: not old.exists())
        self.open("fresh")


    def test_split_ratio_fallback_and_grace(self):
        a, b = self.open(), self.open("b")

        def widths():
            left, right = (self.b.tabs[key].controller.Bounds for key in (b, a))
            return left.Width, right.X, right.Width

        for split, width in ((dict(enabled=True), 262), (dict(enabled=True, tab_id=None, ratio=.6), 315),
                             (dict(enabled=True, tab_id=a, ratio=.1), 105), (dict(enabled=True, ratio=.9), 420)):
            self.b.set_layout(Layout(40, 60, 440, 240, scale=1.25, dock_width=20, split=split))
            self.assertTrue(self.b.status()["split_mode"])
            self.assertEqual(self.b._call(widths), (width, width, 525 - width))

        before = time.monotonic()
        self.b._call(lambda: setattr(self.b.tabs[a], "idle", before - 2000))
        self.b.set_layout(Layout(40, 60, 440, 240, split={"enabled": False, "tab_id": a}))
        self.assertFalse(self.b.status()["split_mode"])
        self.assertGreaterEqual(self.b._call(lambda: self.b.tabs[a].idle), before)
        self.b._call(lambda: self.b._idle(self.b.tabs[a], before + 299))
        self.assertFalse(self.b._call(lambda: self.b.tabs[a].core.IsSuspended))
        self.b._call(lambda: self.b._idle(self.b.tabs[a], before + 1799))
        self.assertTrue(self.b._call(lambda: self.b.tabs[a].core.IsSuspended))

    def test_idle_and_split(self):
        a = self.open()
        b = self.open("b")
        self.b.set_layout(SimpleNamespace(x=40, y=60, width=440, height=240, visible=True,
                                          scale=1.25, dock_width=20, split=a))
        self.assertTrue(self.b.status()["split_mode"])
        self.assertEqual(self.b._call(lambda: sum(t.controller.Bounds.Width for t in self.b.tabs.values())), 525)

        def sweep(age):
            def idle():
                tab = self.b.tabs[a]
                return self.b._idle(tab, tab.idle + age)
            self.b._call(idle)

        sweep(1900)
        self.assertTrue(self.b._call(lambda: self.b.tabs[a].controller is not None))
        self.b.set_layout(Layout(40, 60, 420, 240, True, 1))
        sweep(310)
        self.until(lambda: self.b._call(lambda: self.b.tabs[a].core.IsSuspended))
        self.b.activate(a)
        self.assertFalse(self.b._call(lambda: self.b.tabs[a].core.IsSuspended))
        self.b.activate(b)
        sweep(1900)
        self.assertTrue(self.b._call(lambda: self.b.tabs[a].controller is None and self.b.tabs[a].profile is not None))
        self.b.revoke_cert_pin("127.0.0.1:443")
        self.b.activate(a)
        self.loaded(a)
        self.js(a, "document.querySelector('input').value = 'unsent'")
        self.b.activate(b)
        sweep(1900)
        self.assertEqual(self.js(a, "document.querySelector('input').value"), "unsent")

    def test_download_cancelled(self):
        key = self.open()
        self.js(key, "location.assign('/download')")
        self.until(lambda: "下载" in (self.row(key)["warning"] or ""))
        self.until(lambda: not self.b._call(lambda: self.b.tabs[key].downloading))
        self.assertFalse(self.b._call(lambda: any(name == "StateChanged" for _, name, _ in self.b.tabs[key].handlers)))

    def test_download_exemption_until_last_operation_stops(self):
        key = self.open()
        self.open("other")

        class Event(list):
            def __iadd__(self, handler):
                self.append(handler)
                return self

            def __isub__(self, handler):
                self.remove(handler)
                return self

        class Operation:
            def __init__(self, state):
                self.State = state
                self.StateChanged = Event()

            def finish(self, state):
                self.State = state
                self.StateChanged[0](self, None)

        def exercise():
            tab = self.b.tabs[key]
            states = self.b.rt.web.CoreWebView2DownloadState
            start = next(handler for _, name, handler in tab.handlers if name == "DownloadStarting")
            a, b = Operation(states.InProgress), Operation(states.InProgress)
            for op in (a, b):
                event = SimpleNamespace(DownloadOperation=op, Cancel=False)
                start(None, event)
                self.assertTrue(event.Cancel)
                self.assertTrue(tab.downloading)
            a.finish(states.Completed)
            self.assertTrue(tab.downloading)
            yield from self.b._idle(tab, tab.idle + 1900)
            self.assertIsNotNone(tab.controller)
            b.finish(states.Interrupted)
            self.assertFalse(tab.downloading)
            self.assertFalse(a.StateChanged or b.StateChanged)

        self.b._call(exercise)

    def test_parallel_tabs(self):
        with ThreadPoolExecutor(3) as pool:
            keys = list(pool.map(self.open, ("a", "b", "c")))
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(self.b.status()["tabs_count"], 3)


    def test_revoke_reports_partial_failure(self):
        a, b = self.open(), self.open("b")
        visited = []
        clear = self.b._clear_actions

        def fail_first(tab):
            visited.append(tab.id)
            if tab.id == a:
                raise RuntimeError("synthetic profile failure")
            return clear(tab)

        with patch.object(self.b, "_clear_actions", fail_first):
            with self.assertRaisesRegex(HostApiError, "CERT_REVOKE_INCOMPLETE") as caught:
                self.b.revoke_cert_pin("127.0.0.1:443")
        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(visited, [a, b])

    def test_navigation_controls(self):
        key = self.open()
        self.b.navigate(key, "goto", self.origin + "/second")
        for action, path in (("back", "/second"), ("forward", "/"), ("reload", "/second")):
            self.until(lambda path=path: not self.row(key)["loading"] and self.js(key, "location.pathname") == path)
            self.b.navigate(key, action, None)
        self.loaded(key)
        self.b.navigate(key, "stop", None)
        with self.assertRaises(HostApiError):
            self.b.navigate(key, "goto", "file:///blocked")
