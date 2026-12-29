"""Task 12 S0 acceptance evidence: the read-only red line, before any packet and on the wire.

The static audit walks the whole ``app/`` package with ``ast`` and allows only the read commands
(``getCmd``/``nextCmd``/``bulkCmd``) and their supporting pysnmp types.  The wire evidence uses real
UDP agents (v1/v2c, and an independent USM authPriv v3 responder) and checks that invalid or write
requests never reach the agent, legal collections record zero SET PDUs and no credential ever appears
in an item, report or status response.
"""
from __future__ import annotations

import ast
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from app.core import snmp_check
from app.core.snmp_inspection import collector
from app.core.snmp_inspection.collector import collect_target_inspection
from app.core.snmp_inspection.readonly_guard import (
    compute_credential_fingerprint,
    snapshot_approved_custom_profiles,
    validate_custom_profile_raw,
)
from app.core.snmp_inspection.report_builder import render_report_segments
from app.core.snmp_inspection.service import SnmpInspectionService
from app.core.snmp_profiles import load_custom_profiles, normalize_oid_profile, save_custom_profiles, set_custom_profiles
from app.utils.config import ConfigManager
from app.utils.database import MonitorDatabase
from app.web.diag_stream import LiveDiagManager
from app.web.routers.tools_data import build_tools_data_router
from tests._snmp_agent import SnmpAgent, integer, oid, text, ticks
from tests._snmp_v3_agent import MockSnmpV3Agent

APP_DIR = Path(__file__).resolve().parents[1] / "app"
HUAWEI = "1.3.6.1.4.1.2011"
CPU_BASE = f"{HUAWEI}.5.25.31.1.1.1.1.5"
MEM_BASE = f"{HUAWEI}.5.25.31.1.1.1.1.7"
SYSTEM = [snmp_check.SYS_DESCR_OID, snmp_check.SYS_OBJECT_ID_OID, snmp_check.SYS_UPTIME_OID, snmp_check.SYS_NAME_OID]
COMMUNITY = "qa-community-secret-73"
AUTH_KEY = "qa-auth-secret-91"
PRIV_KEY = "qa-priv-secret-92"
KEY = b"q" * 32


def system_values(name: str = "SW-CORE", uptime: int = 360_000) -> dict:
    return {
        snmp_check.SYS_DESCR_OID: text(
            "Huawei Versatile Routing Platform Software VRP (R) software, Version 5.170 (S5735 V200R019C10SPC500)"
        ),
        snmp_check.SYS_OBJECT_ID_OID: oid(f"{HUAWEI}.2.23.1"),
        snmp_check.SYS_UPTIME_OID: ticks(uptime),
        snmp_check.SYS_NAME_OID: text(name),
    }


def switch_values(name: str = "SW-CORE", *, cpu: int = 20, mem: int = 40, ports=("GE1/0/1",), down=()) -> dict:
    values = {**system_values(name), f"{CPU_BASE}.1": integer(cpu), f"{MEM_BASE}.1": integer(mem)}
    for index, port in enumerate(ports, 1):
        values[f"{snmp_check.IF_DESCR_BASE}.{index}"] = text(port)
        values[f"{snmp_check.IF_OPER_STATUS_BASE}.{index}"] = integer(2 if port in down else 1)
    return values


def target(port: int, version: str = "v2c", **changes) -> dict:
    base = {
        "name": "核心交换机", "address": "127.0.0.1", "check_type": "snmp", "snmp_port": port,
        "snmp_version": version, "snmp_community": COMMUNITY, "device_role": "switch", "group": "机房",
        "check_id": "chk1", "asset_id": "as1", "enabled": True,
    }
    if version == "v3":
        base.update(
            snmp_community="", snmp_v3_user="reader", snmp_v3_auth_proto="SHA", snmp_v3_auth_key=AUTH_KEY,
            snmp_v3_priv_proto="AES", snmp_v3_priv_key=PRIV_KEY,
        )
    base.update(changes)
    return base


def confirmation(device: dict, profiles=()) -> dict:
    return {
        "credential_fingerprint": compute_credential_fingerprint(device, KEY),
        "device_role": device["device_role"],
        "approved_custom_profiles_json": snapshot_approved_custom_profiles(list(profiles)),
    }


class Lend:
    @contextmanager
    def lease_target(self, _target, **_options):
        yield True


