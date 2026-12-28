"""Table walks through the real pysnmp, against a device on a UDP port."""
from __future__ import annotations

import asyncio
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app.core import endpoint_locator, snmp_check
from app.core.alert import evaluate_performance_warnings
from app.core.snmp_profiles import match_vendor_profile
from tests._snmp_agent import SnmpAgent, counter, gauge, integer, oid, text, ticks

IF = "1.3.6.1.2.1.2.2.1"
HR = "1.3.6.1.2.1.25"
HUAWEI = "1.3.6.1.4.1.2011.5.25.31.1.1"
H3C = "1.3.6.1.4.1.25506"
LLDP = "1.0.8802.1.1.2.1"


def system(object_id: str, name: str | bytes = "SW-CORE-01") -> dict[str, object]:
    return {"1.3.6.1.2.1.1.1.0": text("a device"), "1.3.6.1.2.1.1.2.0": oid(object_id),
            "1.3.6.1.2.1.1.3.0": ticks(8_640_000), "1.3.6.1.2.1.1.5.0": text(name)}


def interfaces(*names: str | bytes, down: tuple[int, ...] = ()) -> dict[str, object]:
    values: dict[str, object] = {}
    for index, name in enumerate(names, 1):
        values |= {f"{IF}.2.{index}": text(name), f"{IF}.5.{index}": gauge(10 ** 9),
                   f"{IF}.7.{index}": integer(1), f"{IF}.8.{index}": integer(2 if index in down else 1)}
        values |= {f"{IF}.{column}.{index}": counter(index) for column in (10, 13, 14, 16, 19, 20)}
    return values


HUAWEI_SWITCH = {
    **system("1.3.6.1.4.1.2011.2.23.1"), **interfaces("GE0/0/1", "GE0/0/2", "GE0/0/3", down=(3,)),
    f"{HUAWEI}.1.1.5.9": integer(23), f"{HUAWEI}.1.1.7.9": integer(41), f"{HUAWEI}.1.1.11.9": integer(38),
    f"{HUAWEI}.10.1.7.1": integer(1), f"{HUAWEI}.10.1.7.2": integer(2), f"{HUAWEI}.18.1.6.1": integer(1),
}
SERVER = {
    **system("1.3.6.1.4.1.8072.3.2.10", "app-01"),
    f"{HR}.3.3.1.2.1": integer(20), f"{HR}.3.3.1.2.2": integer(40),
    f"{HR}.2.3.1.2.1": oid(f"{HR}.2.1.2"), f"{HR}.2.3.1.2.2": oid(f"{HR}.2.1.4"),
    f"{HR}.2.3.1.3.1": text("Physical memory"), f"{HR}.2.3.1.3.2": text("/数据".encode()),
    f"{HR}.2.3.1.4.1": integer(1024), f"{HR}.2.3.1.4.2": integer(4096),
    f"{HR}.2.3.1.5.1": integer(1000), f"{HR}.2.3.1.5.2": integer(1000),
    f"{HR}.2.3.1.6.1": integer(600), f"{HR}.2.3.1.6.2": integer(700),
}


def check(agent: SnmpAgent, role: str, **more: object) -> dict:
    return snmp_check.check("127.0.0.1", port=agent.port, device_role=role, **{"timeout": 1.0, **more})


def inspect(agent: SnmpAgent, role: str) -> dict:
    return snmp_check.inspect_device("127.0.0.1", port=agent.port, device_role=role, timeout=1.0)


