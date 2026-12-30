"""V4.4 phase 2: the SSH terminal, the keys of hosts and the certificates that the user trusts. The devices are made up."""
import asyncio
import base64
import hashlib
import importlib.util
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import paramiko
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.session_host_protocol import DISCOVERY_FILE, issue_ticket
from app.session_host import ssh_bridge, ssh_ws
from app.utils.ledger_db import _create_tables
from tests._fake_ssh_server import FakeSshServer
from tests.test_v44_session_host_and_vault import ASSET, MASTER, ORIGIN, PORT, REPO, HostCase

HAS_WSPROTO = importlib.util.find_spec("wsproto") is not None
WS_HEADERS = {"Origin": ORIGIN, "Host": f"127.0.0.1:{PORT}"}


def fingerprint(key: paramiko.PKey) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


def write_endpoint(data: Path, endpoint_id: str, host: str, port: int | None, scheme: str = "ssh", asset_id: str = ASSET) -> None:
    """Into a ledger of our own, as the daemon keeps it."""
    connection = sqlite3.connect(data / "ledger.db")
    try:
        if connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone() == (0,):
            _create_tables(connection)
        connection.execute("INSERT OR IGNORE INTO asset (asset_id, name, created_at, updated_at) VALUES (?, '交换机', '', '')", (asset_id,))
        connection.execute("INSERT OR REPLACE INTO login_endpoint (endpoint_id, asset_id, kind, scheme, host, port, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, '', '')",
                           (endpoint_id, asset_id, "ssh" if scheme == "ssh" else "web", scheme, host, port))
        connection.commit()
    finally:
        connection.close()


class SshCase(HostCase):
    def setUp(self) -> None:
        super().setUp()
        logging.getLogger("test.fake-ssh").setLevel(logging.CRITICAL + 1)
        self.init()
        self.put("A", "pw-one")
        self.device = self.serve()

    def serve(self, *args, **more) -> FakeSshServer:
        server = FakeSshServer(*args, **more)
        self.addCleanup(server.close)
        return server

    def body(self, **more) -> dict:
        """The ledger knows this device as "e1" and "e3"."""
        for endpoint_id in ("e1", "e3"):
            write_endpoint(self.data, endpoint_id, "127.0.0.1", self.device.port)
        return {"asset_id": ASSET, "endpoint_id": "e1", "host": "127.0.0.1", "port": self.device.port, "username": "admin", "auth_slot": "A",
                "cols": 100, "rows": 30, **more}

    def open(self, status: int = 200, **more) -> dict:
        return self.ok("POST", "/ssh/sessions", self.body(**more), status)

    def trust(self, opened: dict, status: int = 200, **more) -> dict:
        return self.ok("POST", f"/ssh/sessions/{opened['ssh_session_id']}/trust-host-key",
                       {"fingerprint": opened["host_key_fingerprint"], "accept_change": False, **more}, status)

    def ready(self, **more) -> dict:
        opened = self.open(**more)
        done = self.trust(opened) if opened["status"] == "host_key_untrusted" else opened
        self.assertEqual(done["status"], "ready", done)
        return done

    def items(self) -> list[dict]:
        return self.ok("GET", "/ssh/sessions")["items"]

    def socket(self, ready: dict, ticket: str | None = None, headers: dict | None = None):
        return self.client.websocket_connect(f"{ready['ws_path']}?ticket={ready['ws_ticket'] if ticket is None else ticket}", headers=headers or WS_HEADERS)

    def read(self, terminal, until: bytes) -> bytes:
        found = b""
        while until not in found:
            found += terminal.receive_bytes()
        return found


