"""The read-only collector of the SNMP inspection, against devices on real UDP ports (Task 6)."""
from __future__ import annotations

import json
import time
import unittest
from contextlib import contextmanager
from unittest import mock

from app.core import snmp_check
from app.core.snmp_inspection import collector
from app.core.snmp_inspection.collector import collect_target_inspection
from app.core.snmp_inspection.readonly_guard import compute_credential_fingerprint, snapshot_approved_custom_profiles
from app.core.snmp_profiles import normalize_oid_profile
from tests._snmp_agent import SnmpAgent, counter, counter64, integer, oid, text, ticks
from tests._snmp_v3_agent import MockSnmpV3Agent

KEY = b"k" * 32
SYSTEM = [snmp_check.SYS_DESCR_OID, snmp_check.SYS_OBJECT_ID_OID, snmp_check.SYS_UPTIME_OID, snmp_check.SYS_NAME_OID]
HUAWEI = "1.3.6.1.4.1.2011"
CPU, MEM, TEMP = (f"{HUAWEI}.5.25.31.1.1.1.1.{leaf}" for leaf in (5, 7, 11))
FAN, PSU = f"{HUAWEI}.5.25.31.1.1.10.1.7", f"{HUAWEI}.5.25.31.1.1.18.1.6"
RX = f"{HUAWEI}.5.25.31.1.1.3.1.8"
HC_IN, HC_OUT = "1.3.6.1.2.1.31.1.1.1.6", "1.3.6.1.2.1.31.1.1.1.10"
ALL = ["identity", "uptime", "resources", "temperature", "critical_ports", "hardware", "bandwidth", "port_quality", "optical_ddm"]
SECRET = "s3cret-word"


def system(descr="Huawei Versatile Routing Platform Software VRP (R) software, Version 5.170 (S5735 V200R019C10SPC500)",
           object_id=f"{HUAWEI}.2.23.1", uptime=360_000):
    return {snmp_check.SYS_DESCR_OID: text(descr), snmp_check.SYS_OBJECT_ID_OID: oid(object_id),
            snmp_check.SYS_UPTIME_OID: ticks(uptime), snmp_check.SYS_NAME_OID: text("SW-CORE")}


def interfaces(names, down=()):
    """ifDescr and ifOperStatus, by index from 1."""
    values = {}
    for index, name in enumerate(names, 1):
        values[f"{snmp_check.IF_DESCR_BASE}.{index}"] = text(name)
        values[f"{snmp_check.IF_OPER_STATUS_BASE}.{index}"] = integer(2 if name in down else 1)
    return values


def counters(octets=1000, errors=0, index=1):
    return {
        f"{HC_IN}.{index}": counter64(octets), f"{HC_OUT}.{index}": counter64(octets),
        **{f"{base}.{index}": counter(errors) for base in (
            snmp_check.IF_IN_ERRORS_BASE, snmp_check.IF_OUT_ERRORS_BASE, snmp_check.IF_IN_DISCARDS_BASE, snmp_check.IF_OUT_DISCARDS_BASE)}}


class Moving(SnmpAgent):
    """A device whose counters go on by ``step`` each time their column is read from the start."""

    def __init__(self, values, step, **options):
        super().__init__(values, **options)
        inner = self._device.respond

        def respond(pdu):
            answer = inner(pdu)
            _kind, names = self._device.recorded_pdus[-1]
            for base, change in step.items():
                if names == [base]:
                    for name, value in self._device.values.items():
                        if name[:-1] == tuple(map(int, base.split("."))):
                            self._device.values[name] = value.clone(int(value) + change)
            return answer

        self._device.respond = respond


class Monitor:
    """Lends every device, and knows whether it is lent."""

    def __init__(self, gives=True):
        self.gives, self.leased, self.asked = gives, False, []

    @contextmanager
    def lease_target(self, target, *, timeout_s=5.0, poll_interval_s=0.2):
        self.asked.append(timeout_s)
        self.leased = self.gives
        try:
            yield self.gives
        finally:
            self.leased = False


class Ticket:
    def __init__(self, *answers):
        self.answers = list(answers)

    def is_current(self):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    @contextmanager
    def hold(self):
        yield self.is_current()


def confirm(target, profiles=()):
    return {"credential_fingerprint": compute_credential_fingerprint(target, KEY), "device_role": target["device_role"],
            "approved_custom_profiles_json": snapshot_approved_custom_profiles(list(profiles))}


