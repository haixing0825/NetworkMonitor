"""SSH config backup verifies switch host keys (trust on first use).

These tests run a real in-process paramiko SSH server so the client's actual
key-exchange path is exercised, not a mock of it.
"""
from __future__ import annotations

import logging
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import paramiko

from app.core.config_backup import (
    _remember_host_key,
    backup_targets_batch,
    summarize_backup_results,
    fetch_switch_config_ssh,
    forget_host_key,
    host_key_entry_name,
    host_key_fingerprint,
    known_hosts_path,
)
from app.core.ssh_credentials import save_ssh_credentials

_CONFIG = "sysname Core-SW\nvlan 10\n"


class _FakeSwitch(paramiko.ServerInterface):
    accept_password = True

    def __init__(self, passwords_seen: list[str]) -> None:
        self.passwords_seen = passwords_seen

    def get_allowed_auths(self, username: str) -> str:
        return "password"

    def check_auth_password(self, username: str, password: str) -> int:
        self.passwords_seen.append(password)
        return paramiko.AUTH_SUCCESSFUL if self.accept_password else paramiko.AUTH_FAILED

    def check_channel_request(self, kind: str, chanid: int) -> int:
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, *args) -> bool:
        return True

    def check_channel_shell_request(self, channel) -> bool:
        return True


class _SwitchServer:
    """Accepts connections in a thread, presenting ``host_key``."""

    def __init__(self, host_key: paramiko.PKey, *, accept_password: bool = True) -> None:
        self.host_key = host_key
        self.accept_password = accept_password
        self.passwords_seen: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        transport = paramiko.Transport(conn)
        transport.add_server_key(self.host_key)
        try:
            iface = _FakeSwitch(self.passwords_seen)
            iface.accept_password = self.accept_password
            transport.start_server(server=iface)
            chan = transport.accept(10)
            if chan is None:
                return
            chan.send(b"<Core-SW>")
            buf = b""
            while True:
                data = chan.recv(1024)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if b"display current-configuration" in line:
                        chan.send(_CONFIG.encode() + b"<Core-SW>")
                    else:
                        chan.send(b"<Core-SW>")
        except Exception:
            return
        finally:
            transport.close()


class _HostKeyFixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_dir = Path(tmp.name) / "config"
        self.known_hosts = known_hosts_path(self.config_dir)
        self.key_a = paramiko.ECDSAKey.generate()
        self.key_b = paramiko.ECDSAKey.generate()
        app_logger = logging.getLogger("network_monitor")
        previous = app_logger.disabled
        app_logger.disabled = True
        self.addCleanup(setattr, app_logger, "disabled", previous)

    def _server(self, key: paramiko.PKey, **kwargs) -> _SwitchServer:
        server = _SwitchServer(key, **kwargs)
        self.addCleanup(server.close)
        return server

    def _fetch(self, port: int) -> dict:
        return fetch_switch_config_ssh(
            "127.0.0.1", "ro", "s3cret-pw", port=port, vendor="huawei", timeout=5.0, known_hosts=self.known_hosts,
        )

    def _trusted_fingerprint(self, port: int) -> str | None:
        keys = paramiko.HostKeys(str(self.known_hosts))
        entry = keys.lookup(host_key_entry_name("127.0.0.1", port))
        if not entry:
            return None
        return host_key_fingerprint(next(iter(entry.values())))