class HostKeyTests(SshCase):
    def test_an_unknown_host_gets_no_password_until_its_key_is_trusted(self) -> None:
        opened = self.open()
        self.assertEqual((opened["status"], opened["host_key_type"], opened["host_key_fingerprint"], opened["message"]),
                         ("host_key_untrusted", "ecdsa-sha2-nistp256", fingerprint(self.device.key), "首次连接该 SSH 设备，请核对主机密钥指纹"))
        self.assertNotIn("ws_ticket", opened)
        self.assertEqual((self.device.attempts, self.sql("SELECT * FROM ssh_host_key")), ([], []))
        self.refused(409, "HOST_KEY_MISMATCH", "POST", f"/ssh/sessions/{opened['ssh_session_id']}/trust-host-key", {"fingerprint": "SHA256:" + "A" * 43})
        self.assertEqual((self.device.attempts, self.sql("SELECT * FROM ssh_host_key")), ([], []))
        done = self.trust(opened)
        self.assertEqual((done["ssh_session_id"], done["status"], done["auth_slot_used"], done["host_key_fingerprint"], done["ws_path"]),
                         (opened["ssh_session_id"], "ready", "A", fingerprint(self.device.key), f"/api/host/ssh/ws/{opened['ssh_session_id']}"))
        self.assertGreaterEqual(len(done["ws_ticket"]), 32)
        self.assertEqual(self.device.attempts, [("admin", "pw-one")])
        row, = self.sql("SELECT host_port, key_type, sha256_fingerprint, first_seen_at, trusted_at FROM ssh_host_key")
        self.assertEqual(row[:3], (f"127.0.0.1:{self.device.port}", "ecdsa-sha2-nistp256", fingerprint(self.device.key)))
        self.assertTrue(row[3] and row[4])
        self.assertEqual(self.open()["status"], "ready")  # known from now on

    def test_a_changed_key_stops_everything(self) -> None:
        self.ready()
        before = list(self.device.attempts)
        old, self.device.key = self.device.key, paramiko.ECDSAKey.generate()
        changed = self.open()
        self.assertEqual((changed["status"], changed["expected_fingerprint"], changed["host_key_fingerprint"], changed["message"]),
                         ("host_key_changed", fingerprint(old), fingerprint(self.device.key), "高危警告：SSH 主机密钥指纹已变化，已阻断登录！"))
        self.assertEqual(self.device.attempts, before)
        path = f"/ssh/sessions/{changed['ssh_session_id']}/trust-host-key"
        for body in ({"accept_change": False}, {}, {"accept_change": "true"}, {"accept_change": 1}):
            self.assertIn(self.send("POST", path, {"fingerprint": changed["host_key_fingerprint"], **body}).status_code, (400, 409))
        self.assertEqual((self.device.attempts, self.sql("SELECT sha256_fingerprint FROM ssh_host_key")), (before, [(fingerprint(old),)]))
        self.assertEqual(self.trust(changed, accept_change=True)["status"], "ready")
        self.assertEqual(self.sql("SELECT sha256_fingerprint FROM ssh_host_key"), [(fingerprint(self.device.key),)])

    def test_the_key_is_looked_at_again_when_the_login_goes_on(self) -> None:
        opened = self.open()
        self.device.key = paramiko.ECDSAKey.generate()  # somebody else answers now
        self.assertEqual(self.trust(opened)["status"], "host_key_changed")
        self.assertEqual(self.device.attempts, [])

    def test_a_host_with_another_kind_of_key_besides_is_still_known(self) -> None:
        self.ready()
        real = paramiko.Transport.start_server

        def with_two(transport, *args, **more):
            transport.add_server_key(paramiko.Ed25519Key.from_private_key(self.ed25519()))
            return real(transport, *args, **more)

        with mock.patch.object(paramiko.Transport, "start_server", with_two):
            self.assertEqual(self.open()["status"], "ready")

    @staticmethod
    def ed25519():
        import io

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        return io.StringIO(ed25519.Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()).decode())

    def test_a_vault_of_phase_1_gets_the_table(self) -> None:
        self.sql("DROP TABLE ssh_host_key")
        self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])  # phase 1 can still open it
        self.ready()
        self.assertEqual(len(self.sql("SELECT * FROM ssh_host_key")), 1)

    def test_an_answer_that_never_comes_is_forgotten(self) -> None:
        opened = self.open()
        self.clock.now += 301
        self.host.tick()
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        self.assertEqual(self.items(), [])
        self.assertEqual(self.trust(opened, 404)["code"], "SSH_SESSION_NOT_FOUND")