class CollectorCase(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 0.4)
        patch.start()
        self.addCleanup(patch.stop)
        self.monitor = Monitor()

    def target(self, port, **changes):
        return {"name": "核心交换机", "address": "127.0.0.1", "check_type": "snmp", "snmp_port": port, "snmp_version": "v2c",
                "snmp_community": SECRET, "device_role": "switch", "group": "机房", "check_id": "chk1", "asset_id": "as1",
                "enabled": True, **changes}

    def collect(self, port, *, metrics=ALL, settings=None, approved=(), current=(), confirmation=True, seconds=30.0,
                interval=0.05, ticket=None, **changes):
        target = self.target(port, **changes)
        return collect_target_inspection(
            target, plan={"metrics_json": list(metrics)}, settings=settings or {},
            confirmation=confirm(target, approved) if confirmation is True else confirmation,
            hmac_key=KEY, current_custom_profiles=list(current), monitor=self.monitor,
            deadline_mono=time.monotonic() + seconds, gate_ticket=ticket, dual_sample_interval_s=interval)

    def requested(self, agent):
        return [name for _kind, names in agent.recorded_pdus for name in names]


class GateTests(CollectorCase):
    template = {"id": "mine", "label": "自定义", "enterprise_prefixes": [f"{HUAWEI}."], "cpu_oids": [CPU]}

    def test_two_phase_gate_aborts_before_vendor_oids_when_custom_template_unapproved(self):
        approved = normalize_oid_profile(self.template)
        changed = normalize_oid_profile({**self.template, "mem_oids": [MEM]})
        with SnmpAgent({**system(), f"{CPU}.1": integer(20), f"{MEM}.1": integer(30)}) as agent:
            item = self.collect(agent.port, approved=[approved], current=[changed])
        self.assertEqual((item["collection_status"], item["conclusion"]), ("skipped", ""))
        self.assertEqual(item["error_msg"], "只读授权已失效：命中未批准自定义模板")
        self.assertEqual(sorted(self.requested(agent)), sorted(SYSTEM))
        self.assertEqual({kind for kind, _names in agent.recorded_pdus}, {"GET"})
        self.assertEqual(item["metrics_json"], {})

    def test_an_approved_custom_template_is_read(self):
        approved = normalize_oid_profile(self.template)
        with SnmpAgent({**system(), f"{CPU}.1": integer(20)}) as agent:
            item = self.collect(agent.port, metrics=["resources"], approved=[approved], current=[approved])
        self.assertEqual((item["collection_status"], item["conclusion"]), ("valid", "normal"))
        self.assertEqual(item["metrics_json"]["cpu"]["value"], 20.0)

    def test_without_a_valid_confirmation_no_packet_is_sent(self):
        with SnmpAgent(system()) as agent:
            unconfirmed = self.collect(agent.port, confirmation=None)
            stale = self.collect(agent.port, confirmation=confirm(self.target(agent.port, snmp_community="other")))
        self.assertEqual([i["collection_status"] for i in (unconfirmed, stale)], ["skipped", "skipped"])
        self.assertEqual([i["error_kind"] for i in (unconfirmed, stale)], ["readonly_unconfirmed", "readonly_invalidated"])
        self.assertEqual(agent.requests, 0)


