import json
import io
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient

from tests._local_session import login


class LocalToolsAndDataApiTests(unittest.TestCase):
    def test_lldp_apply_incident_review_oid_profiles_and_config_bundle_roundtrip(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            targets = [
                {"name": "核心SW", "address": "10.0.0.1", "check_type": "snmp", "enabled": True},
                {"name": "接入SW", "address": "10.0.0.2", "check_type": "snmp", "enabled": True},
            ]
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=targets),
                alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=targets, settings=dict(DEFAULT_SETTINGS), tray=None,
            )
            auth = LocalAuthManager(expected_port=19300)
            app = create_local_app(rt, auth, on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            client = TestClient(app, base_url="http://127.0.0.1:19300", client=("127.0.0.1", 50000))
            login(client, auth)
            hdrs = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19300"}

            # LLDP 建议应用写入上游依赖
            r_lldp = client.post(
                "/api/local/tools/lldp-apply",
                json={"suggestions": [{"child_name": "接入SW", "parent_name": "核心SW", "local_port": "GE1/0/24"}]},
                headers=hdrs,
            )
            self.assertEqual(r_lldp.status_code, 200)
            child = next(t for t in rt.get_state_snapshot()["targets"] if t["name"] == "接入SW")
            self.assertEqual(child["parent"], "核心SW")

            # 故障复盘结论写入与 HTML 运维月报导出
            r_rev = client.put("/api/local/data/incidents/inc-1/review", json={"conclusion": "运营商光缆割接已恢复"}, headers=hdrs)
            self.assertEqual(r_rev.status_code, 200)
            r_html = client.get("/api/local/data/ops-report.html?days=7")
            self.assertEqual(r_html.status_code, 200)
            self.assertIn("text/html", r_html.headers["content-type"])

            # 配置包脱敏 ZIP 下载与上传导入校验
            r_zip = client.get("/api/local/data/config-bundle.zip?redacted=true")
            self.assertEqual(r_zip.status_code, 200)
            r_imp = client.post(
                "/api/local/data/config-bundle/import",
                files={"file": ("backup.zip", io.BytesIO(r_zip.content), "application/zip")},
                headers=hdrs,
            )
            self.assertEqual(r_imp.status_code, 200)


class ToolsDataHarness(unittest.TestCase):
    PORT = 19310

    def setUp(self) -> None:
        import sys as _sys

        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.diag_stream import LiveDiagManager
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg = ConfigManager(self.tmp)
        self.cfg.ensure_files()
        self.db = MonitorDatabase(self.tmp / "data" / "monitor.db")
        targets = [
            {"name": "核心SW", "address": "10.0.0.1", "check_type": "snmp", "snmp_community": "s3cret", "enabled": True},
            {"name": "接入SW", "address": "10.0.0.2", "check_type": "snmp", "enabled": True, "parent": "核心SW"},
        ]
        self.rt = MonitorRuntime(
            config=self.cfg, database=self.db,
            monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, last_inspection_run_id=None),
            alert_engine=mock.Mock(), notifier=mock.Mock(), event_queue=queue.Queue(), logger=mock.Mock(),
            targets=targets, settings=dict(DEFAULT_SETTINGS), tray=None,
        )

        def builder(kind: str, host: str) -> list[str]:
            n = 2 if kind == "traceroute" else 10_000
            return [_sys.executable, "-c", f"import time\nfor i in range({n}): print('line', i, flush=True); time.sleep(0.02)"]

        self.diag = LiveDiagManager(max_concurrent=1, command_builder=builder)
        self.addCleanup(self.diag.shutdown_all)
        auth = LocalAuthManager(expected_port=self.PORT)
        self.app = create_local_app(self.rt, auth, on_show_window=lambda: None, diag=self.diag)
        auth.issue_bootstrap_file(self.tmp)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        login(self.client, auth)
        self.hdrs = {"X-NM-Requested-With": "1", "Origin": f"http://127.0.0.1:{self.PORT}"}

    def post(self, path: str, body=None):
        return self.client.post(path, json=body if body is not None else {}, headers=self.hdrs)

    def target(self, name: str) -> dict:
        return next(t for t in self.rt.get_state_snapshot()["targets"] if t["name"] == name)