class LoginTests(SshCase):
    def test_a_wrong_password_stops_and_the_other_one_is_never_tried(self) -> None:
        self.put("A", "pw-wrong")
        self.put("B", "pw-one")
        failed = self.trust(self.open())
        self.assertEqual((failed["status"], failed["auth_slot_used"]), ("auth_failed", "A"))
        self.assertTrue(failed["message"])
        self.assertNotIn("ws_ticket", failed)
        self.assertEqual(self.device.attempts, [("admin", "pw-wrong")])
        self.assertEqual(self.items(), [])
        self.assertTrue(self.device.until_gone())
        self.assertEqual(self.ready(auth_slot="B")["auth_slot_used"], "B")  # because the user said so
        self.assertEqual(self.device.attempts[1:], [("admin", "pw-one")])

    def test_the_slot_in_use_is_the_default(self) -> None:
        self.put("A", "pw-old")
        self.put("B", "pw-one")
        first = self.trust(self.open(auth_slot=None))  # nothing is known about which one is in use
        self.assertEqual((first["status"], first["auth_slot_used"]), ("auth_failed", "A"))
        self.ok("POST", "/vault/sets/s1/login-result", {"slot": "B", "success": True})
        self.assertEqual(self.ready(auth_slot=None)["auth_slot_used"], "B")

    def test_a_device_that_asks_by_itself_gets_the_password_once(self) -> None:
        for password, status in (("pw-one", "ready"), ("pw-wrong", "auth_failed")):
            self.device = self.serve(methods=("keyboard-interactive",))
            self.put("A", password)
            self.assertEqual(self.trust(self.open())["status"], status)
            self.assertEqual([entry for entry in self.device.attempts if entry[0] == "interactive"], [("interactive", password)])

    def test_the_login_of_the_same_account_is_used(self) -> None:
        self.put("A", "pw-root", set_id="s2", username="root")
        self.put("A", "pw-ops", set_id="s3", username="ops", endpoint_id="e3")
        self.device.users = {"admin": "pw-one", "root": "pw-root", "ops": "pw-ops"}
        self.assertEqual(self.ready(username="root")["status"], "ready")
        self.assertEqual(self.ready(username="", endpoint_id="e3")["status"], "ready")
        self.assertEqual(self.device.attempts, [("root", "pw-root"), ("ops", "pw-ops")])
        connections = self.device.connections
        self.refused(404, "CREDENTIAL_NOT_FOUND", "POST", "/ssh/sessions", self.body(username="nobody"))
        self.refused(409, "SLOT_EMPTY", "POST", "/ssh/sessions", self.body(auth_slot="B"))
        self.assertEqual(self.device.connections, connections)

    def test_a_login_of_another_way_in_is_not_used(self) -> None:
        self.put("A", "pw-web", set_id="s2", username="webadmin", endpoint_id="e3")
        for username in ("webadmin", ""):
            if not username:
                self.ok("DELETE", "/vault/sets/s1")
            self.refused(404, "CREDENTIAL_NOT_FOUND", "POST", "/ssh/sessions", self.body(username=username))
        self.assertEqual(self.device.connections, 0)
        self.assertEqual(self.open(username="webadmin", endpoint_id="e3")["status"], "host_key_untrusted")

    def test_with_the_key_of_the_user(self) -> None:
        home = self.data.with_name("home")
        (home / ".ssh").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home), "SSH_AUTH_SOCK": ""}), mock.patch.object(paramiko, "Agent") as agent:
            agent.return_value.get_keys.return_value = ()
            self.refused(409, "SSH_KEY_UNAVAILABLE", "POST", "/ssh/sessions", self.body(auth_slot="key"))
            key = paramiko.ECDSAKey.generate()
            key.write_private_key_file(str(home / ".ssh" / "id_ecdsa"))
            paramiko.ECDSAKey.generate().write_private_key_file(str(home / ".ssh" / "id_rsa"))  # a second one, not tried either
            self.device.methods, self.device.public_key = ("publickey",), key.get_base64()
            self.assertEqual(self.ready(auth_slot="key")["auth_slot_used"], "key")
            self.device.public_key = ""
            self.assertEqual(self.open(auth_slot="key")["status"], "auth_failed")
        self.assertEqual({entry[1] for entry in self.device.attempts}, {"key:" + key.get_base64()})

    def test_a_password_goes_only_where_the_ledger_says(self) -> None:
        other = self.serve()
        body = self.body()
        write_endpoint(self.data, "theirs", "127.0.0.1", other.port, asset_id="b" * 32)
        write_endpoint(self.data, "web", "127.0.0.1", self.device.port, "https")
        for slot in ("A", "key"):
            for wrong, status, code in (({"port": other.port}, 409, "ENDPOINT_CHANGED"), ({"host": "192.0.2.9"}, 409, "ENDPOINT_CHANGED"),
                                        ({"endpoint_id": "none"}, 404, "ENDPOINT_NOT_FOUND"), ({"endpoint_id": "theirs", "port": other.port}, 404, "ENDPOINT_NOT_FOUND"),
                                        ({"asset_id": "c" * 32}, 404, "ENDPOINT_NOT_FOUND"), ({"endpoint_id": ""}, 400, "INVALID_INPUT"), ({"endpoint_id": None}, 400, "INVALID_INPUT"),
                                        ({"endpoint_id": "web"}, 400, "INVALID_INPUT")):
                self.refused(status, code, "POST", "/ssh/sessions", {**body, "auth_slot": slot, **wrong})
        (self.data / "ledger.db").unlink()
        self.refused(404, "ENDPOINT_NOT_FOUND", "POST", "/ssh/sessions", body)
        self.assertEqual((self.device.connections, other.connections), (0, 0))

    def test_what_is_refused_before_anything_is_connected(self) -> None:
        for wrong in ({"host": "-oProxyCommand=x"}, {"host": ""}, {"host": "a b"}, {"host": None}, {"port": 0}, {"port": 65536}, {"port": "22"}, {"port": True},
                      {"cols": 0}, {"rows": 100000}, {"cols": "120"}, {"username": "a\nb"}, {"auth_slot": "C"}, {"asset_id": ""}, {"asset_id": None}):
            self.refused(400, "INVALID_INPUT", "POST", "/ssh/sessions", self.body(**wrong))
        self.ok("POST", "/vault/lock", {})
        self.refused(423, "VAULT_LOCKED", "POST", "/ssh/sessions", self.body())
        self.refused(401, "SESSION_REQUIRED", "GET", "/ssh/sessions", headers={"X-NM-Host-Session": ""})
        self.assertEqual(self.device.connections, 0)

    def test_a_device_that_cannot_be_reached(self) -> None:
        self.device.close()
        self.refused(502, "SSH_CONNECT_FAILED", "POST", "/ssh/sessions", self.body())
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        with mock.patch.object(ssh_bridge, "HANDSHAKE_SECONDS", 0.3):
            body = self.body(port=silent.getsockname()[1])
            write_endpoint(self.data, "e1", "127.0.0.1", body["port"])
            self.refused(502, "SSH_CONNECT_FAILED", "POST", "/ssh/sessions", body)
        self.assertEqual(self.items(), [])

    def test_not_more_than_so_many(self) -> None:
        first = self.ready()
        with mock.patch.object(ssh_bridge, "MAX_SESSIONS", 1):
            self.refused(409, "SSH_SESSION_LIMIT", "POST", "/ssh/sessions", self.body())
            self.ok("DELETE", f"/ssh/sessions/{first['ssh_session_id']}")
            self.ready()

    def test_paramiko_stays_as_it_was(self) -> None:
        names = ("_preferred_kex", "_preferred_keys", "_preferred_ciphers", "_preferred_macs", "_preferred_pubkeys")
        before = [getattr(paramiko.Transport, name) for name in names]
        with mock.patch("app.core.config_backup._enable_legacy_ssh_algorithms") as legacy:
            self.ready()
            self.open()
        legacy.assert_not_called()
        self.assertEqual([getattr(paramiko.Transport, name) for name in names], before)

    def test_without_websockets_there_is_no_terminal(self) -> None:
        self.host.ssh.usable = False
        self.refused(501, "SSH_TERMINAL_UNAVAILABLE", "POST", "/ssh/sessions", self.body())
        self.assertEqual(self.device.connections, 0)

    def test_no_password_is_in_an_answer_or_the_log(self) -> None:
        logger = logging.getLogger("network_monitor.session_host")
        logger.setLevel(logging.DEBUG)
        with self.assertLogs(logger, "DEBUG") as logs:
            logger.info("-")
            opened = self.open()
            ready = self.trust(opened)
            listed = self.items()
        self.assertNotIn("pw-one", json.dumps([opened, ready, listed]) + "".join(logs.output))
        self.assertNotIn(ready["ws_ticket"], json.dumps(listed) + "".join(logs.output))