class PortTests(CollectorCase):
    def ports(self, agent_values, wanted, **options):
        with SnmpAgent({**system(), **agent_values}, **options) as agent:
            item = self.collect(agent.port, metrics=["critical_ports"], snmp_critical_ports=wanted)
        self.agent = agent
        return item

    def test_critical_port_unique_match_and_600_port_truncation(self):
        many = interfaces([f"GE1/0/{n}" for n in range(1, 601)])
        item = self.ports(many, "GE1/0/550,GE1/0/3")
        self.assertEqual(item["metrics_json"]["critical_ports"]["value"], {"GE1/0/550": "UNREAD", "GE1/0/3": "UP"})
        self.assertEqual(item["conclusion"], "warning")
        self.assertIn("missing_metrics", item["tags_json"])

        item = self.ports(interfaces(["GE1/0/1"]), "GE1/0/9")
        self.assertEqual(item["metrics_json"]["critical_ports"]["value"], {"GE1/0/9": "MISSING"})
        self.assertEqual(item["conclusion"], "data_incomplete")

        item = self.ports(interfaces(["GE1/0/20", "GE1/0/2", "GE11/0/2"], down=("GE1/0/20",)), "1/0/2")
        self.assertEqual(item["metrics_json"]["critical_ports"]["value"], {"GE1/0/2": "UP"})
        self.assertEqual(item["conclusion"], "normal")
        self.assertEqual([n for n in self.requested(self.agent) if n.startswith(snmp_check.IF_OPER_STATUS_BASE)],
                         [f"{snmp_check.IF_OPER_STATUS_BASE}.2"])  # asked for directly, no walk

        item = self.ports(interfaces(["GE1/0/2", "XGE1/0/2"]), "1/0/2")
        self.assertEqual(item["metrics_json"]["critical_ports"]["value"], {"1/0/2": "AMBIGUOUS"})
        self.assertEqual(item["conclusion"], "data_incomplete")

    def test_a_port_that_is_down_is_abnormal(self):
        item = self.ports(interfaces(["GE1/0/1", "GE1/0/2"], down=("GE1/0/2",)), "GE1/0/1,GE1/0/2")
        self.assertEqual(item["conclusion"], "abnormal")
        self.assertEqual(item["metrics_json"]["critical_ports"]["down"], ["GE1/0/2"])
        self.assertIn("critical_port_down", item["tags_json"])

    def test_part_of_a_name_does_not_count_in_a_table_that_was_cut_off(self):
        item = self.ports(interfaces([f"GE1/0/{n}" for n in range(1, 601)]), "1/0/3")
        self.assertEqual(item["metrics_json"]["critical_ports"]["value"], {"1/0/3": "UNREAD"})

    def test_a_refused_table_is_unread_and_not_missing(self):
        item = self.ports(interfaces(["GE1/0/1"]), "GE1/0/1", denied=(snmp_check.IF_DESCR_BASE,))
        self.assertEqual(item["metrics_json"]["critical_ports"]["value"], {"GE1/0/1": "UNREAD"})
        self.assertEqual(item["conclusion"], "warning")


class SamplingTests(CollectorCase):
    METRICS = ["bandwidth", "port_quality"]

    def test_2s_dual_sample_64bit_bandwidth_and_per_minute_error_rate(self):
        before = dict(snmp_check._PORT_COUNTER_CACHE)
        values = {**system(), **interfaces(["GE1/0/1"]), **counters(octets=2**40)}
        step = {HC_IN: 1_000_000, HC_OUT: 500_000, snmp_check.IF_IN_ERRORS_BASE: 3, snmp_check.IF_OUT_DISCARDS_BASE: 1}
        with Moving(values, step) as agent, mock.patch.object(snmp_check, "check") as check:
            item = self.collect(agent.port, metrics=self.METRICS, interval=0.5, settings={"snmp_port_error_threshold": 10})
        check.assert_not_called()
        self.assertEqual(snmp_check._PORT_COUNTER_CACHE, before)
        band = item["metrics_json"]["bandwidth"]
        self.assertEqual(band["state"], "ok")
        self.assertAlmostEqual(band["interval_s"], 0.5, delta=0.2)
        port = band["value"][0]
        self.assertEqual(port["port"], "GE1/0/1")
        self.assertAlmostEqual(port["in_mbps"], 8 / band["interval_s"], delta=3)
        self.assertAlmostEqual(port["in_mbps"], 2 * port["out_mbps"], delta=1)
        quality = item["metrics_json"]["port_quality"]
        self.assertAlmostEqual(quality["value"][0]["errors_per_min"], 3 * 60 / quality["interval_s"], delta=60)
        self.assertAlmostEqual(quality["value"][0]["discards_per_min"], 60 / quality["interval_s"], delta=20)
        self.assertEqual(quality["breached"], ["GE1/0/1"])
        self.assertEqual(item["conclusion"], "warning")
        self.assertIn(HC_IN, self.requested(agent))
        self.assertNotIn(snmp_check.IF_IN_OCTETS_BASE, self.requested(agent))

    def test_a_counter_that_goes_down_is_missing_and_not_zero(self):
        values = {**system(), **interfaces(["GE1/0/1"]), **counters(octets=5_000, errors=500)}
        with Moving(values, {HC_IN: -1_000, snmp_check.IF_IN_ERRORS_BASE: -100}) as agent:
            item = self.collect(agent.port, metrics=self.METRICS)
        for name in self.METRICS:
            self.assertEqual((item["metrics_json"][name]["state"], item["metrics_json"][name]["value"]), ("missing", None), name)
        self.assertEqual(item["conclusion"], "data_incomplete")

    def test_a_table_that_was_cut_off_gives_no_rate(self):
        many = {name: value for index in range(1, 521) for name, value in counters(index=index).items()}
        with SnmpAgent({**system(), **interfaces(["GE1/0/1"]), **many}) as agent:
            item = self.collect(agent.port, metrics=self.METRICS)
        self.assertEqual({item["metrics_json"][name]["state"] for name in self.METRICS}, {"missing"})

    def test_v1_has_no_64_bit_counters(self):
        # Like a real agent: a v1 message cannot carry a Counter64, so it has no such column.
        values = {**system(), **interfaces(["GE1/0/1"]), **{n: v for n, v in counters().items() if not n.startswith((HC_IN, HC_OUT))}}
        with SnmpAgent(values) as agent:
            item = self.collect(agent.port, metrics=self.METRICS, snmp_version="v1")
        self.assertEqual(item["metrics_json"]["bandwidth"]["state"], "unsupported")
        self.assertEqual(item["metrics_json"]["port_quality"]["state"], "ok")
        self.assertFalse([name for name in self.requested(agent) if name.startswith((HC_IN, HC_OUT))])
        self.assertEqual({kind for kind, _names in agent.recorded_pdus}, {"GET", "GETNEXT"})

    def test_the_pause_does_not_use_up_the_time_for_the_tables(self):
        with SnmpAgent({**system(), **interfaces(["GE1/0/1"]), **counters()}) as agent, \
                mock.patch.object(snmp_check, "_WALK_SECONDS", 0.4):
            item = self.collect(agent.port, metrics=self.METRICS, interval=0.8)
        self.assertEqual({item["metrics_json"][name]["state"] for name in self.METRICS}, {"ok"})


