"""Unit tests for v3.2 features: domestic OID profiles, custom OIDs, port errors/hardware/DDM, ARP/MAC locator."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.core.alert import evaluate_performance_warnings
from app.core.endpoint_locator import (
    normalize_mac,
    parse_arp_table,
    parse_fdb_entries,
    parse_locator_query,
    rank_endpoint_matches,
)
from app.core.snmp_check import (
    compute_port_error_deltas,
    evaluate_hardware_statuses,
    parse_ddm_power_values,
    summarize_optical_ddm,
)
from app.core.snmp_profiles import (
    load_custom_profiles,
    match_vendor_profile,
    save_custom_profiles,
    set_custom_profiles,
)


class DomesticAndCustomOidProfileTests(unittest.TestCase):
    def tearDown(self) -> None:
        set_custom_profiles([])

    def test_matches_domestic_firewalls_switches_and_longest_prefix_ibmc(self) -> None:
        cases = [
            ("1.3.6.1.4.1.2011.2.235.1.1", "", "huawei_ibmc"),
            ("1.3.6.1.4.1.2011.2.23.100", "", "huawei"),
            ("1.3.6.1.4.1.35047.1", "", "sangfor"),
            ("1.3.6.1.4.1.51946.1", "", "qianxin"),
            ("1.3.6.1.4.1.25882.1", "", "venustech"),
            ("1.3.6.1.4.1.14331.1", "", "topsec"),
            ("1.3.6.1.4.1.28557.1", "", "hillstone"),
            ("1.3.6.1.4.1.31648.1", "", "dptech"),
            ("1.3.6.1.4.1.3902.3", "", "zte"),
            ("1.3.6.1.4.1.5651.1", "", "maipu"),
            ("1.3.6.1.4.1.37945.1", "", "inspur_sugon_bmc"),
            ("", "Sangfor NGAF Firewall 8.0", "sangfor"),
            ("", "Hillstone StoneOS SG-6000", "hillstone"),
        ]
        for oid, descr, expected_id in cases:
            profile = match_vendor_profile(oid, descr)
            self.assertEqual(profile["id"], expected_id, f"Failed for oid={oid!r}, descr={descr!r}")

    def test_custom_oid_profile_persistence_and_override_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom_oid_profiles.json"
            saved = save_custom_profiles(
                path,
                [
                    {
                        "id": "my_huawei_s5735",
                        "label": "自定义华为 S5735",
                        "enterprise_prefixes": "1.3.6.1.4.1.2011.2.23.5735",
                        "cpu_oids": "1.3.6.1.4.1.2011.5.25.31.1.1.1.1.5",
                        "ddm_scale": "0.01",
                    }
                ],
            )
            self.assertEqual(len(saved), 1)
            reloaded = load_custom_profiles(path)
            self.assertEqual(reloaded[0]["label"], "自定义华为 S5735")
            matched = match_vendor_profile("1.3.6.1.4.1.2011.2.23.5735.1", "Huawei VRP")
            self.assertEqual(matched["id"], "my_huawei_s5735")


class HardwareAndLinkQualityTests(unittest.TestCase):
    def test_port_error_and_discard_deltas_with_32bit_wrap(self) -> None:
        prev = {1: (100, 10, 5, 0), 2: (2**32 - 5, 0, 0, 0)}
        curr = {1: (120, 15, 12, 3), 2: (10, 0, 0, 0)}
        descrs = {1: "GE0/0/1", 2: "GE0/0/2"}
        info = compute_port_error_deltas(prev, curr, 60.0, descrs)
        self.assertEqual(info["errors_delta"], 25 + 15)
        self.assertEqual(info["discards_delta"], 10)
        self.assertEqual(info["hotspots"][0]["port"], "GE0/0/1")
        self.assertEqual(info["hotspots"][0]["delta"], 35)
        self.assertEqual(info["hotspots"][1]["delta"], 15)

    def test_fan_psu_hardware_status_and_graceful_empty(self) -> None:
        self.assertIsNone(evaluate_hardware_statuses([], (1,), "风扇"))
        rows = [((1, 2, 1), 1), ((1, 2, 2), 2), ((1, 2, 3), 1)]
        res = evaluate_hardware_statuses(rows, (1,), "风扇")
        assert res is not None
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["ok"], 2)
        self.assertEqual(res["fault_count"], 1)
        self.assertIn("风扇#2", res["faults"][0])

    def test_optical_ddm_parsing_and_alerts(self) -> None:
        rx_rows = [
            ((1, 2, 10), -450),       # -4.50 dBm (healthy)
            ((1, 2, 11), -2350),      # -23.50 dBm (low!)
            ((1, 2, 12), -2147483648),  # vendor sentinel -> ignored
        ]
        tx_rows = [((1, 2, 10), -210), ((1, 2, 11), -320)]
        rx_map = parse_ddm_power_values(rx_rows, scale=0.01)
        tx_map = parse_ddm_power_values(tx_rows, scale=0.01)
        self.assertNotIn(12, rx_map)

        ddm = summarize_optical_ddm(rx_map, tx_map, low_rx_dbm=-20.0, name_map={10: "XGE0/0/1", 11: "XGE0/0/2"})
        self.assertEqual(ddm["min_rx_dbm"], -23.5)
        self.assertEqual([p["name"] for p in ddm["low_optical_ports"]], ["XGE0/0/2"])

        warnings = evaluate_performance_warnings(
            {"name": "Core-SW", "check_type": "snmp"},
            {
                "status": "up",
                "metrics": {
                    "hardware_issues": ["电源#2(状态码 3)"],
                    "port_error_hotspots": [{"port": "GE0/0/1", "delta": 25}],
                    "low_optical_ports": ddm["low_optical_ports"],
                    "min_rx_dbm": ddm["min_rx_dbm"],
                },
            },
            {
                "snmp_hardware_alert_enabled": True,
                "snmp_port_error_threshold": 10,
                "snmp_ddm_low_rx_dbm": -20.0,
            },
        )
        joined = " | ".join(warnings)
        self.assertIn("硬件故障", joined)
        self.assertIn("端口错包/丢包异常", joined)
        self.assertIn("光模块收光功率过低", joined)


class EndpointLocatorTests(unittest.TestCase):
    def test_mac_normalization_and_query_parsing(self) -> None:
        self.assertEqual(normalize_mac("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")
        self.assertEqual(normalize_mac("aabb.ccdd.eeff"), "AA:BB:CC:DD:EE:FF")
        self.assertEqual(normalize_mac("0xaabbccddeeff"), "AA:BB:CC:DD:EE:FF")
        self.assertEqual(normalize_mac(bytes.fromhex("aabbccddeeff")), "AA:BB:CC:DD:EE:FF")

        self.assertEqual(parse_locator_query("192.168.10.55"), ("ip", "192.168.10.55"))
        self.assertEqual(parse_locator_query("aabb.ccdd.eeff"), ("mac", "AA:BB:CC:DD:EE:FF"))
        with self.assertRaises(ValueError):
            parse_locator_query("not-an-ip-or-mac")

    def test_arp_fdb_parsing_and_trunk_uplink_filtering(self) -> None:
        arp = parse_arp_table([
            ((1, 3, 6, 1, 2, 1, 4, 22, 1, 2, 10, 192, 168, 10, 55), bytes.fromhex("aabbccddeeff")),
        ])
        self.assertEqual(arp[0]["ip"], "192.168.10.55")
        self.assertEqual(arp[0]["mac"], "AA:BB:CC:DD:EE:FF")

        target_mac_tuple = (0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF)
        dot1q_rows = [
            ((1, 3, 6, 1, 2, 1, 17, 7, 1, 2, 2, 1, 2, 100, *target_mac_tuple), 5),
            # 10 MACs on bridge port 24 (simulating trunk/uplink)
            *[((1, 3, 6, 1, 2, 1, 17, 7, 1, 2, 2, 1, 2, 100, 0x00, 0x11, 0x22, 0x33, 0x44, i), 24) for i in range(10)],
        ]
        entries, counts = parse_fdb_entries(
            dot1d_rows=[],
            dot1q_rows=dot1q_rows,
            bridge_to_ifindex={5: 105, 24: 124},
            if_descrs={105: "GE0/0/5", 124: "GE0/0/24"},
            if_speeds={105: 1_000_000_000, 124: 10_000_000_000},
        )
        self.assertEqual(counts["GE0/0/5"], 1)
        self.assertEqual(counts["GE0/0/24"], 10)

        # Simulate Core-SW seeing MAC on Eth-Trunk1 and Access-SW seeing it on GE0/0/5 (1 MAC) + GE0/0/24 (uplink)
        switch_tables = [
            {
                "switch_name": "Core-SW",
                "switch_address": "10.0.0.1",
                "location": "A01",
                "notes": "",
                "fdb_entries": [{"mac": "AA:BB:CC:DD:EE:FF", "vlan": "100", "port_name": "Eth-Trunk1", "speed": "10G"}],
                "port_mac_counts": {"Eth-Trunk1": 2},
            },
            {
                "switch_name": "Access-SW-3F",
                "switch_address": "10.0.0.31",
                "location": "3F-弱电间",
                "notes": "上联口：GE0/0/24 -> Core-SW:GE0/0/1",
                "fdb_entries": entries + [{"mac": "AA:BB:CC:DD:EE:FF", "vlan": "100", "port_name": "GE0/0/24", "speed": "10G"}],
                "port_mac_counts": counts,
            },
        ]
        access, uplinks = rank_endpoint_matches("AA:BB:CC:DD:EE:FF", switch_tables, trunk_mac_threshold=8)
        self.assertEqual(len(access), 1)
        self.assertEqual(access[0]["switch_name"], "Access-SW-3F")
        self.assertEqual(access[0]["port_name"], "GE0/0/5")
        self.assertEqual(access[0]["vlan"], "100")
        self.assertEqual(access[0]["speed"], "1G")
        self.assertEqual(len(uplinks), 2)


if __name__ == "__main__":
    unittest.main()
