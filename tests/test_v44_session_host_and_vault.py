"""V4.4 module 4: the session host and its vault with two passwords per login. All data here is made up."""
import io
import json
import logging
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from cryptography.exceptions import InvalidTag
from starlette.testclient import TestClient

from app.core.session_host_client import HostError as DaemonHostError
from app.core.session_host_client import SessionHostClient
from app.core.session_host_protocol import DISCOVERY_FILE, INTERNAL_PREFIX, issue_ticket, sign_request
from app.session_host import backup_file, clipboard, crypto, system_events
from app.session_host.host import SessionHost
from app.session_host.supervisor import SessionHostSupervisor, host_enabled
from app.session_host.web import create_host_app

REPO = Path(__file__).resolve().parents[1]
SECRET, PORT = "k" * 48, 19777
ORIGIN = "http://127.0.0.1:19520"
MASTER, OTHER = "correct horse battery", "another long password"
ASSET, ASSET_2 = "a" * 32, "b" * 32
FAST = crypto.KdfParams(memory_kib=64, iterations=1, lanes=1)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Board(clipboard.Backend):
    """A clipboard in memory."""

    warning = None

    def __init__(self) -> None:
        self.text = ""

    def write(self, text: str) -> None:
        self.text = text

    def clear_if(self, ours) -> bool:
        if not ours(self.text):
            return False
        self.text = ""
        return True


class HostCase(unittest.TestCase):
    KDF = FAST

    def setUp(self) -> None:
        logging.getLogger("network_monitor.session_host").setLevel(logging.CRITICAL)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"
        self.clock, self.board = Clock(), Board()
        self.boot()

    def boot(self) -> None:
        self.host = SessionHost(self.data, clock=self.clock, clipboard=self.board, kdf=self.KDF)
        self.addCleanup(self.host.close)
        self.client = TestClient(create_host_app(self.host, SECRET, PORT), base_url=f"http://127.0.0.1:{PORT}")
        self.token = self.exchange().json()["session_token"]

    def exchange(self, ticket: str | None = None, origin: str = ORIGIN, **headers):
        return self.client.post("/api/host/auth/exchange", json={"ticket": ticket or issue_ticket(SECRET, origin)[0]},
                                headers={"Origin": origin, **headers})

    def send(self, method: str, path: str, body=None, headers=None, **more):
        return self.client.request(method, "/api/host" + path, headers={"Origin": ORIGIN, "X-NM-Host-Session": self.token, **(headers or {})},
                                   **({"json": body} if body is not None else {}), **more)

    def ok(self, method: str, path: str, body=None, status: int = 200, **more):
        response = self.send(method, path, body, **more)
        self.assertEqual(response.status_code, status, response.text[:400])
        return response.json()

    def refused(self, status: int, code: str, method: str, path: str, body=None, **more) -> dict:
        answer = self.ok(method, path, body, status, **more)
        self.assertEqual((answer["code"], answer["detail"]["code"]), (code, code))
        self.assertTrue(answer["detail"]["message"])
        return answer

    def internal(self, action: str, body: dict, status: int = 200) -> dict:
        raw = json.dumps(body).encode()
        response = self.client.post(INTERNAL_PREFIX + action, content=raw, headers=sign_request(SECRET, action, raw))
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def init(self) -> None:
        self.ok("POST", "/vault/init", {"master_password": MASTER})

    def put(self, slot: str = "A", password: str = "pw-one", set_id: str = "s1", **more) -> dict:
        return self.ok("PUT", f"/vault/sets/{set_id}/slots/{slot}", {"asset_id": ASSET, "username": "admin", "password": password, **more})

    def reveal(self, slot: str = "A", set_id: str = "s1") -> str:
        return self.ok("POST", f"/vault/sets/{set_id}/slots/{slot}/reveal", {"master_password": MASTER})["password"]

    def sets(self, asset_id: str = ASSET) -> list[dict]:
        return self.ok("GET", f"/vault/sets?asset_id={asset_id}")

    def sql(self, query: str, *values) -> list[tuple]:
        connection = sqlite3.connect(self.data / "vault.db")
        try:
            rows = connection.execute(query, values).fetchall()
            connection.commit()
            return rows
        finally:
            connection.close()