class RoleTests(CollectorCase):
    generic = system(descr="Some appliance", object_id="1.3.6.1.4.1.99999.1.1")

    def test_other_role_with_no_applicable_metrics_is_data_incomplete_not_normal(self):
        with SnmpAgent(self.generic) as agent:
            item = self.collect(agent.port, device_role="other", metrics=["identity", "uptime", "resources", "critical_ports", "hardware"])
        self.assertEqual((item["collection_status"], item["conclusion"]), ("valid", "data_incomplete"))
        self.assertIn("请核对设备角色或模板", item["error_msg"])
        self.assertEqual({item["metrics_json"][name]["state"] for name in ("cpu", "mem", "disk", "critical_ports", "hardware")}, {"unsupported"})

    def test_a_plan_that_only_asks_who_it_is_can_be_normal(self):
        with SnmpAgent(self.generic) as agent:
            item = self.collect(agent.port, device_role="other", metrics=["identity", "uptime"])
        self.assertEqual(item["conclusion"], "normal")
        self.assertEqual(item["uptime_ticks"], 360_000)

    def test_a_template_opens_what_it_covers_for_other_devices(self):
        with SnmpAgent({**system(), f"{CPU}.1": integer(20), f"{FAN}.1": integer(1)}) as agent:
            item = self.collect(agent.port, device_role="other", metrics=["resources", "critical_ports", "hardware"])
        metrics = item["metrics_json"]
        self.assertEqual((metrics["cpu"]["value"], metrics["hardware"]["state"], metrics["critical_ports"]["state"]), (20.0, "ok", "unsupported"))
        self.assertEqual(item["conclusion"], "normal")

    def test_a_server_has_resources_and_no_ports(self):
        storage = {}
        for index, (kind, size, used, name) in enumerate((
                (snmp_check.HR_STORAGE_RAM_TYPE, 1000, 500, "RAM"), (snmp_check.HR_STORAGE_FIXED_DISK_TYPE, 2000, 1900, "/"),
                (snmp_check.HR_STORAGE_FIXED_DISK_TYPE, 2000, 100, "/data")), 1):
            storage |= {f"{snmp_check.HR_STORAGE_TYPE_BASE}.{index}": oid(kind), f"{snmp_check.HR_STORAGE_DESCR_BASE}.{index}": text(name),
                        f"{snmp_check.HR_STORAGE_UNITS_BASE}.{index}": integer(1024**2), f"{snmp_check.HR_STORAGE_SIZE_BASE}.{index}": integer(size),
                        f"{snmp_check.HR_STORAGE_USED_BASE}.{index}": integer(used)}
        values = {**system(descr="Linux web01 5.4.0", object_id="1.3.6.1.4.1.8072.3.2.10"), **storage,
                  f"{snmp_check.HR_PROCESSOR_LOAD_BASE}.1": integer(10), f"{snmp_check.HR_PROCESSOR_LOAD_BASE}.2": integer(30)}
        with SnmpAgent(values) as agent:
            item = self.collect(agent.port, device_role="server", metrics=ALL)
        metrics = item["metrics_json"]
        self.assertEqual([metrics[name]["value"] for name in ("cpu", "mem", "disk")], [20.0, 50.0, 95.0])
        self.assertEqual({metrics[name]["state"] for name in ("critical_ports", "optical_ddm", "bandwidth", "port_quality")}, {"unsupported"})
        self.assertEqual(item["conclusion"], "warning")  # the disk
        self.assertIn("disk_high", item["tags_json"])

    def test_thresholds_faults_and_light(self):
        values = {**system(), f"{CPU}.1": integer(92), f"{MEM}.1": integer(40), f"{TEMP}.1": integer(45),
                  f"{FAN}.1": integer(1), f"{PSU}.1": integer(1), f"{RX}.1": integer(-1850), f"{RX}.2": integer(-500)}
        metrics = ["resources", "temperature", "hardware", "optical_ddm"]
        with SnmpAgent(values) as agent:
            default = self.collect(agent.port, metrics=metrics)
            strict = self.collect(agent.port, metrics=metrics, settings={"snmp_cpu_threshold": 95, "snmp_ddm_low_rx_dbm": -18})
        self.assertEqual((default["conclusion"], default["tags_json"]), ("warning", ["cpu_high"]))
        self.assertEqual(default["metrics_json"]["optical_ddm"]["low_ports"], [])
        self.assertEqual((strict["conclusion"], strict["tags_json"]), ("warning", ["low_optical_power"]))
        self.assertEqual([port["rx_dbm"] for port in strict["metrics_json"]["optical_ddm"]["low_ports"]], [-18.5])
        with SnmpAgent({**values, f"{FAN}.2": integer(2)}) as agent:
            broken = self.collect(agent.port, metrics=metrics)
        self.assertEqual(broken["conclusion"], "abnormal")
        self.assertIn("hardware_fault", broken["tags_json"])

    def test_model_and_version_without_the_raw_description(self):
        with SnmpAgent(system()) as agent:
            item = self.collect(agent.port, metrics=["identity"])
        who = item["metrics_json"]["identity"]
        self.assertEqual((who["value"], who["model"], who["version"]), ("SW-CORE", "S5735", "V200R019C10SPC500"))
        self.assertNotIn("Versatile Routing Platform", json.dumps(item, ensure_ascii=False))