class TerminalTests(SshCase):
    def test_both_ways(self) -> None:
        with self.socket(self.ready()) as terminal:
            self.read(terminal, b"welcome")
            terminal.send_bytes("显示 version\r".encode())
            self.assertEqual(self.read(terminal, b"\r"), "显示 version\r".encode())
            terminal.send_text("ls ä\r")
            self.assertEqual(self.read(terminal, b"\r"), "ls ä\r".encode())
            terminal.send_text('{"type": "ping"}')
            self.assertEqual(terminal.receive_json(), {"type": "pong"})
            terminal.send_text('{"type": "resize", "cols": 200, "rows": 50}')
            for wrong in ('{"type": "resize", "cols": 0, "rows": 50}', '{"type": "resize", "cols": "9", "rows": 5}', '{"type": "resize"}'):
                terminal.send_text(wrong)  # neither a size nor something to type
            terminal.send_text('{"a": 1}')
            self.assertEqual(self.read(terminal, b"}"), b'{"a": 1}')
        self.assertEqual(self.device.sizes, [(100, 30), (200, 50)])
        self.assertNotIn(b"resize", self.device.typed)
        self.assertTrue(self.device.until_gone())  # with the page goes the login
        self.assertEqual(self.items(), [])

    def test_a_lot_of_output_arrives_whole(self) -> None:
        with self.socket(self.ready()) as terminal:
            self.read(terminal, b"welcome\r\n")
            terminal.send_bytes(b"flood")
            self.assertEqual(self.read(terminal, b"END"), b"x" * 1024 * 1024 + b"END")

    def test_the_device_ends_it(self) -> None:
        with self.socket(self.ready()) as terminal:
            terminal.send_bytes(b"exit\r")
            with self.assertRaises(WebSocketDisconnect) as ended:
                while True:
                    terminal.receive_bytes()
            self.assertEqual(ended.exception.code, 1000)
        self.assertEqual(self.items(), [])

    def refuse(self, *args, **more) -> None:
        with self.assertRaises(WebSocketDisconnect), self.socket(*args, **more):
            self.fail("was let in")

    def test_only_the_page_that_opened_it_and_only_once(self) -> None:
        ready = self.ready()
        other = "http://127.0.0.1:19521"
        for headers in ({**WS_HEADERS, "Origin": "http://evil.example"}, {**WS_HEADERS, "Origin": other}, {"Host": WS_HEADERS["Host"]}, {**WS_HEADERS, "Origin": "null"},
                        {**WS_HEADERS, "Host": "evil.example"}, {**WS_HEADERS, "Host": f"localhost:{PORT}"}):
            self.refuse(ready, headers=headers)
        for ticket in ("", "x" * 43, "%ff%C3", ready["ws_ticket"] + "x"):
            self.refuse(ready, ticket=ticket)
        self.refuse({**ready, "ws_path": "/api/host/ssh/ws/other"})
        self.refuse({**ready, "ws_path": "/api/host/vault/status"})
        with self.socket(ready) as terminal:
            self.read(terminal, b"welcome")
            self.refuse(ready)  # used up
            terminal.send_bytes(b"still here")
            self.read(terminal, b"still here")

    def test_a_ticket_that_nobody_uses_ends(self) -> None:
        ready = self.ready()
        self.clock.now += 61
        self.refuse(ready)
        self.host.tick()
        self.assertEqual(self.items(), [])
        self.assertTrue(self.device.until_gone())

    def test_the_list_is_what_the_window_asks_before_it_closes(self) -> None:
        self.assertEqual(self.ok("GET", "/ssh/sessions"), {"items": [], "active_count": 0})
        waiting = self.open()
        self.assertEqual([self.ok("GET", "/ssh/sessions")[name] for name in ("active_count",)], [0])
        ready = self.trust(waiting)
        listed = self.ok("GET", "/ssh/sessions")
        item, = listed["items"]
        self.assertEqual(listed["active_count"], 1)
        self.assertEqual(set(item), {"ssh_session_id", "asset_id", "endpoint_id", "host", "port", "username", "status", "auth_slot_used", "started_at", "last_activity_at"})
        self.assertEqual((item["ssh_session_id"], item["asset_id"], item["endpoint_id"], item["host"], item["port"], item["username"], item["status"], item["auth_slot_used"]),
                         (ready["ssh_session_id"], ASSET, "e1", "127.0.0.1", self.device.port, "admin", "ready", "A"))

    def test_closed_by_the_user(self) -> None:
        ready = self.ready()
        with self.socket(ready) as terminal:
            self.read(terminal, b"welcome")
            self.assertEqual(self.ok("DELETE", f"/ssh/sessions/{ready['ssh_session_id']}"), {"closed": True})
            with self.assertRaises(WebSocketDisconnect) as ended:
                terminal.receive_bytes()
            self.assertEqual(ended.exception.code, 1000)
        self.assertTrue(self.device.until_gone())
        self.refused(404, "SSH_SESSION_NOT_FOUND", "DELETE", f"/ssh/sessions/{ready['ssh_session_id']}")

    def test_a_locked_vault_ends_all_of_them(self) -> None:
        def by_time() -> None:
            self.clock.now += 600
            self.host.tick()

        for lock in (lambda: self.ok("POST", "/vault/lock", {}), self.host.system_locked, by_time, self.host.close):
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            unused, ready = self.ready(), self.ready()
            with self.socket(ready) as terminal:
                self.read(terminal, b"welcome")
                lock()
                self.assertTrue(self.device.until_gone())
                with self.assertRaises(WebSocketDisconnect) as ended:
                    terminal.receive_bytes()
                self.assertEqual(ended.exception.code, 4423)
            self.assertEqual(self.host.ssh.list(), {"items": [], "active_count": 0})
            self.refuse(unused)

    def test_locked_while_it_connects(self) -> None:
        self.device.mute = True
        answers: list = []
        other = TestClient(self.client.app, base_url=f"http://127.0.0.1:{PORT}")
        thread = threading.Thread(target=lambda: answers.append(other.post("/api/host/ssh/sessions", json=self.body(), headers={"Origin": ORIGIN, "X-NM-Host-Session": self.token})))
        thread.start()
        end = time.monotonic() + 5
        while not self.device.connections and time.monotonic() < end:
            time.sleep(0.01)
        time.sleep(0.1)
        begun = time.monotonic()
        self.host.vault.lock()
        self.host.vault.unlock(MASTER)  # even so: what was begun before is over
        thread.join(5)
        self.assertLess(time.monotonic() - begun, 3)
        self.assertEqual((answers[0].status_code, answers[0].json()["code"]), (423, "VAULT_LOCKED"))
        self.assertEqual((self.device.attempts, self.items()), ([], []))

    def test_typing_keeps_the_vault_open_and_output_does_not(self) -> None:
        with self.socket(self.ready()) as terminal:
            self.read(terminal, b"welcome")
            self.clock.now += 500
            terminal.send_text('{"type": "ping"}')
            self.assertEqual(terminal.receive_json(), {"type": "pong"})
            self.assertEqual(self.host.vault.status()["idle_remaining_seconds"], 100)
            terminal.send_bytes(b"x")
            self.read(terminal, b"x")
            self.assertEqual(self.host.vault.status()["idle_remaining_seconds"], 600)


