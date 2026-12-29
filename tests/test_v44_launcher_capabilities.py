"""V4.4 module 2: opening a device's login in a program of this computer, and saying honestly what works."""
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core import capabilities, client_launcher
from tests.test_v44_ledger_and_rollback import SW, WEB, WIN, LedgerApi

FEATURES = {"embedded_tabs", "isolated_session", "web_autofill", "cert_pinning", "external_open", "protected_copy", "ssh_external", "ssh_embedded",
            "rdp", "vault", "excel_import"}
PHASE_2 = {"embedded_tabs", "isolated_session", "web_autofill", "cert_pinning", "ssh_embedded"}


class Desktop:
    """What programs there are, and what was started."""

    def __init__(self, test: unittest.TestCase, platform: str, *programs: str) -> None:
        self.started: list[list[str]] = []
        for patch in (mock.patch.object(client_launcher.sys, "platform", platform),
                      mock.patch.object(client_launcher.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in programs else None),
                      mock.patch.object(client_launcher, "spawn_clean", side_effect=lambda args, **_more: self.started.append(list(args))),
                      mock.patch.object(client_launcher.os, "startfile", create=True, side_effect=lambda url: self.started.append(["startfile", url]))):
            patch.start()
            test.addCleanup(patch.stop)


class CommandTests(unittest.TestCase):
    def test_ssh_ports_names_and_ipv6(self) -> None:
        desktop = Desktop(self, "linux", "mate-terminal")
        for args in (("192.0.2.1",), ("192.0.2.1", 22), ("192.0.2.1", 2222, "ops"), ("2001:db8::1", 2222, "ops.x")):
            self.assertTrue(client_launcher.launch_ssh(*args)[0])
        self.assertEqual([command[2:] for command in desktop.started], [
            ["ssh", "192.0.2.1"], ["ssh", "192.0.2.1"], ["ssh", "-p", "2222", "-l", "ops", "192.0.2.1"], ["ssh", "-p", "2222", "-l", "ops.x", "2001:db8::1"]])

    def test_terminals_that_take_one_string(self) -> None:
        desktop = Desktop(self, "linux", "xterm", "xfreerdp")
        client_launcher.launch_ssh("192.0.2.1", 2222, "ops")
        client_launcher.launch_rdp("2001:db8::1", 3390)
        self.assertEqual(desktop.started, [["xterm", "-e", "ssh -p 2222 -l ops 192.0.2.1"], ["xterm", "-e", "xfreerdp '/v:[2001:db8::1]:3390'"]])

    def test_windows_ssh(self) -> None:
        desktop = Desktop(self, "win32")
        client_launcher.launch_ssh("192.0.2.1", 2222, "ops")
        self.assertEqual(desktop.started, [["cmd", "/c", "start", "cmd", "/k", "ssh -p 2222 -l ops 192.0.2.1"]])

    def test_nothing_that_a_shell_or_ssh_would_read_as_more(self) -> None:
        for platform in ("win32", "linux"):
            desktop = Desktop(self, platform, "xterm", "xfreerdp", "remmina")
            for host, port, user in (("-oProxyCommand=x", None, ""), ("h&calc", None, ""), ("h", 0, ""), ("h", 70000, ""), ("h", "22;x", ""), ("h", True, ""),
                                     ("h", 22, "-oProxyCommand=x"), ("h", 22, "a b"), ("h", 22, "a&calc"), ("h", 22, "a:pw"), ("h", 22, "a\n"), ("h", 22, "a@b")):
                for launch in (client_launcher.launch_ssh, client_launcher.launch_rdp):
                    self.assertFalse(launch(host, port, user)[0], (host, port, user))
            self.assertEqual(desktop.started, [])

    def test_rdp_on_linux_prefers_freerdp(self) -> None:
        for programs, expected in ((("xfreerdp3", "xfreerdp", "remmina"), ["xfreerdp3", "/v:192.0.2.1:3390", "/u:ops"]),
                                   (("xfreerdp", "remmina"), ["xfreerdp", "/v:192.0.2.1:3390", "/u:ops"]),
                                   (("remmina",), ["remmina", "-c", "rdp://ops@192.0.2.1:3390"])):
            desktop = Desktop(self, "linux", *programs)
            self.assertTrue(client_launcher.launch_rdp("192.0.2.1", 3390, "ops")[0])
            self.assertEqual(desktop.started, [expected])
        Desktop(self, "linux")
        self.assertFalse(client_launcher.launch_rdp("192.0.2.1")[0])


class RdpFileTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "rdp"
        for patch in (mock.patch.object(client_launcher, "_rdp_directory", return_value=self.folder), mock.patch.object(client_launcher.threading, "Timer")):
            self.timer = patch.start()
            self.addCleanup(patch.stop)

    def test_windows_opens_a_private_file_that_goes_away(self) -> None:
        desktop = Desktop(self, "win32")
        ok, message = client_launcher.launch_rdp("2001:db8::1", 3390, "ops")
        self.assertTrue(ok, message)
        (program, name), = desktop.started
        path = Path(name)
        self.assertEqual((program, path.parent, path.suffix), ("mstsc", self.folder, ".rdp"))
        text = path.read_bytes().decode("ascii")
        self.assertEqual(text.split(os.linesep), ["full address:s:[2001:db8::1]:3390", "prompt for credentials:i:1", "authentication level:i:2", "username:s:ops", ""])
        self.assertNotIn("password", text.lower())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        seconds, remove = self.timer.call_args.args
        self.assertLessEqual(seconds, 60)
        remove(**self.timer.call_args.kwargs["kwargs"])
        self.assertFalse(path.exists())
        self.timer.return_value.start.assert_called_once_with()

    def test_files_of_a_program_that_ended_are_removed(self) -> None:
        old = client_launcher.write_rdp_file("192.0.2.1")
        os.utime(old, (1, 1))
        new = client_launcher.write_rdp_file("192.0.2.1")
        self.assertEqual((old.exists(), new.exists()), (False, True))


class CapabilitiesTests(LedgerApi):
    def get(self) -> dict:
        response = self.client.get("/api/local/capabilities")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_the_schema(self) -> None:
        body = self.get()
        self.assertEqual(set(body), {"contract_version", "app_version", "platform", "features", "limits"})
        self.assertEqual(body["contract_version"], 1)
        self.assertEqual(set(body["platform"]), {"os", "distro", "arch", "session", "shell"})
        self.assertEqual(set(body["limits"]), {"session_tabs_max", "clipboard_clear_seconds", "vault_idle_lock_seconds", "import_max_bytes", "import_max_rows"})
        self.assertTrue(all(type(value) is int and value > 0 for value in body["limits"].values()))
        self.assertEqual(set(body["features"]), FEATURES)
        for name, feature in body["features"].items():
            self.assertEqual(set(feature), {"supported", "reason", "message", "fallback"}, name)
            self.assertIs(type(feature["supported"]), bool)
            self.assertIn(feature["reason"], capabilities.REASONS)
            self.assertTrue(feature["message"])

    def test_the_next_phase_is_not_promised(self) -> None:
        for platform in ("linux", "win32"):
            with mock.patch.object(capabilities.sys, "platform", platform), mock.patch.object(capabilities.shutil, "which", return_value=None):
                features = capabilities.report()["features"]
            self.assertEqual({name for name, feature in features.items() if feature["reason"] == "phase_not_released"}, PHASE_2)
            self.assertFalse(any(features[name]["supported"] for name in PHASE_2))

    def test_what_nobody_has_tried_says_so(self) -> None:
        with mock.patch.object(capabilities.sys, "platform", "linux"), mock.patch.object(capabilities.shutil, "which", return_value="/usr/bin/x"), \
                mock.patch.object(capabilities, "host_installed", return_value=True):
            features = capabilities.report()["features"]
        for name in ("ssh_external", "rdp", "external_open", "vault", "excel_import", "protected_copy"):
            self.assertEqual(features[name]["reason"], "not_verified", name)
        self.assertEqual((features["ssh_external"]["supported"], features["protected_copy"]["supported"]), (True, False))

    def test_what_is_not_installed_says_so(self) -> None:
        with mock.patch.object(capabilities.sys, "platform", "linux"), mock.patch.object(capabilities.shutil, "which", return_value=None), \
                mock.patch.object(capabilities, "host_installed", return_value=False):
            features = capabilities.report()["features"]
        self.assertEqual([(features[name]["supported"], features[name]["reason"]) for name in ("ssh_external", "rdp", "vault", "excel_import")],
                         [(False, "not_installed")] * 2 + [(False, "host_not_available")] * 2)