class FailureTests(CollectorCase):
    def test_per_device_hard_timeout_45s_and_v2c_timeout_copy(self):
        self.assertEqual(collector.DEVICE_LIMIT_SECONDS, 45.0)
        with SnmpAgent(system(), answers=0) as agent:
            silent = self.collect(agent.port)
        self.assertEqual((silent["collection_status"], silent["error_kind"], silent["conclusion"]), ("failed", "timeout", ""))
        self.assertIn("超时（也可能是团体字错误）", silent["error_msg"])
        self.assertEqual((silent["metrics_json"], silent["uptime_ticks"]), ({}, None))

        begin = time.monotonic()
        with SnmpAgent(system(), answers=0) as agent, mock.patch.object(collector, "DEVICE_LIMIT_SECONDS", 0.3), \
                mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 20):
            slow = self.collect(agent.port)
        self.assertLess(time.monotonic() - begin, 5)
        self.assertEqual((slow["collection_status"], slow["error_kind"]), ("failed", "timeout"))
        self.assertFalse(self.monitor.leased)

    def test_the_cutoff_of_the_batch_is_not_a_fault_of_the_device(self):
        with SnmpAgent(system(), answers=0) as agent, mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 20):
            cut = self.collect(agent.port, seconds=0.3)
            late = self.collect(agent.port, seconds=-1)
        self.assertEqual([i["collection_status"] for i in (cut, late)], ["cutoff_incomplete", "cutoff_incomplete"])

    def test_v3_wrong_key_is_auth_failed(self):
        account = {"snmp_version": "v3", "snmp_v3_user": "reader", "snmp_v3_auth_proto": "SHA", "snmp_v3_priv_proto": "AES",
                   "snmp_v3_priv_key": "priv-secret-1"}
        with MockSnmpV3Agent("reader", "auth-secret-1", "priv-secret-1", system()) as agent, \
                mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 2):
            good = self.collect(agent.port, metrics=["identity"], snmp_v3_auth_key="auth-secret-1", **account)
            bad = self.collect(agent.port, metrics=["identity"], snmp_v3_auth_key="wrong-secret-1", **account)
        self.assertEqual(good["collection_status"], "valid")
        self.assertEqual((bad["collection_status"], bad["error_kind"]), ("failed", "auth_failed"))
        self.assertNotIn("团体字", bad["error_msg"])
        self.assertNotIn("wrong-secret-1", json.dumps(bad, ensure_ascii=False))

    def test_a_device_that_falls_silent_keeps_what_it_said_and_is_not_normal(self):
        with SnmpAgent({**system(), f"{CPU}.1": integer(20)}, answers=4) as agent:
            item = self.collect(agent.port, metrics=["identity", "uptime", "resources"])
        self.assertEqual((item["collection_status"], item["conclusion"]), ("valid", "data_incomplete"))
        self.assertEqual(item["metrics_json"]["cpu"], {**item["metrics_json"]["cpu"], "state": "missing", "value": None})
        self.assertIn("missing_metrics", item["tags_json"])

    def test_a_result_from_before_a_pause_or_change_does_not_count(self):
        with SnmpAgent(system()) as agent:
            before = self.collect(agent.port, ticket=Ticket(False))
            self.assertEqual(agent.requests, 0)
            after = self.collect(agent.port, ticket=Ticket(True, True, False))
        for item in (before, after):
            self.assertEqual((item["collection_status"], item["error_kind"], item["metrics_json"]), ("cutoff_incomplete", "superseded", {}))

    def test_a_running_collection_ends_soon_after_its_ticket(self):
        begin = time.monotonic()
        with SnmpAgent(system(), answers=0) as agent, mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 20):
            item = self.collect(agent.port, ticket=Ticket(True, True, True, False))
        self.assertLess(time.monotonic() - begin, 5)
        self.assertEqual(item["collection_status"], "cutoff_incomplete")

    def test_a_device_that_is_not_lent_is_not_asked(self):
        self.monitor.gives = False
        with SnmpAgent(system()) as agent:
            item = self.collect(agent.port)
        self.assertEqual((item["collection_status"], item["error_kind"], agent.requests), ("cutoff_incomplete", "busy", 0))
        self.assertLessEqual(self.monitor.asked[0], 30)

    def test_the_device_is_lent_while_it_is_asked(self):
        seen = []
        real = collector.get_one_detailed

        async def get(*arguments):
            seen.append(self.monitor.leased)
            return await real(*arguments)

        with SnmpAgent(system()) as agent, mock.patch.object(collector, "get_one_detailed", get):
            self.collect(agent.port, metrics=["identity"])
        self.assertEqual(set(seen), {True})

    def test_the_item_is_a_row_of_the_table_and_holds_no_secret(self):
        with SnmpAgent(system()) as agent:
            item = self.collect(agent.port)
        self.assertEqual(set(item), {
            "target_ref", "asset_id", "target_key", "target_name", "display_name", "target_group", "target_addr", "device_role",
            "collection_status", "conclusion", "tags_json", "in_maintenance", "started_at", "finished_at", "latency_ms", "uptime_ticks",
            "error_kind", "error_msg", "metrics_json", "diff_json"})
        self.assertEqual((item["target_ref"], item["asset_id"], item["target_group"]), ("chk1", "as1", "机房"))
        self.assertNotIn(SECRET, json.dumps(item, ensure_ascii=False))
        for metric in item["metrics_json"].values():
            self.assertIn(metric["state"], ("ok", "unsupported", "missing"))
            self.assertIn("value", metric)


if __name__ == "__main__":
    unittest.main()