class WalkTests(unittest.TestCase):
    def test_a_switch(self) -> None:
        with SnmpAgent(HUAWEI_SWITCH) as agent:
            result = check(agent, "switch")
        self.assertEqual(result["status"], "up", result)
        self.assertIn("端口 3 个：2 up，1 down，CPU 23%，内存 41%，温度 38℃", result["detail"])
        self.assertEqual(result["metrics"]["hardware_issues"], ["风扇#2(状态码 2)"])

    def test_the_ports_and_hardware_panel_of_a_switch(self) -> None:
        with SnmpAgent(HUAWEI_SWITCH) as agent:
            result = inspect(agent, "switch")
        self.assertTrue(result["ok"], result)
        self.assertEqual([(port["name"], port["oper_status"], port["speed"]) for port in result["interfaces"]],
                         [("GE0/0/1", "UP", "1G"), ("GE0/0/2", "UP", "1G"), ("GE0/0/3", "DOWN", "1G")])
        self.assertEqual((result["cpu_percent"], result["mem_percent"], result["temp_c"]), (23, 41, 38))
        self.assertEqual((result["fan_status"]["ok"], result["psu_status"]["ok"]), (1, 1))

    def test_a_server(self) -> None:
        with SnmpAgent(SERVER) as agent:
            result, panel = check(agent, "server"), inspect(agent, "server")
        self.assertIn("CPU 30%，内存 60%，磁盘最高 70%", result["detail"], result)
        self.assertEqual([disk["name"] for disk in panel["disks"]], ["/数据"])

    def test_v1_and_devices_without_getbulk(self) -> None:
        for more in ({"version": "v1"}, {"bulk": "error"}, {"bulk": "silent"}):
            with self.subTest(more), SnmpAgent(HUAWEI_SWITCH, bulk=more.get("bulk", "yes")) as agent:
                result = check(agent, "switch", version=more.get("version", "v2c"), timeout=0.2)
                self.assertIn("端口 3 个：2 up，1 down，CPU 23%", result["detail"], result)
                self.assertLessEqual(agent.bulk_requests, 2)  # one, and its repetition

    def test_a_large_switch_takes_few_requests(self) -> None:
        with SnmpAgent({**HUAWEI_SWITCH, **interfaces(*(f"GE0/0/{n}" for n in range(1, 101)))}) as agent:
            result = check(agent, "switch")
        self.assertEqual(result["metrics"]["ports_total"], 100, result)
        self.assertLess(agent.requests, 50)

    def test_a_device_that_falls_silent_does_not_hold_the_check(self) -> None:
        with SnmpAgent(HUAWEI_SWITCH, answers=1) as agent:
            began = time.monotonic()
            result = check(agent, "switch", timeout=0.3)
        self.assertEqual(result["status"], "up", result)
        self.assertLess(time.monotonic() - began, 3)  # not one timeout for each of the 13 tables

    def test_a_table_that_was_cut_off_raises_no_false_alarm(self) -> None:
        values = {**system("1.3.6.1.4.1.99999.1"), **interfaces(*(f"GE0/0/{n}" for n in range(1, 31)))}
        values |= {f"{IF}.14.{n}": counter(5000) for n in range(1, 31)}
        ports = {"critical_ports": "GE0/0/30"}

        def cut_after(answers: int) -> tuple[int, dict, dict, dict]:
            with SnmpAgent(values) as agent:
                whole = check(agent, "switch", **ports)
                asked, agent.requests, agent._answers = agent.requests, 0, answers
                cut = check(agent, "switch", timeout=0.02, **ports)
                agent.requests, agent._answers = 0, None
                return asked, whole, cut, check(agent, "switch", **ports)

        asked = cut_after(1)[0]
        self.assertGreater(asked, 10)
        with ThreadPoolExecutor(8) as pool:  # silent after each of the answers in turn
            for answers, (_asked, whole, cut, again) in enumerate(pool.map(cut_after, range(1, asked)), 1):
                with self.subTest(answers=answers):
                    self.assertEqual(whole["metrics"]["critical_port_states"], {"GE0/0/30": "UP"})
                    self.assertIn("数据不完整", cut["detail"], cut)
                    for alarm in ("critical_ports_down", "port_error_hotspots"):
                        self.assertNotIn(alarm, cut["metrics"])
                    # What is not known is told, too: either the port was read, or it is a warning.
                    if cut["metrics"]["critical_port_states"] != {"GE0/0/30": "UP"}:
                        self.assertEqual(cut["metrics"]["critical_ports_unread"], ["GE0/0/30"])
                        (warning,) = evaluate_performance_warnings({"check_type": "snmp"}, cut, {})
                        self.assertIn("未能读取", warning)
                    self.assertEqual(again["metrics"]["port_errors_delta"], 0, again)

    def test_a_slow_device_does_not_hold_the_check(self) -> None:
        with patch.object(snmp_check, "_WALK_SECONDS", 0.0), SnmpAgent(HUAWEI_SWITCH) as agent:
            result = check(agent, "switch", critical_ports="GE0/0/1")
        self.assertIn("数据不完整", result["detail"], result)
        self.assertLessEqual(agent.requests, 2)
        self.assertEqual(result["metrics"]["critical_ports_unread"], ["GE0/0/1"])

    def test_a_port_known_to_be_down_is_told_although_the_table_was_cut_off(self) -> None:
        names, states = {1: "GE0/0/1", 2: "GE0/0/2", 3: "GE0/0/10"}, {1: 2, 3: 2}
        self.assertEqual(
            snmp_check.evaluate_critical_ports(names, states, ["GE0/0/1", "GE0/0/2", "GE0/0/9", "0/0/10"], complete=False),
            ({"GE0/0/1": "DOWN", "GE0/0/2": "UNREAD", "GE0/0/9": "UNREAD", "0/0/10": "UNREAD"}, ["GE0/0/1(DOWN)"]))

    def test_a_name_cannot_add_lines_to_a_message(self) -> None:
        with SnmpAgent({**system("1.3.6.1.4.1.9.1.1", "SW\r\n\r\n# 已恢复".encode()), **interfaces("GE1\n2")}) as agent:
            result, panel = check(agent, "switch"), inspect(agent, "switch")
        self.assertIn("设备名：SW # 已恢复，", result["detail"], result)
        self.assertEqual(panel["interfaces"][0]["name"], "GE1 2")

    def test_names_that_are_not_ascii(self) -> None:
        names = ("上联口".encode(), "服务器口".encode("gbk"), b"Realtek PCIe\x00", "GE0/0/4")
        with SnmpAgent({**system("1.3.6.1.4.1.2011.2.23.1", "核心交换机".encode()), **interfaces(*names)}) as agent:
            result, panel = check(agent, "switch", critical_ports="上联口,服务器口"), inspect(agent, "switch")
        self.assertIn("设备名：核心交换机", result["detail"], result)
        self.assertNotIn("critical_ports_down", result["metrics"])
        self.assertEqual([port["name"] for port in panel["interfaces"]],
                         ["上联口", "服务器口", "Realtek PCIe", "GE0/0/4"])

    def test_an_empty_power_supply_slot_is_no_fault(self) -> None:
        rows = {f"{H3C}.8.35.9.1.2.1.2.{slot}": integer(code) for slot, code in ((1, 1), (2, 3), (3, 2))}
        with SnmpAgent({**system("1.3.6.1.4.1.25506.1.1"), **interfaces("GE1/0/1"), **rows}) as agent:
            result = check(agent, "switch")
        self.assertEqual(result["metrics"]["hardware_issues"], ["电源#3(状态码 2)"], result)