class LauncherApiTests(LedgerApi):
    def open(self, body: dict, status: int = 200) -> dict:
        response = self.client.post("/api/local/launcher/open", json=body, headers=self.hdrs)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def endpoint(self, asset_id: str, kind: str) -> str:
        return next(endpoint["endpoint_id"] for endpoint in self.asset(asset_id)["endpoints"] if endpoint["kind"] == kind)

    def test_each_kind(self) -> None:
        desktop = Desktop(self, "linux", "mate-terminal", "xfreerdp", "xdg-open")
        web = self.open({"asset_id": WEB, "endpoint_id": self.endpoint(WEB, "web")})
        ssh = self.open({"endpoint_id": self.endpoint(SW, "ssh")})
        rdp = self.open({"endpoint_id": self.endpoint(WIN, "rdp")})
        self.assertEqual([body["mode"] for body in (web, ssh, rdp)], ["external_browser", "external_ssh", "external_rdp"])
        self.assertEqual([set(body) for body in (web, ssh, rdp)], [{"mode", "session_id", "degraded_reason", "message"}] * 3)
        self.assertEqual([body["degraded_reason"] for body in (web, ssh, rdp)], ["phase_not_released", "phase_not_released", None])
        self.assertEqual(desktop.started, [["xdg-open", "https://[2001:db8::9]:8443/x"], ["mate-terminal", "--", "ssh", "192.0.2.1"],
                                           ["mate-terminal", "--", "xfreerdp", "/v:192.0.2.3"]])
        self.assertIn("保险箱", web["message"])  # the monitoring address still holds a login
        self.assertNotIn("保险箱", ssh["message"])
        self.assertNotIn("pw-secret", str(desktop.started) + str(web))

    def test_the_account_goes_to_ssh_only_as_a_name(self) -> None:
        desktop = Desktop(self, "linux", "xterm")
        asset = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "ssh", "host": "192.0.2.9", "port": 2200, "username_hint": "ops"}]})["asset"]
        self.open({"endpoint_id": asset["endpoints"][0]["endpoint_id"]})
        self.assertEqual(desktop.started, [["xterm", "-e", "ssh -p 2200 -l ops 192.0.2.9"]])

    def test_a_domain_account_is_left_out(self) -> None:
        desktop = Desktop(self, "linux", "xfreerdp")
        asset = self.call("POST", "/assets", {"name": "x", "endpoints": [{"kind": "rdp", "host": "192.0.2.9", "username_hint": "CORP\\ops"}]})["asset"]
        body = self.open({"endpoint_id": asset["endpoints"][0]["endpoint_id"]})
        self.assertEqual(desktop.started, [["xfreerdp", "/v:192.0.2.9"]])
        self.assertIn("手动输入账号", body["message"])

    def test_wrong_requests(self) -> None:
        self.assertEqual(self.open({"asset_id": WEB, "endpoint_id": self.endpoint(SW, "ssh")}, 404)["code"], "ENDPOINT_NOT_FOUND")
        self.open({"endpoint_id": "x"}, 404)
        self.open({}, 400)
        self.open({"url": "http://192.0.2.1/"}, 400)
        Desktop(self, "linux")
        self.assertEqual(self.open({"endpoint_id": self.endpoint(SW, "ssh")}, 409)["code"], "CLIENT_NOT_AVAILABLE")

    def test_the_old_route_keeps_ports_and_ipv6(self) -> None:
        desktop = Desktop(self, "linux", "mate-terminal", "xfreerdp", "xdg-open")
        for body in ({"kind": "ssh", "address": "192.0.2.1:2222"}, {"kind": "ssh", "address": "[2001:db8::1]:2222"}, {"kind": "ssh", "address": "192.0.2.1:443"},
                     {"kind": "ssh", "address": "https://192.0.2.1:8443/"}, {"kind": "rdp", "address": "[2001:db8::1]:3390"},
                     {"kind": "browser", "address": "[2001:db8::1]:8081"}, {"kind": "browser", "address": "192.0.2.1:443"}, {"kind": "browser", "address": "192.0.2.1:22"},
                     {"kind": "browser", "address": "2001:db8::1"}, {"kind": "browser", "address": "http://a:pw-secret@192.0.2.1/x"}):
            response = self.client.post("/api/local/system/launch-client", json=body, headers=self.hdrs)
            self.assertEqual(response.status_code, 200, (body, response.text))
            self.assertNotIn("pw-secret", response.text)
        self.assertEqual([command[-1] if command[0] == "xdg-open" else command[2:] for command in desktop.started], [
            ["ssh", "-p", "2222", "192.0.2.1"], ["ssh", "-p", "2222", "2001:db8::1"], ["ssh", "192.0.2.1"], ["ssh", "192.0.2.1"],
            ["xfreerdp", "/v:[2001:db8::1]:3390"], "http://[2001:db8::1]:8081", "https://192.0.2.1", "http://192.0.2.1", "http://[2001:db8::1]", "http://192.0.2.1/x"])
        bad = self.client.post("/api/local/system/launch-client", json={"kind": "ssh", "address": "192.0.2.1:99999"}, headers=self.hdrs)
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