class DeafServer(FakeSshServer):
    """Says welcome, and then never reads what is typed: after 2 MB there is no room left on the way to it."""

    def shell(self, channel: paramiko.Channel) -> None:
        channel.sendall(b"welcome\r\n")
        self.kept = channel  # else it would be closed


class DeafDeviceTests(SshCase):
    """A device that has stopped to read must not keep a terminal that nobody looks at any more."""

    PASTE = b"x" * 1024 * 1024

    def setUp(self) -> None:
        super().setUp()
        self.device = DeafServer()
        self.addCleanup(self.device.close)
        self.addCleanup(self.host.ssh.close_all)  # before the device: whatever still waits for it is let go

    def talk(self, pastes: int, *, leave: bool) -> tuple[bool, list[dict]]:
        """Whether the terminal has ended within a few seconds, and what the page was sent."""
        ready, sent = self.ready(), []

        async def run() -> bool:
            coming: asyncio.Queue = asyncio.Queue()

            async def send(message: dict) -> None:
                sent.append(message)

            coming.put_nowait({"type": "websocket.connect"})
            scope = {"type": "websocket", "path": ready["ws_path"], "query_string": f"ticket={ready['ws_ticket']}".encode(),
                     "headers": [(name.lower().encode(), value.encode()) for name, value in WS_HEADERS.items()]}
            task = asyncio.create_task(ssh_ws.serve(scope, coming.get, send, self.host.ssh, WS_HEADERS["Host"], lambda origin: origin == ORIGIN))
            for _ in range(pastes):
                coming.put_nowait({"type": "websocket.receive", "bytes": self.PASTE})
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)  # it is stuck now
            if leave:
                self.assertFalse(task.done())
                self.assertEqual(len(self.host.ssh.list()["items"]), 1)
                coming.put_nowait({"type": "websocket.disconnect", "code": 1001})
            done, _ = await asyncio.wait({task}, timeout=3)
            if not done:
                self.host.ssh.close_all()
                await asyncio.wait({task}, timeout=5)
            return bool(done)

        return asyncio.run(run()), sent

    def test_the_page_leaves_while_the_device_does_not_read(self) -> None:
        ended, _ = self.talk(3, leave=True)
        self.assertTrue(ended, "the terminal still waits for the device")
        self.assertEqual(self.items(), [])
        self.assertTrue(self.device.until_gone())

    def test_what_waits_for_the_device_has_a_limit(self) -> None:
        ended, sent = self.talk(12, leave=False)
        self.assertTrue(ended, "it goes on collecting")
        self.assertEqual((sent[-1]["type"], sent[-1]["code"]), ("websocket.close", 1000))
        self.assertEqual(self.items(), [])

    def test_no_place_is_lost(self) -> None:
        with mock.patch.object(ssh_bridge, "MAX_SESSIONS", 1):
            for _ in range(2):
                self.assertTrue(self.talk(3, leave=True)[0])