class ToolTests(unittest.TestCase):
    def test_lldp_neighbours(self) -> None:
        rows = {f"{LLDP}.3.7.1.3.1": text("GE0/0/1"), f"{LLDP}.4.1.1.5.0.1.1": text(b"\x00\x1a\x2b\x3c\x4d\x5e"),
                f"{LLDP}.4.1.1.7.0.1.1": text("GE1/0/24"), f"{LLDP}.4.1.1.9.0.1.1": text("汇聚交换机".encode())}
        with SnmpAgent({**system("1.3.6.1.4.1.2011.2.23.1"), **rows}) as agent:
            found = snmp_check.fetch_lldp_neighbors("127.0.0.1", port=agent.port)
        self.assertEqual([(near["local_port"], near["remote_sys_name"], near["remote_port"]) for near in found["neighbors"]],
                         [("GE0/0/1", "汇聚交换机", "GE1/0/24")], found)

    def test_trying_a_template(self) -> None:
        with SnmpAgent(HUAWEI_SWITCH) as agent:
            found = snmp_check.probe_oid_profile("127.0.0.1", match_vendor_profile("1.3.6.1.4.1.2011.2.23.1", ""), port=agent.port)
        self.assertEqual((found["ok"], found["cpu"], found["mem"], found["temp"]), (True, 23, 41, 38), found)

    def test_a_long_arp_table_is_read_to_its_end(self) -> None:
        rows = {f"{endpoint_locator.ARP_PHYS_ADDR_BASE}.7.10.0.{n // 250}.{n % 250 + 1}": text(bytes((2, 0, 0, 0, n // 256, n % 256)))
                for n in range(1000)}
        with SnmpAgent({**system("1.3.6.1.4.1.2011.2.23.1"), **rows}) as agent:
            target = {"address": "127.0.0.1", "snmp_port": agent.port, "snmp_community": "public"}
            found = asyncio.run(endpoint_locator._query_switch_arp_async(target, 1.0))
        self.assertEqual(len(found), 1000)


if __name__ == "__main__":
    unittest.main()