class ToolsRouteTests(ToolsDataHarness):
    def test_diag_start_stream_capacity_and_stop(self) -> None:
        r = self.post("/api/local/tools/diag/start", {"kind": "traceroute", "host": "10.0.0.1"})
        self.assertEqual(r.status_code, 200)
        task_id = r.json()["task_id"]
        self.assertEqual(self.post("/api/local/tools/diag/start", {"kind": "ping", "host": "10.0.0.2"}).status_code, 429)
        body = self.client.get(f"/api/local/tools/diag/{task_id}/stream").text
        self.assertIn('"text": "line 1"', body)
        self.assertIn("event: end", body)
        self.assertEqual(self.post("/api/local/tools/diag/start", {"kind": "ping", "host": "-w 1"}).status_code, 400)
        long_id = self.post("/api/local/tools/diag/start", {"kind": "ping", "host": "10.0.0.2"}).json()["task_id"]
        self.assertEqual(self.post(f"/api/local/tools/diag/{long_id}/stop").json(), {"stopped": True})
        self.assertEqual(self.client.get(f"/api/local/tools/diag/{long_id}/stream").status_code, 404)

    def test_lldp_discover_and_apply_accepts_scanner_shape_and_refuses_cycles(self) -> None:
        with mock.patch("app.web.routers.tools_data.snmp_check.discover_lldp_links", return_value=([{"child": "x"}], 2)):
            self.assertEqual(self.post("/api/local/tools/lldp-discover").json(), {"suggestions": [{"child": "x"}], "scanned": 2})
        r = self.post("/api/local/tools/lldp-apply", {"suggestions": [{"child": "核心SW", "suggested_parent": "接入SW"}]})
        self.assertEqual(r.json()["applied"], 0)  # would create a cycle
        self.assertEqual(self.target("核心SW").get("parent", ""), "")

    def test_port_test_checks_a_real_listener_and_rejects_bad_input(self) -> None:
        import socket

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            r = self.post("/api/local/tools/port-test", {"host": "127.0.0.1", "ports": f"{port}", "timeout": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([p["port"] for p in r.json()["results"] if p["status"] == "open"], [port])
        self.assertEqual(self.post("/api/local/tools/port-test", {"host": "-x", "ports": "80"}).status_code, 400)
        self.assertEqual(self.post("/api/local/tools/port-test", {"host": "10.0.0.1", "ports": "99999"}).status_code, 400)

    def test_snmp_discover_caps_addresses_and_imports_devices(self) -> None:
        big = ",".join(f"10.{i}.0.1-254" for i in range(5))
        self.assertEqual(self.post("/api/local/tools/snmp-discover", {"ranges": big}).status_code, 400)
        found = [{"address": "10.9.0.7", "sys_name": "接入SW", "device_role": "switch", "sys_descr": "Huawei"}]
        with mock.patch("app.web.routers.tools_data.snmp_check.discover_snmp_devices", return_value=found) as disc:
            r = self.post("/api/local/tools/snmp-discover", {"ranges": "10.9.0.1-10", "community": "ro"})
        self.assertEqual(r.json()["scanned"], 10)
        self.assertEqual(disc.call_args.kwargs["community"], "ro")
        imp = self.post("/api/local/tools/snmp-discover/import",
                        {"devices": found, "community": "ro", "version": "v2c", "port": 161, "group": "三楼"})
        self.assertEqual(imp.json()["created"], ["接入SW (10.9.0.7)"])
        new = self.target("接入SW (10.9.0.7)")
        self.assertEqual((new["snmp_community"], new["group"], new["check_type"]), ("ro", "三楼", "snmp"))

    def test_locator_validates_the_query(self) -> None:
        self.assertEqual(self.post("/api/local/tools/locator", {"query": "not-an-ip"}).status_code, 400)
        with mock.patch("app.web.routers.tools_data.locate_endpoint", return_value={"ok": True, "matches": []}) as loc:
            r = self.post("/api/local/tools/locator", {"query": "10.0.0.50", "trunk_mac_threshold": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(loc.call_args.kwargs["trunk_mac_threshold"], 2)

    def test_oid_profile_crud_builtin_and_probe_guard(self) -> None:
        self.assertTrue(self.client.get("/api/local/tools/oid-profiles/builtin").json())
        bad = self.post("/api/local/tools/oid-profiles", {"label": "x", "cpu_oids": "not an oid"})
        self.assertEqual(bad.status_code, 400)
        created = self.post("/api/local/tools/oid-profiles", {"label": "国产A", "enterprise_prefixes": "1.3.6.1.4.1.99999",
                                                                "cpu_oids": "1.3.6.1.4.1.99999.1.1"}).json()["profile"]
        pid = created["id"]
        self.assertTrue(pid)
        upd = self.client.put(f"/api/local/tools/oid-profiles/{pid}", json={**created, "label": "国产B"}, headers=self.hdrs)
        self.assertEqual(upd.json()["profile"]["id"], pid)
        self.assertEqual([p["label"] for p in self.client.get("/api/local/tools/oid-profiles").json()], ["国产B"])
        self.assertEqual(self.client.delete(f"/api/local/tools/oid-profiles/{pid}", headers=self.hdrs).status_code, 200)
        self.assertEqual(self.client.get("/api/local/tools/oid-profiles").json(), [])
        probe = self.post("/api/local/tools/oid-profiles/probe", {"address": "-oX", "profile": created})
        self.assertEqual(probe.status_code, 400)

    def test_oid_profiles_with_unknown_fields_or_foreign_oids_are_refused_before_anything_is_sent(self) -> None:
        good = {"label": "国产A", "enterprise_prefixes": "1.3.6.1.4.1.99999", "cpu_oids": "1.3.6.1.4.1.99999.1.1"}
        with mock.patch("app.web.routers.tools_data.snmp_check.probe_oid_profile", return_value={"ok": True}) as probe:
            for change in ({"set_oids": ["1.3.6.1.2.1.1.5.0"]}, {"cpu_oids": "1.3.6.1.4.1.99999"}, {"cpu_oids": "1.3.6.1.6.3.1"}):
                with self.subTest(change=change):
                    bad = {**good, **change}
                    self.assertEqual(self.post("/api/local/tools/oid-profiles", bad).status_code, 400)
                    body = {"address": "192.0.2.1", "profile": bad}
                    self.assertEqual(self.post("/api/local/tools/oid-profiles/probe", body).status_code, 400)
            probe.assert_not_called()
            self.assertEqual(self.post("/api/local/tools/oid-profiles/probe", {"address": "192.0.2.1", "profile": good}).json(), {"ok": True})
        self.assertEqual(self.client.get("/api/local/tools/oid-profiles").json(), [])

    def test_ssh_credentials_never_return_passwords(self) -> None:
        self.assertEqual(self.post("/api/local/tools/ssh-credentials", {"name": "ro", "username": "u"}).status_code, 400)
        cred = self.post("/api/local/tools/ssh-credentials", {"name": "ro", "username": "u", "password": "pw!"}).json()["credential"]
        self.assertTrue(cred["has_password"])
        listing = self.client.get("/api/local/tools/ssh-credentials").json()
        self.assertNotIn("pw!", str(listing))
        self.assertNotIn("password_enc", str(listing))
        stored = json.loads(self.cfg.ssh_credentials_path.read_text(encoding="utf-8"))[0]["password_enc"]
        self.client.put(f"/api/local/tools/ssh-credentials/{cred['id']}", json={"name": "ro2", "username": "u", "password": ""},
                        headers=self.hdrs)
        self.assertEqual(json.loads(self.cfg.ssh_credentials_path.read_text(encoding="utf-8"))[0]["password_enc"], stored)
        self.assertEqual(self.client.delete(f"/api/local/tools/ssh-credentials/{cred['id']}", headers=self.hdrs).status_code, 200)
        self.assertEqual(self.client.get("/api/local/tools/ssh-credentials").json(), [])

    def test_config_backup_bind_run_snapshots_diff_and_forget(self) -> None:
        from app.core.config_backup import save_config_snapshot

        key = "核心SW|10.0.0.1|snmp"
        self.assertEqual(self.post("/api/local/tools/config-backup/bind", {"target_keys": [key], "credential_id": "nope"}).status_code, 400)
        cred = self.post("/api/local/tools/ssh-credentials", {"name": "ro", "username": "u", "password": "pw", "port": 2222}).json()["credential"]
        self.assertEqual(self.post("/api/local/tools/config-backup/bind",
                                   {"target_keys": [key], "credential_id": cred["id"], "vendor": "huawei"}).status_code, 200)
        self.assertEqual((self.target("核心SW")["ssh_credential_id"], self.target("核心SW")["ssh_vendor"]), (cred["id"], "huawei"))
        with mock.patch("app.web.routers.tools_data.backup_targets_batch", return_value=[{"name": "核心SW", "ok": True}]) as run:
            r = self.post("/api/local/tools/config-backup/run", {})
        self.assertEqual([t["name"] for t in run.call_args.args[0]], ["核心SW"])
        self.assertIn("summary", r.json())
        root = self.cfg.config_backups_dir
        save_config_snapshot(root, "核心SW", "sysname A\n", address="10.0.0.1")
        save_config_snapshot(root, "核心SW", "sysname B\n", address="10.0.0.1")
        snaps = self.client.get("/api/local/tools/config-backup/snapshots/核心SW").json()
        self.assertEqual(len(snaps), 2)
        new, old = snaps[0]["filename"], snaps[1]["filename"]
        diff = self.client.get("/api/local/tools/config-backup/diff", params={"device": "核心SW", "old": old, "new": new}).json()
        self.assertTrue(any("sysname B" in line["text"] for line in diff["lines"]))
        self.assertEqual(self.client.get("/api/local/tools/config-backup/diff",
                                         params={"device": "核心SW", "old": "../../config/settings.json", "new": new}).status_code, 404)
        text = self.client.get(f"/api/local/tools/config-backup/snapshots/核心SW/{new}")
        self.assertIn("sysname B", text.text)
        with mock.patch("app.web.routers.tools_data.forget_host_key", return_value=True) as forget:
            self.assertEqual(self.post("/api/local/tools/config-backup/forget-host-key", {"target_keys": [key]}).json()["removed"], 1)
        self.assertEqual(forget.call_args.args[1:], ("10.0.0.1", 2222))

    def test_baseline_compare_needs_a_capture(self) -> None:
        self.assertEqual(self.post("/api/local/tools/baseline/compare").status_code, 409)
        self.assertEqual(self.post("/api/local/tools/baseline/capture", {"label": "割接前"}).json()["count"], 2)
        diff = self.post("/api/local/tools/baseline/compare").json()
        for key in ("new_failures", "recovered", "still_down", "port_regressions"):
            self.assertIn(key, diff)


class DataRouteTests(ToolsDataHarness):
    def test_csv_exports_are_bom_utf8_attachments(self) -> None:
        r = self.client.get("/api/local/data/export-history.csv")
        self.assertTrue(r.content.startswith("﻿名称".encode("utf-8")))
        self.assertIn("attachment", r.headers["content-disposition"])
        self.assertEqual(self.client.get("/api/local/data/export-today-inspection.csv").status_code, 404)
        assets = self.client.get("/api/local/data/export-assets.csv")
        self.assertEqual(assets.status_code, 200)
        self.assertIn("核心SW", assets.content.decode("utf-8-sig"))

    def test_incidents_carry_review_keys_and_reviews_persist(self) -> None:
        body = self.client.get("/api/local/data/incidents?days=30").json()
        self.assertIn("incidents", body)
        self.assertEqual(self.client.get("/api/local/data/incidents?days=3").status_code, 400)
        r = self.client.put("/api/local/data/incidents/核心SW|10.0.0.1|snmp|2026-12-01T10:00:00/review",
                            json={"conclusion": "光缆"}, headers=self.hdrs)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.load_incident_notes()["核心SW|10.0.0.1|snmp|2026-12-01T10:00:00"], "光缆")
        too_long = self.client.put("/api/local/data/incidents/a/review", json={"conclusion": "x" * 5000}, headers=self.hdrs)
        self.assertEqual(too_long.status_code, 400)

    def _zip(self, members: dict) -> bytes:
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        return buf.getvalue()

    def _import(self, data: bytes, query: str = ""):
        return self.client.post(f"/api/local/data/config-bundle/import{query}",
                                files={"file": ("b.zip", io.BytesIO(data), "application/zip")}, headers=self.hdrs)

    def test_bundle_import_dry_run_reports_without_applying(self) -> None:
        bundle = self._zip({"targets.json": json.dumps([{"name": "A", "address": "10.1.1.1", "check_type": "ping"}]),
                            "settings.json": "{}"})
        r = self._import(bundle, "?dry_run=true")
        self.assertEqual(r.json()["targets"], 1)
        self.assertEqual(len(self.rt.get_state_snapshot()["targets"]), 2)

    def test_a_bundle_with_a_forbidden_template_is_not_imported(self) -> None:
        targets = json.dumps([{"name": "A", "address": "10.1.1.1", "check_type": "ping"}])
        bundle = self._zip({"targets.json": targets, "settings.json": "{}", "custom_oid_profiles.json": json.dumps([{"label": "x", "action": "set"}])})
        for query in ("", "?dry_run=true"):
            self.assertEqual(self._import(bundle, query).status_code, 400)
        self.assertEqual(len(self.rt.get_state_snapshot()["targets"]), 2)

    def test_bundle_import_refuses_bombs_garbage_and_oversize(self) -> None:
        bomb = self._zip({"targets.json": "[" + " " * (21 * 1024 * 1024) + "]", "settings.json": "{}"})
        self.assertLess(len(bomb), 1024 * 1024)
        self.assertEqual(self._import(bomb).status_code, 400)
        self.assertEqual(self._import(b"not a zip").status_code, 400)
        self.assertEqual(self._import(self._zip({"x.json": "{}"})).status_code, 400)
        huge = io.BytesIO(b"\0" * (21 * 1024 * 1024))
        r = self.client.post("/api/local/data/config-bundle/import", files={"file": ("b.zip", huge, "application/zip")}, headers=self.hdrs)
        self.assertEqual(r.status_code, 413)

    def test_preview_warns_before_a_redacted_bundle_clears_saved_secrets(self) -> None:
        # Deferred minor #5: restoring a 脱敏导出 bundle silently wiped webhook/SNMP secrets.
        settings = dict(self.rt.get_state_snapshot()["settings"])
        settings["wechat_webhook"] = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=real"
        self.rt.update_settings(settings)

        redacted = self.client.get("/api/local/data/config-bundle.zip?redacted=true").content
        warnings = " ".join(self._import(redacted, "?dry_run=true").json()["warnings"])
        self.assertIn("企业微信", warnings)
        self.assertIn("核心SW", warnings)  # its SNMP community would be cleared
        self.assertNotIn("接入SW", warnings)  # had no secret to lose
        self.assertEqual(self.rt.get_state_snapshot()["settings"]["wechat_webhook"], settings["wechat_webhook"])

        full = self.client.get("/api/local/data/config-bundle.zip?redacted=false").content
        self.assertEqual(self._import(full, "?dry_run=true").json()["warnings"], [])

    def test_imported_exposed_dashboard_without_password_is_switched_off(self) -> None:
        bundle = self._zip({
            "targets.json": "[]",
            "settings.json": json.dumps({"web_dashboard_enabled": True, "web_dashboard_host": "0.0.0.0", "web_dashboard_password": ""}),
        })
        r = self._import(bundle)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["warnings"])
        self.assertFalse(self.rt.get_state_snapshot()["settings"]["web_dashboard_enabled"])