class CertificateTests(HostCase):
    SHA = "ab" * 32

    def setUp(self) -> None:
        super().setUp()
        self.init()
        self.host.browser = mock.Mock()

    def pins(self, query: str = "") -> list[dict]:
        return self.ok("GET", "/certs/pins" + query)["items"]

    def pin(self, status: int = 200, **more) -> dict:
        return self.ok("POST", "/certs/pins", {"host_port": "192.0.2.1:443", "sha256": self.SHA, **more}, status)

    def test_kept_found_and_revoked(self) -> None:
        self.assertEqual(self.pins(), [])
        made = self.pin(cn="fw.example", note="机房")["pin"]
        self.assertEqual({name: made[name] for name in ("host_port", "sha256", "cn", "note")},
                         {"host_port": "192.0.2.1:443", "sha256": self.SHA, "cn": "fw.example", "note": "机房"})
        self.assertTrue(made["pinned_at"])
        self.pin(host_port="[2001:DB8::1]:8443", sha256=":".join(["CD"] * 32))
        self.assertEqual([(row["host_port"], row["sha256"]) for row in self.pins()], [("192.0.2.1:443", self.SHA), ("[2001:db8::1]:8443", "cd" * 32)])
        self.assertEqual([row["host_port"] for row in self.pins("?host_port=192.0.2.1:443")], ["192.0.2.1:443"])
        self.assertEqual(self.pins("?host_port=192.0.2.9:443"), [])
        self.assertEqual(self.sql("SELECT host_port, sha256_fingerprint, subject_cn, note FROM cert_pin WHERE note <> ''"), [("192.0.2.1:443", self.SHA, "fw.example", "机房")])
        self.host.browser.revoke_cert_pin.assert_not_called()
        for path, host_port in (("192.0.2.1:443", "192.0.2.1:443"), ("%5B2001%3Adb8%3A%3A1%5D%3A8443", "[2001:db8::1]:8443")):
            self.assertEqual(self.ok("DELETE", "/certs/pins/" + path), {"revoked": True})
            self.host.browser.revoke_cert_pin.assert_called_with(host_port)
        self.assertEqual(self.pins(), [])

    def test_a_changed_pin_ends_what_the_browser_had_let_through(self) -> None:
        self.pin()
        self.pin()
        self.host.browser.revoke_cert_pin.assert_not_called()
        for more in ({}, {"accept_change": False}):  # as for a host key: a changed one only if the user says so
            self.assertEqual(self.pin(409, sha256="cd" * 32, **more)["code"], "CERT_CHANGED")
        self.assertEqual(self.pin(400, sha256="cd" * 32, accept_change=1)["code"], "INVALID_INPUT")
        self.assertEqual(self.pins()[0]["sha256"], self.SHA)
        self.host.browser.revoke_cert_pin.assert_not_called()
        self.pin(sha256="cd" * 32, accept_change=True)
        self.assertEqual(self.pins()[0]["sha256"], "cd" * 32)
        self.host.browser.revoke_cert_pin.assert_called_once_with("192.0.2.1:443")

    def test_a_browser_that_fails_is_not_passed_over(self) -> None:
        self.pin()
        self.host.browser.revoke_cert_pin.side_effect = RuntimeError("x")
        self.refused(500, "CERT_REVOKE_INCOMPLETE", "DELETE", "/certs/pins/192.0.2.1:443")
        self.assertEqual(self.pins(), [])  # the pin itself is gone all the same
        self.host.browser.revoke_cert_pin.side_effect = None
        self.assertEqual(self.ok("DELETE", "/certs/pins/192.0.2.1:443"), {"revoked": True})

    def test_a_change_that_the_browser_has_not_heard_of_is_not_a_success_the_second_time(self) -> None:
        self.pin()
        revoke = self.host.browser.revoke_cert_pin
        revoke.side_effect = RuntimeError("x")
        for more in ({"accept_change": True}, {"accept_change": True}, {}):  # the pin is the new one from the first time on
            self.assertEqual(self.pin(500, sha256="cd" * 32, **more)["code"], "CERT_REVOKE_INCOMPLETE")
        self.assertEqual(revoke.call_count, 3)
        self.pin(host_port="192.0.2.2:443")  # another device has nothing to do with it
        self.assertEqual(revoke.call_count, 3)
        revoke.side_effect = None
        self.pin(sha256="cd" * 32)
        self.assertEqual(revoke.call_args_list, [mock.call("192.0.2.1:443")] * 4)
        self.pin(sha256="cd" * 32)  # done with
        self.assertEqual(revoke.call_count, 4)
        self.pin(sha256="cd" * 32, accept_change=True)  # whoever says so means it
        self.assertEqual(revoke.call_count, 5)

    def test_nor_is_a_new_pin_after_one_that_was_not_wholly_revoked(self) -> None:
        self.pin()
        revoke = self.host.browser.revoke_cert_pin
        revoke.side_effect = RuntimeError("x")
        self.refused(500, "CERT_REVOKE_INCOMPLETE", "DELETE", "/certs/pins/192.0.2.1:443")
        self.assertEqual(self.pin(500, sha256="cd" * 32)["code"], "CERT_REVOKE_INCOMPLETE")
        revoke.side_effect = None
        self.pin(sha256="cd" * 32)
        self.assertEqual(revoke.call_count, 3)

    def test_what_is_refused(self) -> None:
        for wrong in ({"host_port": "192.0.2.1"}, {"host_port": "https://192.0.2.1:443"}, {"host_port": "a b:443"}, {"host_port": ":443"}, {"host_port": "x:0"}, {"host_port": None},
                      {"sha256": "ab"}, {"sha256": "zz" * 32}, {"sha256": None}, {"note": "x" * 201}, {"cn": "a\nb"}):
            self.assertEqual(self.pin(400, **wrong)["code"], "INVALID_INPUT", wrong)
        self.pin()
        self.ok("POST", "/vault/lock", {})
        self.assertEqual(self.pin(423)["code"], "VAULT_LOCKED")
        self.refused(423, "VAULT_LOCKED", "DELETE", "/certs/pins/192.0.2.1:443")
        self.assertEqual(len(self.pins()), 1)  # no secret, and the browser needs it

    def test_a_vault_of_phase_1_gets_the_table(self) -> None:
        self.sql("DROP TABLE cert_pin")
        self.assertEqual(self.pins(), [])
        self.pin()
        self.assertEqual(len(self.pins()), 1)

    def test_without_a_vault(self) -> None:
        self.host.close()
        self.data = self.data.with_name("fresh")
        self.boot()
        self.assertEqual(self.pins(), [])
        self.assertEqual(self.pin(423)["code"], "VAULT_LOCKED")
        self.assertFalse((self.data / "vault.db").exists())