class DoorTests(HostCase):
    """Who may talk to the host at all."""

    def test_a_ticket_opens_one_session_once(self) -> None:
        ticket = issue_ticket(SECRET, ORIGIN)[0]
        first = self.exchange(ticket)
        self.assertEqual((first.status_code, first.json()["expires_in"]), (200, 3600))
        self.assertGreaterEqual(len(first.json()["session_token"]), 32)
        self.assertEqual(self.exchange(ticket).status_code, 403)

    def test_a_ticket_of_another_page_or_secret_or_time_is_refused(self) -> None:
        for ticket in (issue_ticket(SECRET, "http://127.0.0.1:1")[0], issue_ticket("x" * 40, ORIGIN)[0],
                       issue_ticket(SECRET, ORIGIN, now=time.time() - 60)[0], "x", "x.y", "é.é"):
            self.assertEqual(self.exchange(ticket).status_code, 403, ticket)

    def test_only_pages_of_this_computer(self) -> None:
        for origin in ("http://evil.example", "https://127.0.0.1:19520", "http://127.0.0.1.evil.example:80", "null", "http://127.0.0.1:19520/x",
                       "http://192.0.2.1:19520", ""):
            response = self.exchange(issue_ticket(SECRET, origin)[0], origin)
            self.assertEqual(response.status_code, 403, origin)
            self.assertNotIn("access-control-allow-origin", response.headers)

    def test_a_rebound_host_name_is_refused(self) -> None:
        for name in ("evil.example", f"evil.example:{PORT}", "127.0.0.1", f"localhost:{PORT}", "127.0.0.1:1"):
            self.assertEqual(self.exchange(Host=name).status_code, 403, name)
            self.assertEqual(self.send("GET", "/vault/status", headers={"Host": name}).status_code, 403, name)

    def test_the_session_is_needed_and_belongs_to_its_page(self) -> None:
        self.assertEqual(self.ok("GET", "/vault/status")["state"], "uninitialized")
        self.refused(401, "SESSION_REQUIRED", "GET", "/vault/status", headers={"X-NM-Host-Session": ""})
        self.refused(401, "SESSION_REQUIRED", "GET", "/vault/status", headers={"X-NM-Host-Session": "x" * 43})
        self.refused(401, "SESSION_REQUIRED", "GET", "/vault/status", headers={"Origin": "http://127.0.0.1:19521"})
        self.clock.now += 3601
        self.refused(401, "SESSION_REQUIRED", "GET", "/vault/status")

    def test_cors_names_this_page_only(self) -> None:
        before = self.client.options("/api/host/imports", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
        self.assertEqual(before.status_code, 204)
        for response in (before, self.send("GET", "/vault/status"), self.send("GET", "/nothing"), self.send("GET", "/vault/sets?asset_id=x")):
            self.assertEqual(response.headers["access-control-allow-origin"], ORIGIN)
            self.assertEqual(response.headers["access-control-allow-headers"],
                             "Content-Type, Accept, X-NM-Host-Session, X-File-Name, X-NM-Backup-Password")
            self.assertEqual(response.headers["access-control-allow-methods"], "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.assertIn("Retry-After", response.headers["access-control-expose-headers"])
            self.assertEqual((response.headers["cache-control"], response.headers["vary"]), ("no-store", "Origin"))

    def test_internal_calls_need_the_signature_and_no_browser(self) -> None:
        self.assertEqual(self.internal("status", {}), {"state": "ready"})
        raw = b"{}"
        signed = sign_request(SECRET, "status", raw)
        self.assertEqual(self.client.post(INTERNAL_PREFIX + "status", content=raw, headers={**signed, "Origin": ORIGIN}).status_code, 403)
        self.assertEqual(self.client.post(INTERNAL_PREFIX + "status", content=raw, headers=signed).status_code, 200)
        for path, content, headers in (("status", raw, signed), ("rows", raw, sign_request(SECRET, "status", raw)), ("status", b"{ }", sign_request(SECRET, "status", raw)),
                                       ("status", raw, sign_request("x" * 40, "status", raw)), ("status", raw, {}), ("reveal", raw, sign_request(SECRET, "reveal", raw))):
            answer = self.client.post(INTERNAL_PREFIX + path, content=content, headers=headers)
            self.assertEqual((answer.status_code, answer.json()["code"]), (403, "FORBIDDEN"), path)

    def test_a_wrong_body_is_refused_without_repeating_it(self) -> None:
        self.init()
        for raw in (b"", b"[]", b'{"password": "pw-secret"', b'{"password": ["pw-secret"]}', b'{"password": "pw-secret\\ud800"}', b"\xff"):
            response = self.send("PUT", "/vault/sets/s1/slots/A", content=raw)
            self.assertEqual(response.status_code, 400, raw)
            self.assertNotIn("pw-secret", response.text)
        self.assertEqual(self.send("POST", "/vault/unlock", content=b'{"master_password": "' + b"x" * 70000 + b'"}').status_code, 413)

    def test_a_fault_is_logged_without_what_it_says(self) -> None:
        logger = logging.getLogger("network_monitor.session_host")
        logger.setLevel(logging.ERROR)
        with mock.patch.object(self.host.vault, "status", side_effect=RuntimeError("pw-secret")), self.assertLogs(logger, "ERROR") as logs:
            response = self.send("GET", "/vault/status")
        self.assertEqual((response.status_code, response.json()["code"]), (500, "INTERNAL_ERROR"))
        self.assertNotIn("pw-secret", response.text + "".join(logs.output))


class LockTests(HostCase):
    def test_the_states(self) -> None:
        self.assertEqual(self.ok("GET", "/vault/status"), {"state": "uninitialized", "idle_remaining_seconds": None, "dpapi_enabled": False, "backup_exported": False})
        self.assertFalse((self.data / "vault.db").exists())
        self.refused(409, "VAULT_NOT_INITIALIZED", "POST", "/vault/unlock", {"master_password": MASTER})
        self.refused(400, "PASSWORD_TOO_SHORT", "POST", "/vault/init", {"master_password": "elevenchars"})
        done = self.ok("POST", "/vault/init", {"master_password": MASTER})
        self.assertEqual((done["state"], done["idle_remaining_seconds"]), ("unlocked", 600))
        self.refused(409, "VAULT_EXISTS", "POST", "/vault/init", {"master_password": OTHER})
        self.assertEqual(self.ok("POST", "/vault/lock", {})["state"], "locked")
        for method, path, body in (("GET", f"/vault/sets?asset_id={ASSET}", None), ("GET", "/vault/expiring", None), ("GET", "/vault/sets/s1/history", None),
                                   ("PUT", "/vault/sets/s1/slots/A", {"asset_id": ASSET, "password": "x"}), ("POST", "/vault/sets/s1/slots/A/copy", {}),
                                   ("POST", "/vault/sets/s1/slots/A/reveal", {"master_password": MASTER}), ("POST", "/vault/backup", {"backup_password": "backup-pw"}),
                                   ("DELETE", "/vault/sets/s1", None)):
            self.refused(423, "VAULT_LOCKED", method, path, body)
        self.assertEqual(self.ok("POST", "/vault/unlock", {"master_password": MASTER})["state"], "unlocked")

    def test_the_file(self) -> None:
        self.init()
        self.put(password="pw-secret-one", username="admin")
        self.assertEqual((self.sql("PRAGMA user_version"), self.sql("PRAGMA journal_mode")), ([(1,)], [("wal",)]))
        self.assertNotEqual(self.sql("PRAGMA application_id"), [(0,)])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.data / "vault.db").stat().st_mode), 0o600)
        raw = b"".join(path.read_bytes() for path in self.data.rglob("*") if path.is_file())
        for secret in (b"pw-secret-one", MASTER.encode(), bytes(self.host.vault._key)):
            self.assertNotIn(secret, raw)

    def test_it_survives_a_restart_locked(self) -> None:
        self.init()
        self.put()
        self.host.close()
        self.boot()
        self.assertEqual(self.ok("GET", "/vault/status")["state"], "locked")
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        self.assertEqual(self.reveal(), "pw-one")

    def test_a_file_that_is_not_ours_is_left_alone(self) -> None:
        self.data.mkdir()
        self.sql("CREATE TABLE something (x)")
        before = (self.data / "vault.db").read_bytes()
        self.refused(503, "VAULT_UNAVAILABLE", "GET", "/vault/status")
        self.refused(503, "VAULT_UNAVAILABLE", "POST", "/vault/init", {"master_password": MASTER})
        self.assertEqual((self.data / "vault.db").read_bytes(), before)

    def test_a_newer_file_is_left_alone(self) -> None:
        self.init()
        self.host.close()
        self.sql("PRAGMA user_version = 9")
        self.boot()
        self.refused(503, "VAULT_UNAVAILABLE", "POST", "/vault/unlock", {"master_password": MASTER})

    def test_wrong_passwords_have_to_wait_longer_and_longer(self) -> None:
        self.init()
        self.ok("POST", "/vault/lock", {})
        # Never 401: the page would then get a new session and send the same wrong password once more.
        for _ in range(5):
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/unlock", {"master_password": "wrong password"})
        waits = []
        for _ in range(3):
            response = self.send("POST", "/vault/unlock", {"master_password": MASTER})  # not even the right one
            self.assertEqual(response.status_code, 429)
            body = response.json()
            self.assertEqual((body["code"], body["detail"]["code"]), ("RETRY_LATER", "RETRY_LATER"))
            wait = body["detail"]["retry_after_seconds"]
            self.assertEqual(response.headers["retry-after"], str(wait))
            waits.append(wait)
            self.clock.now += wait
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/unlock", {"master_password": "wrong password"})
        self.assertEqual(waits, sorted(set(waits)))
        self.clock.now += 900
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        self.ok("POST", "/vault/lock", {})
        self.refused(403, "WRONG_PASSWORD", "POST", "/vault/unlock", {"master_password": "wrong password"})  # counted from the start again

    def test_it_locks_itself_when_nobody_uses_it(self) -> None:
        self.init()
        self.put()
        key = self.host.vault._key
        self.clock.now += 400
        self.assertEqual(self.ok("GET", "/vault/status")["idle_remaining_seconds"], 200)  # asking for the state is no use
        self.ok("GET", "/vault/expiring")
        self.assertEqual(self.ok("GET", "/vault/status")["idle_remaining_seconds"], 200)
        self.sets()
        self.assertEqual(self.ok("GET", "/vault/status")["idle_remaining_seconds"], 600)
        self.clock.now += 600
        self.host.tick()
        self.assertEqual((bytes(key), self.host.vault._key), (bytes(32), None))
        self.assertEqual(self.ok("GET", "/vault/status")["state"], "locked")

    def test_locking_clears_all_that_was_in_memory(self) -> None:
        self.init()
        self.put()
        for lock in (lambda: self.ok("POST", "/vault/lock", {}), self.host.system_locked):
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            self.ok("POST", "/vault/sets/s1/slots/A/copy", {})
            uploaded = self.ok("POST", "/imports", content="名称,密码\nx,pw-file\n".encode(), headers={"X-File-Name": "a.csv"})
            self.assertEqual(self.board.text, "pw-one")
            lock()
            self.assertEqual((self.board.text, self.ok("GET", "/vault/status")["state"]), ("", "locked"))
            self.assertEqual(self.internal("rows", {"import_id": uploaded["import_id"], "offset": 0, "limit": 10}, 404), {"code": "IMPORT_NOT_FOUND"})

    def test_waking_up_from_sleep_locks(self) -> None:
        self.init()
        self.host.tick(wall=5000.0)
        self.host.tick(wall=5001.0)
        self.assertEqual(self.host.vault.status()["state"], "unlocked")
        self.host.tick(wall=5100.0)
        self.assertEqual(self.host.vault.status()["state"], "locked")

    def test_a_new_master_password_wraps_the_same_key(self) -> None:
        self.init()
        self.put()
        before = self.sql("SELECT ciphertext FROM credential_slot")
        self.refused(403, "WRONG_PASSWORD", "POST", "/vault/master-password", {"current_password": "wrong password", "new_password": OTHER})
        self.refused(400, "PASSWORD_TOO_SHORT", "POST", "/vault/master-password", {"current_password": MASTER, "new_password": "short"})
        self.assertEqual(self.ok("POST", "/vault/master-password", {"current_password": MASTER, "new_password": OTHER}), {"ok": True})
        self.assertEqual(self.sql("SELECT ciphertext FROM credential_slot"), before)
        self.ok("POST", "/vault/lock", {})
        self.refused(403, "WRONG_PASSWORD", "POST", "/vault/unlock", {"master_password": MASTER})
        self.ok("POST", "/vault/unlock", {"master_password": OTHER})
        self.assertEqual(self.ok("POST", "/vault/sets/s1/slots/A/reveal", {"master_password": OTHER})["password"], "pw-one")

    def test_windows_quick_unlock_is_off_and_only_for_windows(self) -> None:
        self.init()
        with mock.patch("app.session_host.dpapi.available", return_value=False):
            self.refused(400, "DPAPI_NOT_SUPPORTED", "PATCH", "/vault/settings", {"dpapi_enabled": True})
            self.assertFalse(self.ok("PATCH", "/vault/settings", {"dpapi_enabled": False})["dpapi_enabled"])
            self.ok("POST", "/vault/lock", {})
            self.refused(400, "INVALID_INPUT", "POST", "/vault/unlock", {})
        with mock.patch("app.session_host.dpapi.available", return_value=True), \
                mock.patch("app.session_host.dpapi.protect", side_effect=lambda data, entropy: b"dp" + data[::-1]), \
                mock.patch("app.session_host.dpapi.unprotect", side_effect=lambda blob, entropy: blob[2:][::-1]):
            self.refused(423, "VAULT_LOCKED", "PATCH", "/vault/settings", {"dpapi_enabled": True})
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            self.assertTrue(self.ok("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})["dpapi_enabled"])
            self.put()
            self.ok("POST", "/vault/lock", {})
            self.assertEqual(self.ok("POST", "/vault/unlock", {})["state"], "unlocked")
            self.assertEqual(self.reveal(), "pw-one")
            self.ok("PATCH", "/vault/settings", {"dpapi_enabled": False})
        self.assertEqual(self.sql("SELECT dpapi_blob FROM vault"), [(None,)])

    def test_quick_unlock_is_switched_on_only_with_the_master_password(self) -> None:
        self.init()
        with mock.patch("app.session_host.dpapi.available", return_value=True), mock.patch("app.session_host.dpapi.protect", return_value=b"blob") as protect:
            for missing in ({}, {"master_password": None}, {"master_password": ""}, {"master_password": 1}):
                self.refused(403, "MASTER_PASSWORD_REQUIRED", "PATCH", "/vault/settings", {"dpapi_enabled": True, **missing})
            for _ in range(5):
                self.refused(403, "WRONG_PASSWORD", "PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": "wrong password"})
            response = self.send("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})
            self.assertEqual((response.status_code, response.json()["code"], response.headers["retry-after"]), (429, "RETRY_LATER", "30"))
            protect.assert_not_called()
            self.assertEqual(self.sql("SELECT dpapi_enabled, dpapi_blob FROM vault"), [(0, None)])
            self.assertFalse(self.ok("PATCH", "/vault/settings", {"dpapi_enabled": False})["dpapi_enabled"])  # needs none, not even now
            self.clock.now += 30
            self.assertTrue(self.ok("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})["dpapi_enabled"])
            self.assertFalse(self.ok("PATCH", "/vault/settings", {"dpapi_enabled": False})["dpapi_enabled"])


class CryptoTests(HostCase):
    def test_the_usual_cost_is_kept_with_the_vault(self) -> None:
        host = SessionHost(self.data.with_name("usual"), clipboard=self.board)
        self.addCleanup(host.close)
        host.vault.init(MASTER)
        connection = sqlite3.connect(self.data.with_name("usual") / "vault.db")
        self.addCleanup(connection.close)
        self.assertEqual(json.loads(connection.execute("SELECT kdf_json FROM vault").fetchone()[0]),
                         {"name": "argon2id", "memory_kib": 65536, "iterations": 3, "lanes": 1})
        self.init()  # another cost, later: what is in the file counts, not the default
        self.ok("POST", "/vault/lock", {})
        self.host.vault._kdf = crypto.KdfParams(memory_kib=128, iterations=2, lanes=1)
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})

    def test_absurd_costs_are_refused_before_they_are_paid(self) -> None:
        for wrong in ({"memory_kib": 2 ** 31}, {"iterations": 10 ** 6}, {"lanes": 1000}, {"memory_kib": 1}, {"iterations": 0}, {"memory_kib": "64"}, {"name": "scrypt"},
                      {"memory_kib": True}):
            with self.assertRaises(ValueError):
                crypto.KdfParams.from_dict({**FAST.to_dict(), **wrong})

    def test_each_writing_has_its_own_nonce(self) -> None:
        self.init()
        self.put("A", "same-password")
        self.put("B", "same-password")
        self.put("A", "other-password")
        self.put("A", "same-password")
        rows = self.sql("SELECT nonce, ciphertext FROM credential_slot")
        self.assertEqual([len(nonce) for nonce, _ in rows], [12, 12])
        self.assertEqual(len({nonce for nonce, _ in rows}), 2)
        self.assertEqual(len({text for _, text in rows}), 2)

    def test_a_ciphertext_is_good_only_where_it_belongs(self) -> None:
        self.init()
        self.put("A", "pw-one")
        self.put("B", "pw-two")
        self.put("A", "pw-three", set_id="s2", asset_id=ASSET_2)
        saved = (self.data / "vault.db", self.sql("SELECT * FROM credential_slot ORDER BY set_id, slot"))
        self.assertEqual(self.reveal(), "pw-one")
        for damage in ("UPDATE credential_slot SET (nonce, ciphertext) = (SELECT nonce, ciphertext FROM credential_slot WHERE set_id = 's1' AND slot = 'B') WHERE set_id = 's1' AND slot = 'A'",
                       "UPDATE credential_slot SET (nonce, ciphertext) = (SELECT nonce, ciphertext FROM credential_slot WHERE set_id = 's2') WHERE set_id = 's1' AND slot = 'A'",
                       "UPDATE credential_slot SET version = version + 1 WHERE set_id = 's1' AND slot = 'A'",
                       f"UPDATE credential_set SET asset_id = '{ASSET_2}' WHERE set_id = 's1'",
                       "UPDATE vault SET vault_id = 'other'",
                       "UPDATE credential_slot SET ciphertext = zeroblob(length(ciphertext)) WHERE set_id = 's1' AND slot = 'A'"):
            with self.subTest(damage=damage):
                before = self.sql("SELECT nonce, ciphertext, version FROM credential_slot WHERE set_id = 's1' AND slot = 'A'")[0]
                vault_id = self.sql("SELECT vault_id FROM vault")[0][0]
                self.sql(damage)
                self.refused(500, "CREDENTIAL_DAMAGED", "POST", "/vault/sets/s1/slots/A/copy", {})
                self.assertEqual(self.board.text, "")
                self.sql("UPDATE credential_slot SET nonce = ?, ciphertext = ?, version = ? WHERE set_id = 's1' AND slot = 'A'", *before)
                self.sql("UPDATE credential_set SET asset_id = ? WHERE set_id = 's1'", ASSET)
                self.sql("UPDATE vault SET vault_id = ?", vault_id)
        self.assertEqual(self.sql("SELECT * FROM credential_slot ORDER BY set_id, slot"), saved[1])

    def test_seal_and_open(self) -> None:
        key = bytearray(os.urandom(32))
        nonce, text = crypto.seal(key, b"x", crypto.bound("a", "bc"))
        self.assertEqual(crypto.unseal(key, nonce, text, crypto.bound("a", "bc")), b"x")
        with self.assertRaises(InvalidTag):
            crypto.unseal(key, nonce, text, crypto.bound("ab", "c"))


class CredentialTests(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.init()

    def test_two_slots_and_only_what_is_known_about_them(self) -> None:
        made = self.put("A", "pw-one", label="Web")
        self.assertEqual(set(made), {"set_id", "asset_id", "endpoint_id", "label", "username", "active_slot", "slot_a", "slot_b", "updated_at"})
        self.assertEqual((made["set_id"], made["asset_id"], made["username"], made["active_slot"], made["label"]), ("s1", ASSET, "admin", "unknown", "Web"))
        self.assertEqual(set(made["slot_a"]), {"slot", "has_value", "changed_at", "expires_at", "expiry_policy", "last_success_at"})
        self.assertEqual((made["slot_a"]["has_value"], made["slot_b"]["has_value"], made["slot_b"]["changed_at"]), (True, False, None))
        self.put("B", "pw-two-longer")
        listed = self.sets()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("pw-", json.dumps(listed))
        self.assertEqual((self.reveal("A"), self.reveal("B")), ("pw-one", "pw-two-longer"))
        self.assertEqual(self.sets(ASSET_2), [])

    def test_new_and_wrong_ids(self) -> None:
        first = self.put(set_id="new")
        second = self.put(set_id="new")
        self.assertNotEqual(first["set_id"], second["set_id"])
        self.assertNotIn("new", (first["set_id"], second["set_id"]))
        self.refused(400, "INVALID_INPUT", "PUT", "/vault/sets/new/slots/A", {"password": "x"})
        self.refused(400, "INVALID_INPUT", "PUT", "/vault/sets/s1/slots/A", {"asset_id": ASSET, "password": ""})
        self.refused(404, "NOT_FOUND", "PUT", "/vault/sets/s1/slots/C", {"asset_id": ASSET, "password": "x"})
        self.refused(409, "ASSET_MISMATCH", "PUT", f"/vault/sets/{first['set_id']}/slots/A", {"asset_id": ASSET_2, "password": "x"})
        self.refused(404, "SET_NOT_FOUND", "POST", "/vault/sets/none/slots/A/copy", {})
        self.refused(409, "SLOT_EMPTY", "POST", f"/vault/sets/{first['set_id']}/slots/B/copy", {})

    def test_the_time_of_a_change_is_that_of_the_password(self) -> None:
        self.put()
        self.sql("UPDATE credential_slot SET changed_at = '2020-01-01T00:00:00', last_success_at = '2020-02-02T00:00:00'")
        same = self.put(username="root", expires_at="2031-01-01", expiry_policy="每年")
        self.assertEqual((same["username"], same["slot_a"]["changed_at"], same["slot_a"]["expires_at"], same["slot_a"]["last_success_at"]),
                         ("root", "2020-01-01T00:00:00", "2031-01-01", "2020-02-02T00:00:00"))
        self.assertEqual(self.put()["slot_a"]["expires_at"], "2031-01-01")  # not mentioned: as it was
        other = self.put(password="pw-new")
        self.assertGreater(other["slot_a"]["changed_at"], "2026")
        # What was known about the old password is not true of the new one.
        self.assertEqual((other["slot_a"]["expires_at"], other["slot_a"]["last_success_at"]), (None, None))
        self.refused(400, "INVALID_INPUT", "PUT", "/vault/sets/s1/slots/A", {"password": "x", "expires_at": "bald"})

    def test_a_login_that_worked(self) -> None:
        self.put("A")
        self.put("B", "pw-two")
        self.sql("UPDATE credential_slot SET changed_at = '2020-01-01T00:00:00'")
        done = self.ok("POST", "/vault/sets/s1/login-result", {"slot": "B", "success": True})
        self.assertEqual((done["active_slot"], done["slot_b"]["changed_at"], done["slot_a"]["last_success_at"]), ("B", "2020-01-01T00:00:00", None))
        self.assertTrue(done["slot_b"]["last_success_at"])
        failed = self.ok("POST", "/vault/sets/s1/login-result", {"slot": "A", "success": False})
        self.assertEqual((failed["active_slot"], failed["slot_a"]["last_success_at"]), ("B", None))
        self.refused(400, "INVALID_INPUT", "POST", "/vault/sets/s1/login-result", {"slot": "C", "success": True})

    def test_rotation_writes_the_other_slot_and_then_switches(self) -> None:
        self.put("A", "pw-old")
        self.ok("POST", "/vault/sets/s1/login-result", {"slot": "A", "success": True})
        self.refused(409, "SLOT_IN_USE", "POST", "/vault/sets/s1/rotation", {"target_slot": "A", "new_password": "pw-new"})
        self.refused(409, "SLOT_EMPTY", "POST", "/vault/sets/s1/rotation", {"target_slot": "B", "confirm_switch": True})
        self.refused(400, "INVALID_INPUT", "POST", "/vault/sets/s1/rotation", {"target_slot": "B"})
        written = self.ok("POST", "/vault/sets/s1/rotation", {"target_slot": "B", "new_password": "pw-new", "confirm_switch": False, "expires_at": "2031-05-01", "note": "季度更换"})
        self.assertEqual((written["active_slot"], written["slot_b"]["expires_at"]), ("A", "2031-05-01"))
        self.assertEqual((self.reveal("A"), self.reveal("B")), ("pw-old", "pw-new"))
        switched = self.ok("POST", "/vault/sets/s1/rotation", {"target_slot": "B", "confirm_switch": True, "note": "已验证"})
        self.assertEqual((switched["active_slot"], switched["slot_b"]["changed_at"], switched["slot_b"]["expires_at"]),
                         ("B", written["slot_b"]["changed_at"], "2031-05-01"))
        history = self.ok("GET", "/vault/sets/s1/history")
        self.assertEqual(set(map(frozenset, history)), {frozenset({"id", "action", "slot", "at", "detail", "note"})})
        self.assertEqual([entry["action"] for entry in history], ["轮换确认切换", "查看密码", "查看密码", "轮换写入备用槽", "登录成功", "保存密码"])
        self.assertEqual([(entry["slot"], entry["note"]) for entry in history if entry["note"]], [("B", "已验证"), ("B", "季度更换")])  # the last one first
        self.assertNotIn("pw-", json.dumps(history))

    def test_expiring_names_only_dates_that_somebody_set(self) -> None:
        self.assertEqual(self.ok("GET", "/vault/expiring"), [])
        soon, gone, late = ((date.today() + timedelta(days=days)).isoformat() for days in (5, -2, 300))
        self.put("A", expiry_policy="90 天")  # a rule, but nobody said since when
        self.put("B", expires_at=soon, expiry_policy="90 天")
        self.put("A", set_id="s2", expires_at=gone, username="root")
        self.put("B", set_id="s2", expires_at=late)
        self.make_ledger()
        rows = self.ok("GET", "/vault/expiring")
        self.assertEqual([(row["set_id"], row["slot"], row["expires_at"], row["days_left"], row["status"], row["asset_name"]) for row in rows],
                         [("s2", "A", gone, -2, "expired", "核心"), ("s1", "B", soon, 5, "expiring", "核心")])
        self.assertEqual(set(rows[0]), {"set_id", "asset_id", "asset_name", "username", "slot", "expires_at", "days_left", "status", "expiry_policy"})

    def make_ledger(self) -> None:
        connection = sqlite3.connect(self.data / "ledger.db")
        connection.execute("CREATE TABLE asset (asset_id TEXT, name TEXT)")
        connection.execute("INSERT INTO asset VALUES (?, '核心')", (ASSET,))
        connection.commit()
        connection.close()

    def test_a_set_can_be_deleted(self) -> None:
        self.put()
        self.assertEqual(self.ok("DELETE", "/vault/sets/s1"), {"deleted": True})
        self.assertEqual((self.sets(), self.sql("SELECT COUNT(*) FROM credential_slot"), self.sql("SELECT COUNT(*) FROM credential_history")), ([], [(0,)], [(0,)]))
        self.refused(404, "SET_NOT_FOUND", "DELETE", "/vault/sets/s1")

    def test_a_password_is_shown_only_for_the_master_password(self) -> None:
        self.put()
        response = self.send("POST", "/vault/sets/s1/slots/A/reveal", {"master_password": MASTER})
        self.assertEqual((response.json(), response.headers["cache-control"]), ({"password": "pw-one", "ttl_seconds": 15}, "no-store"))
        self.refused(400, "INVALID_INPUT", "POST", "/vault/sets/s1/slots/A/reveal", {})
        for _ in range(5):
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/sets/s1/slots/A/reveal", {"master_password": "wrong password"})
        self.refused(429, "RETRY_LATER", "POST", "/vault/sets/s1/slots/A/reveal", {"master_password": MASTER})
        self.ok("POST", "/vault/lock", {})
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})  # counted apart


class ClipboardTests(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.init()
        self.put()

    def copy(self) -> dict:
        return self.ok("POST", "/vault/sets/s1/slots/A/copy", {})

    def test_the_answer_does_not_hold_the_password(self) -> None:
        with mock.patch.object(clipboard.threading, "Timer") as timer:
            self.assertEqual(self.copy(), {"copied": True, "clear_after_seconds": 30, "warning": None})
        self.assertEqual(self.board.text, "pw-one")
        seconds, clear = timer.call_args.args[:2]
        self.assertEqual(seconds, 30)
        clear(*timer.call_args.kwargs.get("args", ()))
        self.assertEqual(self.board.text, "")

    def test_what_somebody_else_copied_stays(self) -> None:
        with mock.patch.object(clipboard.threading, "Timer") as timer:
            self.copy()
            self.board.text = "meins"
            timer.call_args.args[1](*timer.call_args.kwargs.get("args", ()))
        self.assertEqual(self.board.text, "meins")

    def test_an_old_timer_does_not_shorten_a_new_copy(self) -> None:
        with mock.patch.object(clipboard.threading, "Timer") as timer:
            self.copy()
            old = timer.call_args
            self.copy()
            old.args[1](*old.kwargs.get("args", ()))
        self.assertEqual(self.board.text, "pw-one")

    def test_after_a_failed_copy_the_password_before_it_is_still_cleared(self) -> None:
        """The programs of the desktop can fail before or after they have changed anything."""
        for left in ("pw-one", "pw-two"):
            with self.subTest(left=left), mock.patch.object(clipboard.threading, "Timer") as timer:
                guard = clipboard.ClipboardGuard(self.board)
                guard.copy("pw-one")

                def fails(_text: str, left: str = left) -> None:
                    self.board.text = left
                    raise clipboard.ClipboardError("busy")

                with mock.patch.object(self.board, "write", fails), self.assertRaises(clipboard.ClipboardError):
                    guard.copy("pw-two")
                self.assertEqual(timer.call_count, 2)
                timer.call_args.args[1](*timer.call_args.kwargs["args"])
                self.assertEqual(self.board.text, "")

    def test_clear_now(self) -> None:
        self.copy()
        self.assertEqual(self.ok("POST", "/vault/clipboard/clear", {}), {"cleared": True})
        self.assertEqual(self.board.text, "")

    def test_without_a_clipboard_it_says_so(self) -> None:
        with mock.patch.object(self.board, "write", side_effect=clipboard.ClipboardError("没有剪贴板工具")):
            self.refused(501, "CLIPBOARD_NOT_AVAILABLE", "POST", "/vault/sets/s1/slots/A/copy", {})

    @unittest.skipUnless(os.name == "posix", "Linux xclip/xsel/wl-copy only")
    def test_linux_programs_get_the_text_by_pipe_only(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("xclip",):
            program = folder / name
            program.write_text(f'#!/bin/sh\necho "$@" >> {folder}/calls\ncase "$*" in *-o*) cat {folder}/board ;; *) cat > {folder}/board ;; esac\n')
            program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{folder}:/usr/bin:/bin", "DISPLAY": ":0", "WAYLAND_DISPLAY": ""}):
            board = clipboard.LinuxClipboard()
            board.write("pw-ä")
            self.assertEqual((folder / "board").read_text(encoding="utf-8"), "pw-ä")
            self.assertFalse(board.clear_if(lambda text: text == "other"))
            self.assertTrue(board.clear_if(lambda text: text == "pw-ä"))
        self.assertEqual((folder / "board").read_text(), "")
        self.assertNotIn("pw-", (folder / "calls").read_text())
        self.assertTrue(board.warning)
        with mock.patch.dict(os.environ, {"PATH": str(folder / "none")}), self.assertRaises(clipboard.ClipboardError):
            clipboard.LinuxClipboard().write("x")


class StageTests(HostCase):
    """The three steps by which an import brings its credentials, as the daemon asks for them."""

    CSV = "名称,管理地址,登录账号,密码,备用密码\n甲,192.0.2.1,admin,pw-a1,pw-b1\n乙,192.0.2.2,root,pw-a2,\n丙,192.0.2.3,ops,,\n"
    ITEMS = [{"row_no": 2, "asset_id": ASSET}, {"row_no": 3, "asset_id": ASSET_2}]

    def setUp(self) -> None:
        super().setUp()
        self.init()

    def upload(self, text: str | None = None) -> str:
        return self.ok("POST", "/imports", content=(text or self.CSV).encode(), headers={"X-File-Name": "a.csv"})["import_id"]

    def stage(self, op: str = "op1", items=None, text: str | None = None, status: int = 200) -> dict:
        return self.internal("stage", {"op_id": op, "import_id": self.upload(text), "items": items or self.ITEMS}, status)

    def state(self, op: str = "op1") -> str:
        return self.internal("status", {"op_id": op})["state"]

    def test_staged_then_active(self) -> None:
        self.assertEqual(self.state(), "unknown")
        self.assertEqual(self.stage(), {"state": "staged"})
        self.assertEqual((self.state(), self.sets()), ("staged", []))
        self.assertEqual(self.sql("SELECT DISTINCT state, op_id FROM credential_slot"), [("pending", "op1")])
        self.refused(404, "SET_NOT_FOUND", "DELETE", f"/vault/sets/set-{ASSET}")
        self.ok("POST", "/vault/lock", {})
        for _ in range(2):  # needs no key, and may come again
            self.assertEqual(self.internal("activate", {"op_id": "op1"}), {"state": "active"})
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        found, = self.sets()
        self.assertEqual((found["username"], found["slot_a"]["has_value"], found["slot_b"]["has_value"], found["active_slot"]), ("admin", True, True, "unknown"))
        self.assertEqual((self.reveal("A", found["set_id"]), self.reveal("B", found["set_id"])), ("pw-a1", "pw-b1"))
        self.assertEqual(found["slot_a"]["expires_at"], None)
        self.assertEqual((self.state(), self.internal("discard", {"op_id": "op1"})), ("active", {"state": "active"}))
        self.assertEqual(len(self.sets()), 1)

    def test_discarded(self) -> None:
        self.stage()
        for _ in range(2):
            self.assertEqual(self.internal("discard", {"op_id": "op1"}), {"state": "discarded"})
        self.assertEqual((self.state(), self.sets()), ("discarded", []))
        self.assertEqual((self.sql("SELECT COUNT(*) FROM credential_slot"), self.sql("SELECT COUNT(*) FROM credential_set")), ([(0,)], [(0,)]))
        self.assertEqual(self.internal("discard", {"op_id": "never"}), {"state": "discarded"})
        # The daemon gave up waiting for "stage" and discarded it; the late one must not leave anything.
        self.assertEqual(self.stage("never", status=409)["code"], "OPERATION_FINISHED")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM credential_slot"), [(0,)])
        self.assertEqual(self.internal("activate", {"op_id": "op1"}, 409)["code"], "OPERATION_FINISHED")
        self.assertEqual(self.internal("activate", {"op_id": "nobody"}, 404)["code"], "OPERATION_NOT_FOUND")

    def test_locked_or_unknown(self) -> None:
        import_id = self.upload()
        self.assertEqual(self.internal("stage", {"op_id": "op1", "import_id": "x", "items": self.ITEMS}, 404)["code"], "IMPORT_NOT_FOUND")
        self.assertEqual(self.internal("stage", {"op_id": "op1", "import_id": import_id, "items": [{"row_no": 99, "asset_id": ASSET}]}, 409)["code"], "ROW_NOT_FOUND")
        self.ok("POST", "/vault/lock", {})
        import_id = self.upload()
        self.assertEqual(self.internal("stage", {"op_id": "op1", "import_id": import_id, "items": self.ITEMS}, 423), {"code": "VAULT_LOCKED"})
        self.assertEqual(self.state(), "unknown")

    def test_it_goes_to_the_set_of_the_same_account(self) -> None:
        self.put("A", "pw-a1")
        self.put("A", "pw-r", set_id="s2", username="root")
        self.sql("UPDATE credential_slot SET changed_at = '2020-01-01T00:00:00'")
        self.stage(items=self.ITEMS[:1])
        self.internal("activate", {"op_id": "op1"})
        by_id = {entry["set_id"]: entry for entry in self.sets()}
        self.assertEqual(set(by_id), {"s1", "s2"})
        self.assertEqual(by_id["s1"]["slot_a"]["changed_at"], "2020-01-01T00:00:00")  # the same password as before
        self.assertEqual((self.reveal("A"), self.reveal("B"), self.reveal("A", "s2")), ("pw-a1", "pw-b1", "pw-r"))

    def test_what_the_user_typed_since_is_not_overwritten(self) -> None:
        self.put("A", "pw-before")
        self.stage(items=self.ITEMS[:1])
        self.put("A", "pw-typed-later")
        self.internal("activate", {"op_id": "op1"})
        self.assertEqual((self.reveal("A"), self.reveal("B")), ("pw-typed-later", "pw-b1"))

    def test_the_file_is_forgotten_when_its_passwords_are_kept(self) -> None:
        import_id = self.upload()
        self.internal("stage", {"op_id": "op1", "import_id": import_id, "items": self.ITEMS})
        self.assertEqual(self.internal("rows", {"import_id": import_id, "offset": 0, "limit": 5})["total"], 3)
        self.internal("activate", {"op_id": "op1"})
        self.internal("rows", {"import_id": import_id, "offset": 0, "limit": 5}, 404)

    def test_a_killed_host_has_all_or_nothing(self) -> None:
        self.stage()
        self.host.close()
        self.boot()
        self.assertEqual(self.state(), "staged")
        self.internal("activate", {"op_id": "op1"})
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        self.assertEqual(len(self.sets()), 1)


class BackupTests(HostCase):
    PASSWORD = "backup-password"

    def setUp(self) -> None:
        super().setUp()
        self.init()
        self.put("A", "pw-one", expires_at="2031-01-01")
        self.put("B", "pw-two")

    def export(self) -> bytes:
        response = self.send("POST", "/vault/backup", {"backup_password": self.PASSWORD, "master_password": MASTER})
        self.assertEqual((response.status_code, response.headers["content-type"]), (200, "application/octet-stream"))
        return response.content

    def test_an_open_vault_is_not_enough_to_take_everything_along(self) -> None:
        for missing in ({}, {"master_password": None}, {"master_password": ""}, {"master_password": [MASTER]}):
            self.refused(403, "MASTER_PASSWORD_REQUIRED", "POST", "/vault/backup", {"backup_password": self.PASSWORD, **missing})
        with mock.patch.object(backup_file, "pack") as pack:
            for _ in range(3):
                self.refused(403, "WRONG_PASSWORD", "POST", "/vault/backup", {"backup_password": self.PASSWORD, "master_password": "wrong password"})
            for _ in range(2):  # counted together with "show the password": else each door would give five more tries
                self.refused(403, "WRONG_PASSWORD", "POST", "/vault/sets/s1/slots/A/reveal", {"master_password": "wrong password"})
            answer = self.refused(429, "RETRY_LATER", "POST", "/vault/backup", {"backup_password": self.PASSWORD, "master_password": MASTER})
            pack.assert_not_called()
        self.assertEqual(answer["detail"]["retry_after_seconds"], 30)
        self.refused(429, "RETRY_LATER", "POST", "/vault/backup", {"backup_password": self.PASSWORD})
        self.assertFalse(self.ok("GET", "/vault/status")["backup_exported"])
        self.clock.now += 30
        self.assertTrue(backup_file.is_backup(self.export()))

    def inspect(self, raw: bytes, password: str = PASSWORD):
        return self.send("POST", "/vault/restore/inspect", content=raw, headers={"X-NM-Backup-Password": password, "Content-Type": "application/octet-stream"})

    def dump(self) -> list[tuple]:
        return [self.sql(f"SELECT * FROM {table} ORDER BY 1, 2") for table in ("vault", "credential_set", "credential_slot", "credential_history", "host_op")]

    def test_the_file(self) -> None:
        self.assertFalse(self.ok("GET", "/vault/status")["backup_exported"])
        raw = self.export()
        self.assertTrue(self.ok("GET", "/vault/status")["backup_exported"])
        header, _, text = raw.partition(b"\n")
        self.assertTrue(backup_file.is_backup(raw))
        self.assertLessEqual({"magic", "format", "kdf", "salt", "nonce"}, set(json.loads(header)))
        for secret in (b"pw-one", b"admin", ASSET.encode(), self.PASSWORD.encode()):
            self.assertNotIn(secret, raw)
        self.assertGreater(len(text), 100)

    def test_a_password_that_the_page_cannot_send_back_is_refused_now(self) -> None:
        for password in ("short", "备份口令备份口令", " backup-password", "backup\tpassword"):
            self.refused(400, "INVALID_INPUT", "POST", "/vault/backup", {"backup_password": password})

    def test_nothing_is_written_for_a_wrong_password_or_file(self) -> None:
        raw = self.export()
        before = self.dump()
        self.assertEqual(self.inspect(raw, "wrong password").status_code, 403)
        header, _, text = raw.partition(b"\n")
        changed = {**json.loads(header), "created_at": "1999-01-01T00:00:00"}
        for wrong in (b"", b"x", raw[:-1], raw[:-1] + bytes([raw[-1] ^ 1]), json.dumps(changed).encode() + b"\n" + text, header):
            self.assertIn(self.inspect(wrong).status_code, (403, 422))
        self.assertEqual(self.dump(), before)
        self.assertFalse((self.data / "ledger-backups").exists())

    def test_a_file_cannot_ask_for_all_the_memory(self) -> None:
        header, _, text = self.export().partition(b"\n")
        for wrong in ({"memory_kib": 2 ** 30}, {"iterations": 10 ** 9}, {"lanes": 10 ** 4}):
            fields = json.loads(header)
            fields["kdf"].update(wrong)
            with mock.patch.object(crypto, "Argon2id") as derive:
                response = self.inspect(json.dumps(fields).encode() + b"\n" + text)
            self.assertEqual((response.status_code, response.json()["code"]), (422, "BACKUP_INVALID"))
            derive.assert_not_called()

    def test_into_a_new_vault(self) -> None:
        raw = self.export()
        self.host.close()
        self.data = self.data.with_name("fresh")
        self.boot()
        seen = self.inspect(raw).json()
        self.assertEqual((seen["asset_count"], seen["set_count"]), (1, 1))
        self.assertTrue(seen["restore_token"] and seen["created_at"] and seen["summary"])
        self.assertEqual(self.ok("GET", "/vault/status")["state"], "uninitialized")
        self.refused(423, "VAULT_LOCKED", "POST", "/vault/restore/commit", {"restore_token": seen["restore_token"], "mode": "merge"})
        self.init()
        self.assertEqual(self.ok("POST", "/vault/restore/commit", {"restore_token": seen["restore_token"], "backup_password": self.PASSWORD, "mode": "merge"}),
                         {"ok": True, "restored_sets": 1})
        self.assertEqual((self.reveal("A"), self.reveal("B"), self.sets()[0]["slot_a"]["expires_at"]), ("pw-one", "pw-two", "2031-01-01"))
        self.refused(410, "RESTORE_EXPIRED", "POST", "/vault/restore/commit", {"restore_token": seen["restore_token"], "mode": "merge"})

    def test_merge_keeps_what_is_newer_and_replace_does_not(self) -> None:
        raw = self.export()
        self.sql("UPDATE credential_slot SET changed_at = '2000-01-01T00:00:00' WHERE slot = 'B'")
        old = self.host.vault
        with old._write() as connection:
            old._store(connection, "s1", ASSET, "B", "pw-outdated", "2000-01-01T00:00:00")
        self.put("A", "pw-newer")
        self.sql("UPDATE credential_slot SET changed_at = '2999-01-01T00:00:00' WHERE slot = 'A'")
        self.put("A", "pw-mine", set_id="s9")
        self.ok("POST", "/vault/restore/commit", {"restore_token": self.inspect(raw).json()["restore_token"], "mode": "merge"})
        self.assertEqual((self.reveal("A"), self.reveal("B"), self.reveal("A", "s9")), ("pw-newer", "pw-two", "pw-mine"))
        self.ok("POST", "/vault/restore/commit", {"restore_token": self.inspect(raw).json()["restore_token"], "mode": "replace"})
        self.assertEqual([entry["set_id"] for entry in self.sets()], ["s1"])
        self.assertEqual(self.reveal("A"), "pw-one")

    def test_the_vault_is_saved_first(self) -> None:
        raw = self.export()
        self.put("A", "pw-newer")
        before = self.dump()
        token = self.inspect(raw).json()["restore_token"]
        with mock.patch("app.session_host.vault.save_copy", side_effect=OSError(28, "full")):
            self.refused(507, "VAULT_BACKUP_FAILED", "POST", "/vault/restore/commit", {"restore_token": token, "mode": "replace"})
        self.assertEqual(self.dump(), before)
        self.ok("POST", "/vault/restore/commit", {"restore_token": token, "mode": "replace"})
        copy, = (self.data / "ledger-backups").glob("*/vault.db")
        connection = sqlite3.connect(copy)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT * FROM credential_slot ORDER BY 1, 2").fetchall(), before[2])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        # The ledger's own backups are counted and cleaned up by their names: neither side touches the other.
        from app.utils import ledger_backup
        self.assertIsNone(ledger_backup._NAME.fullmatch(copy.parent.name))

    def test_an_import_on_its_way_outlives_a_replace(self) -> None:
        import_id = self.ok("POST", "/imports", content="名称,登录账号,密码\n甲,admin,pw-import\n乙,root,pw-other\n".encode(), headers={"X-File-Name": "a.csv"})["import_id"]
        raw = self.export()
        self.internal("stage", {"op_id": "op1", "import_id": import_id, "items": [{"row_no": 2, "asset_id": ASSET}, {"row_no": 3, "asset_id": ASSET_2}]})
        self.ok("POST", "/vault/restore/commit", {"restore_token": self.inspect(raw).json()["restore_token"], "mode": "replace"})
        self.assertEqual(self.sets(ASSET_2), [])
        self.internal("activate", {"op_id": "op1"})
        self.assertEqual(self.reveal("A", f"set-{ASSET_2}"), "pw-other")
        self.assertEqual(self.reveal("A"), "pw-one")  # restored after the import had begun: the later decision of the user

    def test_the_token_does_not_outlive_a_lock(self) -> None:
        token = self.inspect(self.export()).json()["restore_token"]
        self.ok("POST", "/vault/lock", {})
        self.ok("POST", "/vault/unlock", {"master_password": MASTER})
        self.refused(410, "RESTORE_EXPIRED", "POST", "/vault/restore/commit", {"restore_token": token, "mode": "merge"})


class SystemEventTests(unittest.TestCase):
    def test_what_the_desktop_says_about_locking(self) -> None:
        lines = ["signal time=1 sender=:1.5 -> destination=(null) serial=1 path=/org/x; interface=org.mate.ScreenSaver; member=ActiveChanged", "   boolean false",
                 "signal time=2 sender=:1.5 path=/org/x; interface=org.mate.ScreenSaver; member=ActiveChanged", "   boolean true",
                 "signal time=3 path=/org/freedesktop/login1; interface=org.freedesktop.login1.Manager; member=PrepareForSleep", "   boolean true",
                 "signal time=4 path=/org/freedesktop/login1; interface=org.freedesktop.login1.Manager; member=PrepareForSleep", "   boolean false",
                 "signal time=5 path=/org/freedesktop/login1/session/_1; interface=org.freedesktop.login1.Session; member=Lock",
                 "signal time=6 path=/org/freedesktop/login1/session/_1; interface=org.freedesktop.login1.Session; member=Unlock"]
        calls: list[int] = []
        system_events.follow_dbus(io.StringIO("\n".join(lines) + "\n"), lambda: calls.append(1))
        self.assertEqual(len(calls), 3)


    @unittest.skipUnless(sys.platform.startswith("linux"), "D-Bus")
    def test_nothing_is_left_of_a_killed_host(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        program = folder / "dbus-monitor"
        program.write_text(f"#!/bin/sh\necho $$ >> {folder}/pids\nexec sleep 60\n")
        program.chmod(0o755)
        code = "import time\nfrom app.session_host.system_events import SystemWatch\nSystemWatch(lambda: None).start()\ntime.sleep(60)"
        host = subprocess.Popen([sys.executable, "-B", "-c", code], cwd=REPO, env={**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"})
        self.addCleanup(host.wait)
        self.addCleanup(host.kill)

        def pids() -> list[int]:
            return [int(pid) for pid in (folder / "pids").read_text().split()] if (folder / "pids").exists() else []

        def alive(pid: int) -> bool:
            return Path(f"/proc/{pid}").exists() and "sleep" in Path(f"/proc/{pid}/cmdline").read_text()

        end = time.monotonic() + 10
        while len(pids()) < 2 and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(len(pids()), 2)
        host.kill()
        while any(map(alive, pids())) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(any(map(alive, pids())))


class ProcessTests(unittest.TestCase):
    """The real program, started as the desktop starts it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir, self.data = Path(tmp.name) / "run", Path(tmp.name) / "app" / "data"
        self.run_dir.mkdir()
        self.client = SessionHostClient(lambda: self.run_dir, timeout=5)

    @staticmethod
    def _kill_tree(process: subprocess.Popen) -> None:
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

    def spawn(self, *more: str, **options) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-B", "-m", "app.main", "--session-host", "--runtime-dir", str(self.run_dir), "--data-dir", str(self.data), *more],
                                   cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **options)
        self.addCleanup(process.stderr.close)
        self.addCleanup(self._kill_tree, process)
        return process

    def until(self, done, seconds: float = 20.0) -> None:
        end = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), end, "took too long")
            time.sleep(0.05)

    def ready(self) -> bool:
        try:
            return self.client.call("status", {}) == {"state": "ready"}
        except DaemonHostError:
            return False

    def info(self) -> dict:
        return json.loads((self.run_dir / DISCOVERY_FILE).read_text(encoding="utf-8"))

    def test_it_tells_where_it_is_and_cleans_up(self) -> None:
        (self.run_dir / "runtime.json").write_text('{"wakeup_token": "mine"}')
        if os.name == "nt":
            process = self.spawn("--handshake-stdin", stdin=subprocess.PIPE)
            assert process.stdin is not None
            self.addCleanup(process.stdin.close)
            process.stdin.write(b"h" * 40 + b"\n")
            process.stdin.flush()
        else:
            process = self.spawn()
        self.until(self.ready)
        info = self.info()
        from app.session_host.server import _alive

        self.assertEqual((set(info), info["contract_version"]), ({"contract_version", "port", "secret", "pid"}, 1))
        if os.name == "nt":
            self.assertIsInstance(info["pid"], int)
            self.assertTrue(_alive(info["pid"]))
        else:
            self.assertEqual(info["pid"], process.pid)
        self.assertGreaterEqual(len(info["secret"]), 32)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.run_dir / DISCOVERY_FILE).stat().st_mode), 0o600)
        self.assertEqual((self.run_dir / "runtime.json").read_text(), '{"wakeup_token": "mine"}')
        if os.name == "nt":
            assert process.stdin is not None
            process.stdin.close()
        else:
            process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(15), 0)
        self.assertFalse((self.run_dir / DISCOVERY_FILE).exists())

    def test_it_ends_with_the_program_that_started_it(self) -> None:
        parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(parent.wait)
        self.addCleanup(parent.kill)
        by_pid = self.spawn("--parent-pid", str(parent.pid))
        self.until(self.ready)
        parent.kill()
        parent.wait()
        self.assertEqual(by_pid.wait(15), 0)
        by_pipe = self.spawn("--handshake-stdin", stdin=subprocess.PIPE)
        by_pipe.stdin.write(b"h" * 40 + b"\n")
        by_pipe.stdin.flush()
        self.until(self.ready)
        by_pipe.stdin.close()
        self.assertEqual(by_pipe.wait(15), 0)

    def test_it_never_loads_the_monitoring(self) -> None:
        done = subprocess.run([sys.executable, "-B", "-c", "import sys, app.session_host.server, app.session_host.web\nprint([m for m in sys.modules if m in "
                               "('app.core.monitor', 'app.core.assembly', 'app.core.runtime', 'app.utils.database', 'tkinter', 'webview', 'app.core.ssh_credentials')])"],
                              cwd=REPO, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stdout.strip(), "[]", done.stderr)

    def supervisor(self, **more) -> SessionHostSupervisor:
        made = SessionHostSupervisor(self.run_dir, self.data, logging.getLogger("test-host"), enabled=True, first_delay=0.1, **more)
        self.addCleanup(made.stop)
        return made

    def test_the_supervisor_starts_it_again_at_the_same_port(self) -> None:
        logging.getLogger("test-host").setLevel(logging.CRITICAL)
        supervisor = self.supervisor()
        supervisor.start()
        self.assertTrue(supervisor.wait_ready(20))
        first = self.info()
        os.kill(first["pid"], getattr(signal, "SIGKILL", signal.SIGTERM))
        self.until(lambda: (self.run_dir / DISCOVERY_FILE).exists() and self.info()["pid"] != first["pid"] and self.ready())
        second = self.info()
        self.assertEqual(second["port"], first["port"])  # an open page may reach this port only
        self.assertNotEqual(second["secret"], first["secret"])
        supervisor.stop()
        self.assertFalse((self.run_dir / DISCOVERY_FILE).exists())
        from app.session_host.server import _alive

        self.assertFalse(_alive(second["pid"]))

    def test_a_host_that_cannot_start_harms_nobody(self) -> None:
        logging.getLogger("test-host").setLevel(logging.CRITICAL)
        supervisor = self.supervisor(command=lambda port: [str(self.data / "no such program")])
        supervisor.start()
        self.assertFalse(supervisor.wait_ready(0.3))
        supervisor.stop()
        supervisor = self.supervisor(command=lambda port: [sys.executable, "-c", "import sys; sys.exit(3)"])
        supervisor.start()
        self.assertFalse(supervisor.wait_ready(0.5))
        begun = time.monotonic()
        supervisor.stop()
        self.assertLess(time.monotonic() - begun, 5)

    def test_it_can_be_switched_off(self) -> None:
        with mock.patch.dict(os.environ, {"NM_SESSION_HOST": "off"}):
            self.assertFalse(host_enabled())
            supervisor = SessionHostSupervisor(self.run_dir, self.data, logging.getLogger("test-host"))
            supervisor.start()
            self.assertFalse(supervisor.wait_ready(5))
            supervisor.stop()
        self.assertFalse((self.run_dir / DISCOVERY_FILE).exists())
        with mock.patch.dict(os.environ, {"NM_SESSION_HOST": ""}):
            self.assertTrue(host_enabled())


class DesktopTests(unittest.TestCase):
    def run_desktop(self, supervisor_cls: mock.Mock) -> mock.Mock:
        from app import desktop_app

        core = mock.Mock()
        core.runtime.get_state_snapshot.return_value = {"settings": {}}
        stop_soon = threading.Timer(0.2, lambda: core.runtime.on_exit())
        core.monitor.start.side_effect = stop_soon.start
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(desktop_app, "build_monitor_core", return_value=core), \
                mock.patch.object(desktop_app, "DualWebServerManager") as manager, \
                mock.patch.object(desktop_app, "TrayIcon"), \
                mock.patch.object(desktop_app, "WindowSupervisor"), \
                mock.patch.object(desktop_app, "SessionHostSupervisor", supervisor_cls), \
                mock.patch.object(desktop_app, "write_runtime_discovery"), \
                mock.patch.object(desktop_app, "remove_runtime_discovery"):
            manager.return_value.start_local.return_value = 1
            manager.return_value.apply_lan_settings.return_value = (True, "")
            self.assertEqual(desktop_app.run_web_desktop({}, runtime_dir=Path(tmp)), 0)
        return core

    def test_the_desktop_starts_and_stops_the_host(self) -> None:
        supervisor_cls = mock.Mock()
        self.run_desktop(supervisor_cls)
        supervisor_cls.return_value.start.assert_called_once_with()
        supervisor_cls.return_value.stop.assert_called_once_with()

    def test_monitoring_runs_without_the_host(self) -> None:
        supervisor_cls = mock.Mock()
        supervisor_cls.return_value.start.side_effect = OSError("no")
        core = self.run_desktop(supervisor_cls)
        core.monitor.start.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