class SshHostKeyVerificationTests(_HostKeyFixture):
    def test_first_connection_records_key_and_later_connections_reuse_it(self) -> None:
        server = self._server(self.key_a)

        first = self._fetch(server.port)
        self.assertTrue(first["ok"], first)
        self.assertIn("vlan 10", first["config_text"])
        self.assertEqual(first["new_host_key"], host_key_fingerprint(self.key_a))
        self.assertEqual(self._trusted_fingerprint(server.port), host_key_fingerprint(self.key_a))

        second = self._fetch(server.port)
        self.assertTrue(second["ok"], second)
        self.assertNotIn("new_host_key", second)

    def test_changed_host_key_is_refused_before_the_password_is_sent(self) -> None:
        # Trust key A, then an impostor presents key B on the same address.
        trusted = self._server(self.key_a)
        self.assertTrue(self._fetch(trusted.port)["ok"])
        port = trusted.port
        trusted.close()
        keys = paramiko.HostKeys(str(self.known_hosts))
        impostor = self._server(self.key_b)
        # Move the trusted entry to the impostor's port to simulate same host.
        entry = keys.lookup(host_key_entry_name("127.0.0.1", port))
        keys.add(host_key_entry_name("127.0.0.1", impostor.port), self.key_a.get_name(), next(iter(entry.values())))
        keys.save(str(self.known_hosts))

        result = self._fetch(impostor.port)

        self.assertFalse(result["ok"])
        self.assertTrue(result["host_key_changed"])
        self.assertIn(host_key_fingerprint(self.key_b), result["error"])
        self.assertEqual(impostor.passwords_seen, [], "password must not reach a host with a changed key")
        self.assertEqual(self._trusted_fingerprint(impostor.port), host_key_fingerprint(self.key_a))

    def test_forgetting_a_host_key_lets_the_next_backup_learn_the_new_one(self) -> None:
        server = self._server(self.key_b)
        keys = paramiko.HostKeys()
        keys.add(host_key_entry_name("127.0.0.1", server.port), self.key_a.get_name(), self.key_a)
        self.known_hosts.parent.mkdir(parents=True, exist_ok=True)
        keys.save(str(self.known_hosts))
        self.assertFalse(self._fetch(server.port)["ok"])

        self.assertTrue(forget_host_key(self.config_dir, "127.0.0.1", server.port))
        self.assertFalse(forget_host_key(self.config_dir, "127.0.0.1", server.port))

        result = self._fetch(server.port)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._trusted_fingerprint(server.port), host_key_fingerprint(self.key_b))

    def test_legacy_algorithm_shim_only_advertises_implemented_algorithms(self) -> None:
        # Regression: SHA1 KEX / ssh-rsa were appended even though this
        # paramiko no longer implements them; negotiating one raised KeyError.
        from app.core.config_backup import _enable_legacy_ssh_algorithms

        _enable_legacy_ssh_algorithms()
        transport = paramiko.Transport
        for preferred, info in (
            ("_preferred_kex", "_kex_info"), ("_preferred_keys", "_key_info"), ("_preferred_ciphers", "_cipher_info"),
        ):
            unknown = [name for name in getattr(transport, preferred) if name not in getattr(transport, info)]
            self.assertEqual(unknown, [], preferred)

    def test_host_key_entry_name_matches_openssh_format(self) -> None:
        self.assertEqual(host_key_entry_name("10.0.0.1", 22), "10.0.0.1")
        self.assertEqual(host_key_entry_name("10.0.0.1", 2222), "[10.0.0.1]:2222")

    def test_batch_uses_the_app_known_hosts_and_reports_key_changes(self) -> None:
        creds = save_ssh_credentials(
            self.config_dir / "ssh_credentials.json",
            [{"id": "c1", "name": "RO", "username": "ro", "password": "pw", "port": 22, "vendor": "huawei"}],
        )
        targets = [{"name": "SW-1", "address": "10.0.0.1", "ssh_credential_id": "c1"}]
        with mock.patch(
            "app.core.config_backup.fetch_switch_config_ssh",
            return_value={"ok": False, "host_key_changed": True, "error": "changed"},
        ) as fetch:
            results = backup_targets_batch(targets, {"c1": creds[0]}, self.config_dir, self.config_dir / "b")
        self.assertEqual(fetch.call_args.kwargs["known_hosts"], self.known_hosts)
        self.assertTrue(results[0]["host_key_changed"])