@unittest.skipUnless(HAS_WSPROTO, "wsproto is not installed")
class RealProcessTests(unittest.TestCase):
    """The program itself, and a client of its own: RFC 6455 as uvicorn and wsproto speak it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.remove, tmp)
        logging.getLogger("test.fake-ssh").setLevel(logging.CRITICAL + 1)
        self.run_dir, self.data = Path(tmp.name) / "run", Path(tmp.name) / "app" / "data"
        self.run_dir.mkdir()
        self.device = self.serve()
        self.process = subprocess.Popen([sys.executable, "-B", "-m", "app.main", "--session-host", "--runtime-dir", str(self.run_dir), "--data-dir", str(self.data)],
                                        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.kill_tree, self.process)
        end = time.monotonic() + 20
        while not (self.run_dir / DISCOVERY_FILE).exists():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)
        info = json.loads((self.run_dir / DISCOVERY_FILE).read_text())
        self.port = info["port"]
        self.token = ""
        self.token = self.call("POST", "/auth/exchange", {"ticket": issue_ticket(info["secret"], ORIGIN)[0]})["session_token"]
        self.call("POST", "/vault/init", {"master_password": MASTER})
        write_endpoint(self.data, "e1", "127.0.0.1", self.device.port)
        self.call("PUT", "/vault/sets/s1/slots/A", {"asset_id": ASSET, "username": "admin", "password": "pw-one"})

    def serve(self, kind: type[FakeSshServer] = FakeSshServer) -> FakeSshServer:
        device = kind()
        self.addCleanup(device.close)
        return device

    @staticmethod
    def kill_tree(process: subprocess.Popen) -> None:
        """In a virtual environment of Windows python.exe only starts the real one, which holds ``session-host.log`` open."""
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                process.kill()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)

    @staticmethod
    def remove(tmp: tempfile.TemporaryDirectory, seconds: float = 10.0) -> None:
        """``process`` may be only the starter: Windows lets go of the files a moment after the real one has ended."""
        end = time.monotonic() + seconds
        while True:
            try:
                return tmp.cleanup()
            except PermissionError:
                if time.monotonic() >= end:
                    raise
                time.sleep(0.1)

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        import requests

        answer = requests.request(method, f"http://127.0.0.1:{self.port}/api/host{path}", json=body, headers={"Origin": ORIGIN, "X-NM-Host-Session": self.token}, timeout=20)
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()

    def ready(self) -> dict:
        opened = self.call("POST", "/ssh/sessions", {"asset_id": ASSET, "endpoint_id": "e1", "host": "127.0.0.1", "port": self.device.port, "username": "admin",
                                                     "auth_slot": "A", "cols": 120, "rows": 36})
        if opened["status"] == "host_key_untrusted":
            opened = self.call("POST", f"/ssh/sessions/{opened['ssh_session_id']}/trust-host-key", {"fingerprint": opened["host_key_fingerprint"], "accept_change": False})
        self.assertEqual(opened["status"], "ready")
        return opened

    def dial(self, ready: dict, origin: str = ORIGIN):
        client = WsClient(self.port, f"{ready['ws_path']}?ticket={ready['ws_ticket']}", origin)
        self.addCleanup(client.close)
        return client

    def test_a_terminal_from_end_to_end(self) -> None:
        ready = self.ready()
        self.assertEqual(self.dial(ready, "http://evil.example").refused, 403)
        terminal = self.dial(ready)
        self.assertIsNone(terminal.refused)
        self.assertEqual(self.dial(ready).refused, 403)
        self.assertIn(b"welcome", terminal.read(b"welcome"))
        terminal.send("dis 版本\r".encode())
        self.assertIn("dis 版本".encode(), terminal.read(b"\r"))
        terminal.send('{"type":"resize","cols":180,"rows":44}')
        terminal.send('{"type":"ping"}')
        self.assertEqual(json.loads(terminal.text()), {"type": "pong"})
        terminal.send(b"flood")
        self.assertEqual(len(terminal.read(b"END")), 1024 * 1024 + 3)
        self.assertEqual(self.device.sizes, [(120, 36), (180, 44)])
        self.assertEqual(self.call("GET", "/ssh/sessions")["active_count"], 1)
        self.call("POST", "/vault/lock", {})
        self.assertEqual(terminal.closed(), 4423)
        self.assertTrue(self.device.until_gone())
        self.assertEqual(self.call("GET", "/ssh/sessions"), {"items": [], "active_count": 0})

    def test_a_page_that_goes_away_from_a_device_that_does_not_read(self) -> None:
        self.device = self.serve(DeafServer)
        write_endpoint(self.data, "e1", "127.0.0.1", self.device.port)
        terminal = self.dial(self.ready())
        terminal.read(b"welcome")
        for _ in range(12):
            terminal.send(b"x" * 256 * 1024)
        time.sleep(0.5)
        self.assertEqual(self.call("GET", "/ssh/sessions")["active_count"], 1)
        terminal.close()
        end = time.monotonic() + 5
        while self.call("GET", "/ssh/sessions")["items"]:
            self.assertLess(time.monotonic(), end, "the session is still there")
            time.sleep(0.05)
        self.assertTrue(self.device.until_gone())

    def test_a_folder_that_is_still_in_use_is_removed_a_moment_later(self) -> None:
        tmp = mock.Mock()
        tmp.cleanup.side_effect = [PermissionError(13, "WinError 32"), None]
        self.remove(tmp)
        self.assertEqual(tmp.cleanup.call_count, 2)
        tmp.cleanup.side_effect = PermissionError(13, "WinError 32")
        with self.assertRaises(PermissionError):  # for ever is not passed over
            self.remove(tmp, 0.2)

    @unittest.skipUnless(os.name == "posix", "SIGTERM")
    def test_the_end_of_the_program_ends_the_logins(self) -> None:
        terminal = self.dial(self.ready())
        terminal.read(b"welcome")
        self.process.send_signal(signal.SIGTERM)
        self.assertIn(terminal.closed(), (4423, 1012, 1006))
        self.assertTrue(self.device.until_gone())
        self.assertEqual(self.process.wait(10), 0)
        with sqlite3.connect(self.data / "vault.db") as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM ssh_host_key").fetchone(), (1,))
        connection.close()


class WsClient:
    def __init__(self, port: int, target: str, origin: str) -> None:
        from wsproto import ConnectionType, WSConnection
        from wsproto.events import AcceptConnection, RejectConnection, Request

        self.refused: int | None = None
        self._socket = socket.create_connection(("127.0.0.1", port), timeout=10)
        self._ws, self._waiting = WSConnection(ConnectionType.CLIENT), []
        self._socket.sendall(self._ws.send(Request(host=f"127.0.0.1:{port}", target=target, extra_headers=[(b"Origin", origin.encode())])))
        answer = self._next()
        if isinstance(answer, RejectConnection):
            self.refused = answer.status_code
        elif not isinstance(answer, AcceptConnection):
            raise AssertionError(answer)

    def _next(self):
        while not self._waiting:
            data = self._socket.recv(65536)
            self._ws.receive_data(data or None)
            self._waiting = list(self._ws.events())
        return self._waiting.pop(0)

    def send(self, data: bytes | str) -> None:
        from wsproto.events import BytesMessage, TextMessage

        self._socket.sendall(self._ws.send(TextMessage(data=data) if isinstance(data, str) else BytesMessage(data=data)))

    def read(self, until: bytes) -> bytes:
        found = b""
        while until not in found:
            event = self._next()
            found += event.data
        return found

    def text(self) -> str:
        event = self._next()
        while not event.message_finished:
            event.data += self._next().data
        return event.data

    def closed(self) -> int:
        from wsproto.events import CloseConnection

        while not isinstance(event := self._next(), CloseConnection):
            pass
        return event.code

    def close(self) -> None:
        self._socket.close()


if __name__ == "__main__":
    unittest.main()
