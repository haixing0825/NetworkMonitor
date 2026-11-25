"""Tests for Wave 1: SNMP vendor OID profiles, SNMPv3 auth, critical ports, and metrics_json."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.core.alert import evaluate_performance_warnings
from app.core.snmp_check import build_snmp_auth, evaluate_critical_ports, parse_critical_ports
from app.core.snmp_profiles import match_vendor_profile
from app.utils.database import MonitorDatabase


class VendorProfileMatchingTests(unittest.TestCase):
    def test_matches_mainstream_switch_vendors_by_oid_or_descr(self) -> None:
        self.assertEqual(match_vendor_profile("1.3.6.1.4.1.2011.2.23.225")["id"], "huawei")
        self.assertEqual(match_vendor_profile("1.3.6.1.4.1.25506.1.512")["id"], "h3c")
        self.assertEqual(match_vendor_profile("1.3.6.1.4.1.9.1.1208")["id"], "cisco")
        self.assertEqual(match_vendor_profile("1.3.6.1.4.1.4881.1.1.10.1.99")["id"], "ruijie")
        self.assertEqual(match_vendor_profile("", "H3C Comware Platform Software")["id"], "h3c")
        self.assertEqual(match_vendor_profile("1.3.6.1.4.1.8072.3.2.10", "Linux")["id"], "generic")


class SnmpV3AuthAndCriticalPortsTests(unittest.TestCase):
    def test_builds_v3_auth_and_rejects_empty_user(self) -> None:
        auth = build_snmp_auth(
            version="v3", v3_user="opsadmin", v3_auth_proto="SHA", v3_auth_key="AuthPass123",
            v3_priv_proto="AES", v3_priv_key="PrivPass123",
        )
        self.assertEqual(auth.userName, "opsadmin")
        with self.assertRaises(ValueError):
            build_snmp_auth(version="v3", v3_user="")

    def test_evaluates_critical_ports_up_down_and_missing(self) -> None:
        ports = parse_critical_ports("GigabitEthernet0/0/24，XGE1/0/1, Eth99")
        self.assertEqual(ports, ["GigabitEthernet0/0/24", "XGE1/0/1", "Eth99"])
        descrs = {1: "GigabitEthernet0/0/24", 2: "XGE1/0/1", 3: "GigabitEthernet0/0/1"}
        oper = {1: 1, 2: 2, 3: 2}  # non-critical port 3 is down and must be ignored
        states, downs = evaluate_critical_ports(descrs, oper, ports)
        self.assertEqual(states["GigabitEthernet0/0/24"], "UP")
        self.assertEqual(states["XGE1/0/1"], "DOWN")
        self.assertEqual(states["Eth99"], "MISSING")
        self.assertEqual(len(downs), 2)

    def test_alert_triggers_on_critical_port_down_and_high_temp(self) -> None:
        target = {"name": "核心交换机", "address": "10.0.0.1", "check_type": "snmp"}
        result = {
            "status": "up",
            "latency": 5.0,
            "metrics": {"cpu": 25, "temp": 80, "critical_ports_down": ["XGE1/0/1(DOWN)"]},
        }
        warns = evaluate_performance_warnings(target, result, {"snmp_temp_threshold": 75, "snmp_cpu_threshold": 90})
        self.assertEqual(len(warns), 2)
        self.assertTrue(any("温度过高" in w for w in warns))
        self.assertTrue(any("关键端口断开" in w for w in warns))


class MetricsJsonPersistenceTests(unittest.TestCase):
    def test_persists_and_reads_structured_metrics_in_target_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "m.db")
            target = {"name": "SW-Core", "address": "10.0.0.1", "check_type": "snmp"}
            db.save_result(
                target,
                {
                    "status": "up", "latency": 4.2, "error_msg": "", "detail": "CPU 32%，温度 46℃",
                    "check_time": datetime.now().isoformat(timespec="seconds"),
                    "metrics": {"vendor": "huawei", "cpu": 32.0, "mem": 48.0, "temp": 46.0, "ports_up": 20},
                },
            )
            hist = db.get_target_history(target, hours=1)
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["metrics"]["vendor"], "huawei")
            self.assertEqual(hist[0]["metrics"]["temp"], 46.0)


if __name__ == "__main__":
    unittest.main()
