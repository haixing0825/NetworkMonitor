"""Unit tests for v4.0 features: LAN read-only Web dashboard, encrypted SSH credentials, switch config backup & Diff."""
from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import requests

from app.core.config_backup import (
    backup_targets_batch,
    diff_config_snapshots,
    infer_backup_vendor,
    list_device_snapshots,
    normalize_running_config,
    save_config_snapshot,
    validate_readonly_command,
)
from app.core.ssh_credentials import (
    decrypt_credential_for_session,
    load_ssh_credentials,
    save_ssh_credentials,
)
from app.core.web_server import ReadOnlyWebDashboardServer, sanitize_target_rows
from app.utils.config import export_config_bundle


class ReadOnlyWebDashboardTests(unittest.TestCase):
    def _sample_state(self) -> dict:
        targets = [
            {
                "name": "Core-SW",
                "address": "10.0.0.1",
                "check_type": "snmp",
                "device_role": "switch",
                "group": "核心",
                "parent": "",
                "enabled": True,
                "snmp_community": "TOP_SECRET_COMM",
                "snmp_v3_auth_key": "V3_SECRET",
                "asset_tag": "SW-001",
                "location": "A01-U2",
            },
            {
                "name": "Access-SW",
                "address": "10.0.0.2",
                "check_type": "ping",
                "device_role": "switch",
                "group": "接入",
                "parent": "Core-SW",
                "enabled": True,
            },
        ]
        snapshot = {
            "generated_at": "2026-11-25T22:00:00",
            "status_counts": {"total": 2, "up": 1, "down": 1, "unknown": 0},
            "targets": [
                {"key": "Core-SW|10.0.0.1|snmp", "name": "Core-SW", "address": "10.0.0.1", "check_type": "snmp", "status": "up", "latency": 2.5},
                {"key": "Access-SW|10.0.0.2|ping", "name": "Access-SW", "address": "10.0.0.2", "check_type": "ping", "status": "down", "error_msg": "timeout"},
            ],
            "today_inspection": {"status": "not_started", "total": 0, "up": 0, "down": 0},
        }
        return {
            "targets": targets,
            "settings": {"warranty_warn_days": 30, "slow_warning_threshold_ms": 200},
            "snapshot": snapshot,
            "database": None,
            "topology_positions": {"Core-SW": {"x": 300.0, "y": 80.0}},
            "monitoring_running": True,
        }

    def test_sanitize_target_rows_strips_all_secrets(self) -> None:
        state = self._sample_state()
        rows = sanitize_target_rows(state["targets"], state["snapshot"])
        serialized = str(rows)
        self.assertNotIn("TOP_SECRET_COMM", serialized)
        self.assertNotIn("V3_SECRET", serialized)
        self.assertEqual(rows[0]["asset_tag"], "SW-001")

    def test_web_dashboard_pin_auth_readonly_apis_and_offline_html(self) -> None:
        logger = logging.getLogger("test-web-dashboard")
        srv = ReadOnlyWebDashboardServer(get_state=self._sample_state, logger=logger)
        ok, _msg = srv.start("127.0.0.1", 0, password="pin-2026")
        self.assertTrue(ok)
        assert srv.bound_address is not None
        base = f"http://{srv.bound_address[0]}:{srv.bound_address[1]}"
        try:
            # Health endpoint works without login; API endpoints require auth
            self.assertEqual(requests.get(f"{base}/api/health", timeout=3).status_code, 200)
            self.assertEqual(requests.get(f"{base}/api/overview", timeout=3).status_code, 401)
            self.assertEqual(requests.get(f"{base}/", allow_redirects=False, timeout=3).status_code, 303)

            session = requests.Session()
            bad_login = session.post(f"{base}/login", data={"password": "wrong"}, allow_redirects=False, timeout=3)
            self.assertEqual(bad_login.status_code, 401)

            good_login = session.post(f"{base}/login", data={"password": "pin-2026"}, allow_redirects=False, timeout=3)
            self.assertEqual(good_login.status_code, 303)

            # Verify 100% offline HTML (zero external http:// or https:// script/link CDN references)
            page = session.get(f"{base}/", timeout=3)
            self.assertEqual(page.status_code, 200)
            self.assertNotIn("cdn.", page.text.lower())
            self.assertNotIn("https://", page.text.lower())

            ov = session.get(f"{base}/api/overview", timeout=3).json()
            self.assertEqual(ov["status_counts"]["total"], 2)
            self.assertEqual(ov["availability"], "50.0%")

            tg = session.get(f"{base}/api/targets", timeout=3)
            self.assertEqual(tg.status_code, 200)
            self.assertNotIn("TOP_SECRET_COMM", tg.text)

            tp = session.get(f"{base}/api/topology", timeout=3).json()
            self.assertEqual(len(tp["nodes"]), 2)
            self.assertEqual(len(tp["edges"]), 1)

            # Strictly read-only: write verbs must return 405
            self.assertEqual(session.put(f"{base}/api/targets", timeout=3).status_code, 405)
            self.assertEqual(session.delete(f"{base}/api/targets", timeout=3).status_code, 405)
            self.assertEqual(session.post(f"{base}/api/targets", timeout=3).status_code, 405)
        finally:
            srv.stop()

    def _start(self, state_fn=None) -> tuple[ReadOnlyWebDashboardServer, str]:
        srv = ReadOnlyWebDashboardServer(
            get_state=state_fn or self._sample_state, logger=logging.getLogger("test-web-hardening"),
        )
        ok, _msg = srv.start("127.0.0.1", 0, password="1234")
        self.assertTrue(ok)
        assert srv.bound_address is not None
        self.addCleanup(srv.stop)
        return srv, f"http://{srv.bound_address[0]}:{srv.bound_address[1]}"

    def test_repeated_wrong_pins_lock_the_client_out(self) -> None:
        _srv, base = self._start()
        for _ in range(5):
            resp = requests.post(f"{base}/login", data={"password": "0000"}, allow_redirects=False, timeout=3)
            self.assertEqual(resp.status_code, 401)

        # Even the correct PIN is refused while locked, so a 4-digit PIN
        # cannot be brute-forced at line speed.
        locked = requests.post(f"{base}/login", data={"password": "1234"}, allow_redirects=False, timeout=3)
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)

    def test_concurrent_wrong_pins_cannot_exceed_the_attempt_cap(self) -> None:
        # Regression: the lockout check and failure accounting were separate
        # critical sections, so parallel requests all passed the check before
        # any failure was recorded and bypassed the 5-attempt cap.
        import time
        from concurrent.futures import ThreadPoolExecutor

        srv, base = self._start()
        real_check = srv._check_password

        def slow_check(candidate: str) -> bool:
            time.sleep(0.3)  # widen the window between check and accounting
            return real_check(candidate)

        srv._check_password = slow_check  # type: ignore[method-assign]

        def attempt(_i: int) -> int:
            return requests.post(
                f"{base}/login", data={"password": "0000"}, allow_redirects=False, timeout=10,
            ).status_code

        with ThreadPoolExecutor(max_workers=10) as pool:
            codes = list(pool.map(attempt, range(10)))
        self.assertEqual(codes.count(401), 5, codes)
        self.assertEqual(codes.count(429), 5, codes)

    def test_dashboard_sets_csp_whose_nonce_matches_every_script(self) -> None:
        import re

        _srv, base = self._start()
        session = requests.Session()
        session.post(f"{base}/login", data={"password": "1234"}, timeout=3)
        nonces = []
        for _ in range(2):
            page = session.get(f"{base}/", timeout=3)
            csp = page.headers["Content-Security-Policy"]
            nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
            scripts = re.findall(r"<script\b[^>]*>", page.text)
            self.assertTrue(scripts)
            self.assertTrue(all(f'nonce="{nonce}"' in tag for tag in scripts), scripts)
            self.assertIn("default-src 'none'", csp)
            nonces.append(nonce)
        self.assertNotEqual(nonces[0], nonces[1], "nonce must be fresh per response")

        for path in ("/api/overview", "/login"):
            resp = session.get(f"{base}{path}", timeout=3, allow_redirects=False)
            self.assertIn("script-src 'none'", resp.headers["Content-Security-Policy"], path)

    def test_successful_login_resets_failure_counter(self) -> None:
        _srv, base = self._start()
        for _ in range(4):
            requests.post(f"{base}/login", data={"password": "0000"}, allow_redirects=False, timeout=3)
        ok = requests.post(f"{base}/login", data={"password": "1234"}, allow_redirects=False, timeout=3)
        self.assertEqual(ok.status_code, 303)
        again = requests.post(f"{base}/login", data={"password": "0000"}, allow_redirects=False, timeout=3)
        self.assertEqual(again.status_code, 401)

    def test_malformed_or_oversized_login_body_is_rejected(self) -> None:
        import socket

        srv, _base = self._start()
        host, port = srv.bound_address  # type: ignore[misc]
        for length in ("abc", "-5", "999999"):
            with socket.create_connection((host, port), timeout=3) as sock:
                sock.sendall(
                    f"POST /login HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n".encode("ascii")
                )
                status_line = sock.recv(64).split(b"\r\n", 1)[0]
            self.assertIn(b" 400 ", status_line, length)

    def test_parallel_api_polls_share_one_state_snapshot(self) -> None:
        calls = {"n": 0}

        def counting_state() -> dict:
            calls["n"] += 1
            return self._sample_state()

        _srv, base = self._start(counting_state)
        session = requests.Session()
        session.post(f"{base}/login", data={"password": "1234"}, allow_redirects=False, timeout=3)
        for path in ("/api/overview", "/api/targets", "/api/topology", "/api/incidents"):
            self.assertEqual(session.get(f"{base}{path}", timeout=3).status_code, 200)
        self.assertEqual(calls["n"], 1)