class AstReadonlyEvidenceTests(unittest.TestCase):
    def test_entire_app_ast_whitelists_read_only_pysnmp_symbols_and_has_zero_set(self):
        allowed_modules = {
            "pysnmp.hlapi.asyncio", "pysnmp.proto.rfc1905", "pysnmp.proto.rfc3412",
            "pysnmp.smi.builder", "pysnmp.smi.instrum",
        }
        read_commands = {"getCmd", "nextCmd", "bulkCmd"}
        allowed_symbols = {
            *read_commands,
            "CommunityData", "ContextData", "ObjectIdentity", "ObjectType", "SnmpEngine", "UdpTransportTarget",
            "UsmUserData", "usmAesCfb128Protocol", "usmDESPrivProtocol", "usmHMACMD5AuthProtocol",
            "usmHMACSHAAuthProtocol", "usmNoAuthProtocol", "usmNoPrivProtocol", "usmHMAC192SHA256AuthProtocol",
            "EndOfMibView", "NoSuchInstance", "NoSuchObject", "MsgAndPduDispatcher", "MibBuilder",
            "MibInstrumController",
        }
        forbidden = {"setCmd", "SetRequestPDU", "writeCmd", "SetResponsePDU", "sendNotification"}
        self.assertFalse(forbidden & allowed_symbols)
        files = sorted(APP_DIR.rglob("*.py"))
        self.assertGreater(len(files), 40)
        scanned = {path.relative_to(APP_DIR).as_posix() for path in files}
        for required in ("core/endpoint_locator.py", "core/snmp_check.py", "core/snmp_inspection/collector.py",
                         "core/snmp_inspection/readonly_guard.py"):
            self.assertIn(required, scanned)
        imported_commands: set[str] = set()
        pysnmp_imports: list[tuple[str, str]] = []
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name == "pysnmp" or alias.name.startswith("pysnmp."),
                                         f"{path}: plain import {alias.name}")
                        self.assertNotIn(alias.name, forbidden, str(path))
                        self.assertNotIn(alias.asname, forbidden, str(path))
                elif isinstance(node, ast.ImportFrom) and node.module and (
                        node.module == "pysnmp" or node.module.startswith("pysnmp.")):
                    self.assertIn(node.module, allowed_modules, str(path))
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "*", f"{path}: star import from {node.module}")
                        self.assertIn(alias.name, allowed_symbols, f"{path}: {alias.name} from {node.module}")
                        self.assertNotIn(alias.name, forbidden, str(path))
                        self.assertNotIn(alias.asname, forbidden, str(path))
                        pysnmp_imports.append((node.module, alias.name))
                        if alias.name in read_commands:
                            imported_commands.add(alias.name)
                elif isinstance(node, ast.Name):
                    self.assertNotIn(node.id, forbidden, f"{path}:{getattr(node, 'lineno', '?')} uses {node.id}")
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, forbidden, f"{path}:{getattr(node, 'lineno', '?')} uses .{node.attr}")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        self.assertFalse(node.args[0].value.startswith("pysnmp"), f"{path}: dynamic pysnmp import")
        self.assertEqual(imported_commands, read_commands)
        self.assertIn(("pysnmp.hlapi.asyncio", "getCmd"), pysnmp_imports)
        self.assertIn(("pysnmp.hlapi.asyncio", "nextCmd"), pysnmp_imports)
        self.assertIn(("pysnmp.hlapi.asyncio", "bulkCmd"), pysnmp_imports)


class WireReadOnlyTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 0.4)
        patch.start()
        self.addCleanup(patch.stop)
        self.monitor = Lend()

    def collect(self, port: int, version: str = "v2c", **changes) -> dict:
        device = target(port, version, **changes)
        return collect_target_inspection(
            device,
            plan={"metrics_json": ["identity", "uptime", "resources", "critical_ports"]},
            settings={},
            confirmation=confirmation(device),
            hmac_key=KEY,
            current_custom_profiles=[],
            monitor=self.monitor,
            deadline_mono=time.monotonic() + 30.0,
            gate_ticket=None,
            dual_sample_interval_s=0.05,
        )

    def kinds(self, agent) -> set[str]:
        return {kind for kind, _names in agent.recorded_pdus}

    def assert_read_only(self, agent, *, allowed: set[str]) -> None:
        self.assertEqual(agent.violations, [])
        self.assertEqual([kind for kind, _names in agent.recorded_pdus].count("SET"), 0)
        self.assertLessEqual(self.kinds(agent), allowed)

    def test_v1_v2c_and_v3_authpriv_record_zero_set_and_auth_or_refusal_never_escalates(self):
        values = switch_values("SW-WIRE", cpu=20, mem=30)

        with self.subTest("v1"):
            with SnmpAgent(values) as agent:
                item = self.collect(agent.port, "v1", snmp_critical_ports="GE1/0/1")
            self.assertEqual((item["collection_status"], item["conclusion"]), ("valid", "normal"))
            self.assertEqual(self.kinds(agent), {"GET", "GETNEXT"})
            self.assert_read_only(agent, allowed={"GET", "GETNEXT"})

        with self.subTest("v2c"):
            with SnmpAgent(values) as agent:
                item = self.collect(agent.port, "v2c", snmp_critical_ports="GE1/0/1")
            self.assertEqual((item["collection_status"], item["conclusion"]), ("valid", "normal"))
            self.assertIn("GETBULK", self.kinds(agent))
            self.assert_read_only(agent, allowed={"GET", "GETNEXT", "GETBULK"})

        with self.subTest("v3 authPriv"):
            with MockSnmpV3Agent("reader", AUTH_KEY, PRIV_KEY, values) as agent:
                item = self.collect(agent.port, "v3", snmp_critical_ports="GE1/0/1")
                self.assertEqual(agent.security_levels, {3})
            self.assertEqual((item["collection_status"], item["conclusion"]), ("valid", "normal"))
            self.assertIn("GETBULK", self.kinds(agent))
            self.assert_read_only(agent, allowed={"GET", "GETNEXT", "GETBULK"})

        with self.subTest("v3 wrong key is failed and sends no SET or table read"):
            with MockSnmpV3Agent("reader", AUTH_KEY, PRIV_KEY, values) as agent:
                bad = target(agent.port, "v3", snmp_v3_auth_key="wrong-auth-key-qq", snmp_v3_priv_key="wrong-priv-key-qq")
                item = collect_target_inspection(
                    bad, plan={"metrics_json": ["identity", "resources"]}, settings={},
                    confirmation=confirmation(bad), hmac_key=KEY, current_custom_profiles=[], monitor=self.monitor,
                    deadline_mono=time.monotonic() + 30.0, dual_sample_interval_s=0.05,
                )
                self.assertEqual(agent.recorded_pdus, [])
                self.assertGreater(agent.packets, 0)
            self.assertEqual(item["collection_status"], "failed")
            self.assertEqual(item["error_kind"], "auth_failed")
            self.assertEqual(item["metrics_json"], {})
            self.assertNotIn("wrong-auth-key-qq", json.dumps(item, ensure_ascii=False))
            self.assertNotIn("wrong-priv-key-qq", json.dumps(item, ensure_ascii=False))
            self.assertNotIn(AUTH_KEY, json.dumps(item, ensure_ascii=False))
            self.assertNotIn(PRIV_KEY, json.dumps(item, ensure_ascii=False))
            self.assertEqual(agent.violations, [])

        with self.subTest("denied enterprise subtree is refused without escalation"):
            denied_values = switch_values("SW-DENIED", cpu=20, mem=30)
            with SnmpAgent(denied_values, denied=(CPU_BASE,)) as agent:
                item = self.collect(agent.port, "v2c", snmp_critical_ports="GE1/0/1")
            self.assertEqual(item["collection_status"], "valid")
            self.assertEqual(item["conclusion"], "data_incomplete")
            self.assertEqual(item["metrics_json"]["cpu"]["state"], "missing")
            self.assert_read_only(agent, allowed={"GET", "GETNEXT", "GETBULK"})

    def test_pre_send_rejection_via_route_with_real_agent(self):
        values = {
            **switch_values("SW-PROBE", cpu=15, mem=25),
            "1.3.6.1.4.1.99999.1.1.1": integer(15),
        }
        with SnmpAgent(values) as agent:
            result = self._probe_api(agent, agent.port)
        self.assertEqual(result["bad_statuses"], [400, 400, 400, 400])
        self.assertEqual(result["bad_requests"], [0, 0, 0, 0])
        self.assertEqual(result["profile_list"], [])
        self.assertTrue(result["valid_response"]["ok"], result["valid_response"])
        self.assertGreater(result["valid_requests"], 0)
        self.assertEqual(result["valid_violations"], [])
        self.assertNotIn("SET", result["valid_kinds"])
        self.assertLessEqual(result["valid_kinds"], {"GET", "GETNEXT", "GETBULK"})

    def _probe_api(self, agent, port: int) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = ConfigManager(root)
            cfg.ensure_files()
            db = MonitorDatabase(root / "data" / "monitor.db")
            runtime = mock.Mock(config=cfg, database=db)
            router = build_tools_data_router(runtime, LiveDiagManager(), threading.Lock())
            endpoints = {(route.path, method): route.endpoint
                         for route in router.routes for method in getattr(route, "methods", ())}
            probe = endpoints[("/tools/oid-profiles/probe", "POST")]
            create = endpoints[("/tools/oid-profiles", "POST")]
            profile_list = endpoints[("/tools/oid-profiles", "GET")]

            bad_profiles = [
                {"label": "x", "enterprise_prefixes": "1.3.6.1.4.1.99999",
                 "cpu_oids": "1.3.6.1.4.1.99999.1.1", "set_oids": ["1.3.6.1.2.1.1.5.0"]},
                {"label": "x", "enterprise_prefixes": "1.3.6.1.4.1.99999", "cpu_oids": "1.3.6.1.6.3.1"},
                {"label": "x", "enterprise_prefixes": "1.3.6.1.4.1.99999", "cpu_oids": "1.3.6.1.4.1.99999"},
                {"label": "x", "enterprise_prefixes": "1.3.6.1.4.1.99999",
                 "cpu_oids": "1.3.6.1.4.1.99999.1.1", "action": "set"},
            ]
            bad_statuses, bad_requests = [], []
            for bad in bad_profiles:
                try:
                    probe({"address": "127.0.0.1", "port": port, "community": COMMUNITY, "profile": bad})
                    status = 200
                except HTTPException as error:
                    status = error.status_code
                    self.assertNotIn(COMMUNITY, str(error.detail))
                bad_statuses.append(status)
                try:
                    create(bad)
                    create_status = 200
                except HTTPException as error:
                    create_status = error.status_code
                self.assertEqual(create_status, 400)
                bad_requests.append(agent.requests)
            good = {"label": "valid", "enterprise_prefixes": "1.3.6.1.4.1.99999",
                    "cpu_oids": "1.3.6.1.4.1.99999.1.1"}
            try:
                valid_response = probe(
                    {"address": "127.0.0.1", "port": port, "community": COMMUNITY, "profile": good})
            except HTTPException as error:  # pragma: no cover - shown as the test failure below
                self.fail(f"valid probe was refused: {error.status_code} {error.detail}")
            return {
                "bad_statuses": bad_statuses, "bad_requests": bad_requests,
                "profile_list": profile_list(),
                "valid_response": valid_response,
                "valid_requests": agent.requests,
                "valid_violations": agent.violations,
                "valid_kinds": {kind for kind, _names in agent.recorded_pdus},
            }


class TemplateGateAndLeakTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 0.4)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(set_custom_profiles, [])
        self.monitor = Lend()

    def test_two_phase_custom_template_gate_blocks_before_vendor_oids_and_revoked_sends_nothing(self):
        raw = {"id": "qa-custom", "label": "自定义 QA", "enterprise_prefixes": [f"{HUAWEI}."],
               "keywords": ["vrp"], "cpu_oids": [CPU_BASE]}
        approved = normalize_oid_profile(raw)
        changed = normalize_oid_profile({**raw, "mem_oids": [MEM_BASE]})
        values = switch_values("SW-CUSTOM", cpu=20, mem=40)
        device = target(0)
        with SnmpAgent(values) as agent:
            device = target(agent.port)
            item = collect_target_inspection(
                device, plan={"metrics_json": ["resources"]}, settings={},
                confirmation=confirmation(device, [approved]), hmac_key=KEY,
                current_custom_profiles=[changed], monitor=self.monitor,
                deadline_mono=time.monotonic() + 30.0, dual_sample_interval_s=0.05,
            )
            self.assertEqual(sorted(name for _kind, names in agent.recorded_pdus for name in names), sorted(SYSTEM))
            self.assertEqual({kind for kind, _names in agent.recorded_pdus}, {"GET"})
            self.assertNotIn(CPU_BASE, [name for _kind, names in agent.recorded_pdus for name in names])
            self.assertEqual(agent.requests, 4)
            self.assertEqual(agent.violations, [])
        self.assertEqual((item["collection_status"], item["conclusion"]), ("skipped", ""))
        self.assertEqual(item["error_msg"], "只读授权已失效：命中未批准自定义模板")
        self.assertEqual(item["metrics_json"], {})
        self.assertNotIn(COMMUNITY, json.dumps(item, ensure_ascii=False))

        with SnmpAgent(values) as agent:
            revoked = collect_target_inspection(
                target(agent.port), plan={"metrics_json": ["resources"]}, settings={},
                confirmation=None, hmac_key=KEY, current_custom_profiles=[approved], monitor=self.monitor,
                deadline_mono=time.monotonic() + 30.0, dual_sample_interval_s=0.05,
            )
            self.assertEqual(agent.requests, 0)
        self.assertEqual((revoked["collection_status"], revoked["error_kind"]), ("skipped", "readonly_unconfirmed"))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom_oid_profiles.json"
            path.write_text(json.dumps([{**raw, "set_oids": [CPU_BASE]}, raw]), encoding="utf-8")
            with self.assertLogs("network_monitor.snmp_inspection", "WARNING"):
                loaded = load_custom_profiles(path)
            self.assertEqual([profile["id"] for profile in loaded], ["qa-custom"])
            with self.assertRaises(ValueError):
                save_custom_profiles(path, [{**raw, "action": "set"}])
            with self.assertRaises(ValueError):
                validate_custom_profile_raw({**raw, "cpu_oids": ["1.3.6.1.4.1.2011"]})

    def test_credentials_never_appear_in_items_reports_or_readonly_status(self):
        values = switch_values("SW-SECRET", cpu=20, mem=40)
        device = target(0)
        with SnmpAgent(values) as agent:
            device = target(agent.port)
            item = collect_target_inspection(
                device, plan={"metrics_json": ["identity", "resources", "critical_ports"]}, settings={},
                confirmation=confirmation(device), hmac_key=KEY, current_custom_profiles=[], monitor=self.monitor,
                deadline_mono=time.monotonic() + 30.0, dual_sample_interval_s=0.05,
            )
        self.assertEqual(item["collection_status"], "valid")
        item_text = json.dumps(item, ensure_ascii=False)
        self.assertNotIn(COMMUNITY, item_text)
        run = {"plan_name": "QA 计划", "slot_time": "08:00", "plan_date": "2026-12-28",
               "started_at": "2026-12-28T08:00:00", "finished_at": "2026-12-28T08:00:05",
               "config_snapshot_json": {"scope_label": "全部设备"}}
        report_text = "\n".join(segment["content_markdown"] for segment in render_report_segments(
            run, [item], channel="preview", report_mode="summary", hide_address=True))
        self.assertNotIn(COMMUNITY, report_text)

        with MockSnmpV3Agent("reader", AUTH_KEY, PRIV_KEY, values) as agent:
            bad = target(agent.port, "v3", snmp_v3_auth_key="wrong-auth-qa", snmp_v3_priv_key="wrong-priv-qa")
            failed = collect_target_inspection(
                bad, plan={"metrics_json": ["identity", "resources"]}, settings={},
                confirmation=confirmation(bad), hmac_key=KEY, current_custom_profiles=[], monitor=self.monitor,
                deadline_mono=time.monotonic() + 30.0, dual_sample_interval_s=0.05,
            )
            self.assertEqual(failed["collection_status"], "failed")
            failed_text = json.dumps(failed, ensure_ascii=False)
            for secret in ("wrong-auth-qa", "wrong-priv-qa", AUTH_KEY, PRIV_KEY):
                self.assertNotIn(secret, failed_text)
            self.assertEqual(agent.recorded_pdus, [])
            self.assertEqual(agent.violations, [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = MonitorDatabase(root / "data" / "monitor.db")
            config_dir = root / "config"
            v2 = target(161)
            v3 = target(161, "v3")
            snapshot = {"targets": [
                {**v2, "check_id": "v2", "name": "v2"},
                {**v3, "check_id": "v3", "name": "v3"},
            ], "settings": {"daily_report_enabled": False, "daily_report_time": ""}}
            runtime = mock.Mock(database=db, get_state_snapshot=mock.Mock(return_value=snapshot))
            runtime.notifier.channel_readiness.return_value = {"wechat": False, "dingtalk": False, "feishu": False, "custom": False}
            service = SnmpInspectionService(runtime, config_dir=config_dir)
            self.addCleanup(service.stop)
            service.confirm_readonly(["v2", "v3"])
            payload = json.dumps({"status": service.readonly_status(), "plans": service.list_plans(),
                                  "template": service.morning_template()}, ensure_ascii=False)
            for secret in (COMMUNITY, AUTH_KEY, PRIV_KEY):
                self.assertNotIn(secret, payload)


if __name__ == "__main__":
    unittest.main()