class HostKeyReviewFollowupTests(_HostKeyFixture):
    """Regressions for the code-review findings on the TOFU implementation."""

    def _write_known_hosts(self, text: str) -> None:
        self.known_hosts.parent.mkdir(parents=True, exist_ok=True)
        self.known_hosts.write_text(text, encoding="utf-8")

    def test_corrupt_trust_file_refuses_instead_of_retrusting(self) -> None:
        # R1: paramiko's loader silently skips these lines, which would drop
        # the device's pin and re-trust an impostor on the next connection.
        server = self._server(self.key_b)
        name = host_key_entry_name("127.0.0.1", server.port)
        good = f"{name} {self.key_a.get_name()} {self.key_a.get_base64()}"
        for corrupt in (
            good[:40],  # truncated base64 -> InvalidHostKey
            f"{name} {self.key_a.get_name()}",  # missing key field
            f"{name} ssh-unknown-type AAAA",  # unknown key type
        ):
            with self.subTest(corrupt=corrupt):
                self._write_known_hosts(corrupt + "\n")
                result = self._fetch(server.port)
                self.assertFalse(result["ok"])
                self.assertIn("已损坏", result["error"])
                self.assertEqual(server.passwords_seen, [])
                self.assertEqual(self.known_hosts.read_text(encoding="utf-8"), corrupt + "\n")

    def test_forget_removes_every_key_type_for_the_host(self) -> None:
        # R3: HostKeys.__delitem__ drops only the first matching entry.
        rsa = paramiko.RSAKey.generate(1024)
        name = host_key_entry_name("10.0.0.1", 22)
        self._write_known_hosts(
            f"{name} {self.key_a.get_name()} {self.key_a.get_base64()}\n"
            f"{name} ssh-rsa {rsa.get_base64()}\n"
            f"10.0.0.2 {self.key_b.get_name()} {self.key_b.get_base64()}\n"
        )
        self.assertTrue(forget_host_key(self.config_dir, "10.0.0.1"))
        remaining = paramiko.HostKeys(str(self.known_hosts))
        self.assertNotIn(name, remaining)
        self.assertIn("10.0.0.2", remaining)

    def test_remember_does_not_overwrite_a_key_pinned_meanwhile(self) -> None:
        # R4: a worker that saw the host as unknown must not replace a key
        # another worker pinned after that snapshot.
        _remember_host_key(self.known_hosts, "10.0.0.1", self.key_a)
        with self.assertRaises(paramiko.BadHostKeyException):
            _remember_host_key(self.known_hosts, "10.0.0.1", self.key_b)
        _remember_host_key(self.known_hosts, "10.0.0.1", self.key_a)  # identical: fine
        self.assertEqual(self._trusted_fingerprint_for("10.0.0.1"), host_key_fingerprint(self.key_a))

    def _trusted_fingerprint_for(self, name: str) -> str:
        entry = paramiko.HostKeys(str(self.known_hosts)).lookup(name)
        return host_key_fingerprint(next(iter(entry.values())))

    def test_key_pinned_before_a_failed_login_is_still_reported(self) -> None:
        # R5: the key is trusted during key exchange even if auth then fails.
        server = self._server(self.key_a, accept_password=False)
        result = self._fetch(server.port)
        self.assertFalse(result["ok"])
        self.assertEqual(result["new_host_key"], host_key_fingerprint(self.key_a))

    def test_scheduled_backup_summary_raises_an_alert_for_key_changes(self) -> None:
        # R2: unattended backups must surface refused key changes.
        summary = summarize_backup_results([
            {"name": "SW-1", "address": "10.0.0.1", "ok": True, "changed": True},
            {"name": "SW-2", "address": "10.0.0.2", "ok": False, "host_key_changed": True, "error": "x"},
            {"name": "SW-3", "address": "10.0.0.3", "ok": True, "changed": False, "new_host_key": "SHA256:abc"},
        ])
        self.assertEqual((summary["total"], summary["ok"], summary["changed"]), (3, 2, 1))
        self.assertIn("SW-2", summary["alert_markdown"])
        self.assertNotIn("SW-1", summary["alert_markdown"])
        self.assertEqual([r["name"] for r in summary["new_host_keys"]], ["SW-3"])
        self.assertEqual(summarize_backup_results([{"ok": True}])["alert_markdown"], "")


if __name__ == "__main__":
    unittest.main()