class EncryptedSshCredentialsTests(unittest.TestCase):
    def test_encrypt_roundtrip_and_no_plaintext_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cred_path = cfg_dir / "ssh_credentials.json"
            saved = save_ssh_credentials(
                cred_path,
                [{"name": "核心只读", "username": "netmon_ro", "password": "MySshPassword!99", "port": 22, "vendor": "huawei"}],
            )
            self.assertEqual(len(saved), 1)
            raw_disk = cred_path.read_text(encoding="utf-8")
            self.assertNotIn("MySshPassword!99", raw_disk)
            self.assertIn("enc:v1:", raw_disk)

            loaded = load_ssh_credentials(cred_path)
            decrypted = decrypt_credential_for_session(loaded[0], cfg_dir)
            self.assertEqual(decrypted["password"], "MySshPassword!99")
            self.assertEqual(decrypted["username"], "netmon_ro")

    def test_redacted_zip_strips_web_dashboard_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "backup.zip"
            export_config_bundle(
                zip_path, [], {"web_dashboard_password": "secret-pin-888"}, redact_secrets=True,
            )
            import zipfile
            with zipfile.ZipFile(zip_path, "r") as zf:
                self.assertNotIn("secret-pin-888", zf.read("settings.json").decode("utf-8"))


class SwitchConfigBackupAndDiffTests(unittest.TestCase):
    def test_readonly_command_guard_blocks_write_commands(self) -> None:
        validate_readonly_command("display current-configuration")
        validate_readonly_command("show running-config")
        for dangerous in ("system-view", "configure terminal", "reboot", "save force", "undo interface GE0/0/1"):
            with self.assertRaises(ValueError):
                validate_readonly_command(dangerous)

    def test_change_only_snapshot_archiving_and_visual_diff(self) -> None:
        self.assertEqual(infer_backup_vendor("auto", "H3C Comware Platform"), "h3c")
        self.assertEqual(infer_backup_vendor("cisco", ""), "cisco")

        with tempfile.TemporaryDirectory() as tmp:
            backup_root = Path(tmp) / "config_backups"
            cfg_v1 = "\x1b[32m# Time: 2026-11-25 01:00\nsysname Core-SW\nvlan 10\n---- More ----\ninterface GE0/0/1\n"
            cfg_v1_same = "# Time: 2026-11-25 02:00\nsysname Core-SW\nvlan 10\ninterface GE0/0/1\n"
            cfg_v2 = "sysname Core-SW\nvlan 10\nvlan 20\ninterface GE0/0/1\n"

            r1 = save_config_snapshot(backup_root, "Core-SW", cfg_v1, now=datetime(2026, 11, 25, 1, 0, 0))
            self.assertTrue(r1["changed"])
            r2 = save_config_snapshot(backup_root, "Core-SW", cfg_v1_same, now=datetime(2026, 11, 25, 2, 0, 0))
            self.assertFalse(r2["changed"])
            self.assertEqual(len(list_device_snapshots(backup_root, "Core-SW")), 1)

            r3 = save_config_snapshot(backup_root, "Core-SW", cfg_v2, now=datetime(2026, 11, 25, 3, 0, 0))
            self.assertTrue(r3["changed"])
            self.assertEqual(r3["changed_lines"], 1)
            snaps = list_device_snapshots(backup_root, "Core-SW")
            self.assertEqual(len(snaps), 2)

            diff_items = diff_config_snapshots(normalize_running_config(cfg_v1), normalize_running_config(cfg_v2))
            self.assertTrue(any(d["tag"] == "add" and "+vlan 20" in d["text"] for d in diff_items))

    def test_backup_targets_batch_with_mocked_ssh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            backup_root = Path(tmp) / "backups"
            creds = save_ssh_credentials(
                cfg_dir / "ssh_credentials.json",
                [{"id": "c1", "name": "SW-RO", "username": "ro", "password": "pw", "port": 22, "vendor": "huawei"}],
            )
            targets = [{"name": "SW-1", "address": "10.0.0.1", "ssh_credential_id": "c1"}]
            with mock.patch(
                "app.core.config_backup.fetch_switch_config_ssh",
                return_value={"ok": True, "config_text": "sysname SW-1\nvlan 100\n", "vendor": "huawei"},
            ):
                results = backup_targets_batch(targets, {"c1": creds[0]}, cfg_dir, backup_root)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["ok"])
            self.assertTrue(results[0]["changed"])

    def test_one_failing_device_does_not_abort_the_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            backup_root = Path(tmp) / "backups"
            creds = save_ssh_credentials(
                cfg_dir / "ssh_credentials.json",
                [{"id": "c1", "name": "SW-RO", "username": "ro", "password": "pw", "port": 22, "vendor": "huawei"}],
            )
            targets = [
                {"name": "SW-1", "address": "10.0.0.1", "ssh_credential_id": "c1"},
                {"name": "SW-2", "address": "10.0.0.2", "ssh_credential_id": "c1"},
            ]

            def fake_fetch(address: str, *_args, **_kwargs) -> dict:
                if address == "10.0.0.1":
                    raise OSError("disk full")
                return {"ok": True, "config_text": "sysname SW-2\n", "vendor": "huawei"}

            with mock.patch("app.core.config_backup.fetch_switch_config_ssh", side_effect=fake_fetch):
                results = backup_targets_batch(targets, {"c1": creds[0]}, cfg_dir, backup_root)

            by_name = {r["name"]: r for r in results}
            self.assertFalse(by_name["SW-1"]["ok"])
            self.assertIn("disk full", by_name["SW-1"]["error"])
            self.assertTrue(by_name["SW-2"]["ok"])

    def test_undecryptable_password_is_reported_and_no_login_attempted(self) -> None:
        # Regression: a password that no longer decrypts (other machine/user,
        # replaced salt) became "" and was sent to the switch, surfacing only
        # as a confusing authentication failure.
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            creds = save_ssh_credentials(
                cfg_dir / "ssh_credentials.json",
                [{"id": "c1", "name": "SW-RO", "username": "ro", "password": "pw", "port": 22, "vendor": "huawei"}],
            )
            (cfg_dir / ".cred_salt").write_bytes(b"\x01" * 32)  # key material changed
            targets = [{"name": "SW-1", "address": "10.0.0.1", "ssh_credential_id": "c1"}]
            with mock.patch("app.core.config_backup.fetch_switch_config_ssh") as fetch:
                results = backup_targets_batch(targets, {"c1": creds[0]}, cfg_dir, Path(tmp) / "b")
            fetch.assert_not_called()
            self.assertFalse(results[0]["ok"])
            self.assertIn("无法解密", results[0]["error"])

    def test_read_snapshot_text_rejects_paths_outside_the_device_folder(self) -> None:
        from app.core.config_backup import read_snapshot_text

        with tempfile.TemporaryDirectory() as tmp:
            backup_root = Path(tmp) / "backups"
            saved = save_config_snapshot(backup_root, "SW-1", "sysname SW-1\n")
            (Path(tmp) / "secret.txt").write_text("TOP SECRET", encoding="utf-8")

            self.assertIn("sysname SW-1", read_snapshot_text(backup_root, "SW-1", saved["filename"]))
            self.assertEqual(read_snapshot_text(backup_root, "SW-1", "../../secret.txt"), "")
            self.assertEqual(read_snapshot_text(backup_root, "SW-1", ""), "")
            self.assertTrue((backup_root / "SW-1" / "index.json").exists())
            self.assertEqual(list((backup_root / "SW-1").glob(".index.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
