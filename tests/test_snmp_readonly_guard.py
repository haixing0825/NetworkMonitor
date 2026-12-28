"""S0: what may be read, on whose word, and what must never be shown (Task 2)."""
from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app.core import snmp_profiles
from app.core.snmp_inspection import readonly_guard as guard
from app.core.snmp_profiles import (
    load_custom_profiles,
    normalize_oid_profile,
    save_custom_profiles,
    set_custom_profiles,
)
from app.utils.config import export_config_bundle

CPU = "1.3.6.1.4.1.2011.5.25.31.1.1.1.1.5"


def template(**changes):
    return {"id": "mine", "label": "自定义", "enterprise_prefixes": ["1.3.6.1.4.1.2011.2.23"], "keywords": ["vrp"],
            "cpu_oids": [CPU], **changes}


def target(**changes):
    return {"name": "核心", "address": "192.0.2.1", "check_type": "snmp", "snmp_port": 161, "snmp_version": "v2c",
            "snmp_community": "s3cret", "device_role": "switch", **changes}


def confirm(device, key, profiles=()):
    return {"target_ref": "c1", "device_role": device["device_role"],
            "credential_fingerprint": guard.compute_credential_fingerprint(device, key),
            "approved_custom_profiles_json": guard.snapshot_approved_custom_profiles(list(profiles))}


class KeyAndFingerprintTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / "config"
        self.path = self.config / ".snmp_ro_hmac.key"

    def status(self, device, confirmation, key, profiles=()):
        return guard.evaluate_readonly_status(device, confirmation, hmac_key=key, current_custom_profiles=list(profiles))

    def test_the_key_is_private_and_stays_the_same(self):
        key = guard.load_or_create_hmac_key(self.config)
        self.assertEqual(len(key), 32)
        self.assertEqual(guard.load_or_create_hmac_key(self.config), key)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_hmac_key_rotation_or_missing_invalidates_confirmation(self):
        key = guard.load_or_create_hmac_key(self.config)
        confirmation = confirm(target(), key)
        self.assertEqual(self.status(target(), confirmation, key)["status"], "confirmed")
        for label, change in (("missing", self.path.unlink), ("replaced", lambda: self.path.write_bytes(os.urandom(32))),
                              ("damaged", lambda: self.path.write_text("短", encoding="utf-8"))):
            with self.subTest(label):
                change()
                other = guard.load_or_create_hmac_key(self.config)
                self.assertEqual((len(other), other == key), (32, False))
                self.assertEqual(guard.load_or_create_hmac_key(self.config), other)
                result = self.status(target(), confirmation, other)
                self.assertEqual(result["status"], "invalidated")
                self.assertTrue(result["reason"])

    def test_a_key_that_cannot_be_stored_confirms_nothing_and_does_not_crash(self):
        with mock.patch.object(guard, "write_private_file", side_effect=OSError("disk full")), \
                self.assertLogs("network_monitor.snmp_inspection", "WARNING"):
            self.assertEqual(len(guard.load_or_create_hmac_key(self.config)), 32)

    def test_every_credential_field_and_the_role_invalidate(self):
        key = b"k" * 32
        device = target(snmp_version="v3", snmp_v3_user="u", snmp_v3_auth_proto="SHA", snmp_v3_auth_key="a" * 8,
                        snmp_v3_priv_proto="AES", snmp_v3_priv_key="p" * 8)
        confirmation = confirm(device, key)
        self.assertEqual(self.status(dict(device, name="改名"), confirmation, key)["status"], "confirmed")
        for field, value in (("address", "192.0.2.2"), ("snmp_port", 1161), ("snmp_version", "v2c"), ("snmp_community", "x"),
                             ("snmp_v3_user", "x"), ("snmp_v3_auth_proto", "MD5"), ("snmp_v3_auth_key", "x"),
                             ("snmp_v3_priv_proto", "DES"), ("snmp_v3_priv_key", "x"), ("device_role", "server")):
            with self.subTest(field):
                self.assertEqual(self.status({**device, field: value}, confirmation, key)["status"], "invalidated")

    def test_the_fingerprint_shows_nothing_and_fields_cannot_run_into_each_other(self):
        key = b"k" * 32
        shown = guard.compute_credential_fingerprint(target(), key)
        self.assertRegex(shown, r"\A[0-9a-f]{64}\Z")
        self.assertNotEqual(guard.compute_credential_fingerprint(target(snmp_v3_user="ab", snmp_v3_auth_key="c"), key),
                            guard.compute_credential_fingerprint(target(snmp_v3_user="a", snmp_v3_auth_key="bc"), key))
        self.assertEqual(guard.compute_credential_fingerprint(target(snmp_port="161"), key), shown)

    def test_unconfirmed_and_damaged_confirmations(self):
        self.assertEqual(self.status(target(), None, b"k" * 32)["status"], "unconfirmed")
        self.assertEqual(self.status(target(), {"credential_fingerprint": None}, b"k" * 32)["status"], "invalidated")

    def test_new_or_changed_templates_are_pointed_out(self):
        key = b"k" * 32
        profile = normalize_oid_profile(template())
        confirmation = confirm(target(), key, [profile])
        self.assertFalse(self.status(target(), confirmation, key, [profile])["custom_profiles_changed"])
        self.assertFalse(self.status(target(), confirmation, key, [])["custom_profiles_changed"])
        for changed in ({**profile, "mem_oids": (CPU + ".1",)}, {**profile, "id": "new"}):
            result = self.status(target(), confirmation, key, [profile, changed])
            self.assertEqual((result["status"], result["custom_profiles_changed"]), ("confirmed", True))
            self.assertIn("模板", result["reason"])

    def test_the_key_is_not_in_the_config_bundle(self):
        guard.load_or_create_hmac_key(self.config)
        bundle = self.config / "bundle.zip"
        export_config_bundle(bundle, [target()], {})
        with zipfile.ZipFile(bundle) as archive:
            self.assertFalse([name for name in archive.namelist() if "hmac" in name])


class TemplateGateTests(unittest.TestCase):
    def test_two_phase_custom_profile_gate_blocks_unapproved_template(self):
        profile = normalize_oid_profile(template())
        confirmation = confirm(target(), b"k" * 32, [profile])
        self.assertEqual(guard.verify_matched_profile_approved(profile, confirmation), (True, ""))
        for changed in ({"id": "new"}, {"cpu_oids": (CPU + ".1",)}, {"psu_status_oids": (CPU + ".2",)},
                        {"keywords": ("other",)}, {"enterprise_prefixes": ("1.3.6.1.4.1.9.",)}):
            with self.subTest(changed=changed):
                allowed, reason = guard.verify_matched_profile_approved({**profile, **changed}, confirmation)
                self.assertFalse(allowed)
                self.assertIn("未批准", reason)

    def test_the_gate_fails_closed(self):
        profile = normalize_oid_profile(template())
        for confirmation in (None, {}, {"approved_custom_profiles_json": "{damaged"}, {"approved_custom_profiles_json": ["mine"]}):
            with self.subTest(confirmation=confirmation):
                self.assertFalse(guard.verify_matched_profile_approved(profile, confirmation)[0])

    def test_stored_text_works_like_the_decoded_snapshot(self):
        profile = normalize_oid_profile(template())
        text = json.dumps(guard.snapshot_approved_custom_profiles([profile]))
        self.assertTrue(guard.verify_matched_profile_approved(profile, {"approved_custom_profiles_json": text})[0])

    def test_built_in_templates_need_no_approval(self):
        for profile in (*snmp_profiles.VENDOR_PROFILES, snmp_profiles.GENERIC_PROFILE):
            self.assertTrue(guard.verify_matched_profile_approved(profile, {})[0])

    def test_the_digest_does_not_depend_on_order_or_form(self):
        first = template(cpu_oids=[CPU, CPU + ".1"], keywords=["VRP", "x"])
        second = template(cpu_oids=f".{CPU}.1, {CPU}", keywords="x,vrp", label="另一个名称")
        self.assertEqual(guard.compute_custom_profile_digest(first), guard.compute_custom_profile_digest(second))
        self.assertEqual(guard.compute_custom_profile_digest(first),
                         guard.compute_custom_profile_digest(normalize_oid_profile(first)))


class WhitelistTests(unittest.TestCase):
    def test_validate_custom_profile_rejects_unknown_fields_and_illegal_oids(self):
        guard.validate_custom_profile_raw(template(cpu_oids=["1.3.6.1.2.1.25.3.3.1.2", CPU, "." + CPU, "1.0.8802.1.1.2.1"]))
        for field in ("set_oids", "action", "script", "SET_OIDS", "absent_values"):
            with self.subTest(field), self.assertRaises(ValueError):
                guard.validate_custom_profile_raw(template(**{field: []}))
        for oid in ("1.3.6.1", "1.3.6.1.4.1.9", "1.3.6.1.4.1.9.1", "1.3.6.1.4.1.2011.2.23", "1.3.6.1.4.1.2011.2.23.",
                    "not an oid", CPU + ".x", CPU + ".-1", CPU + ";1", ".." + CPU, CPU + ".", "1.3.6.1.6.3.15.1.1.1.0",
                    "1.3.6.1.2.10.1", "1.3.6.1.2.1", "１.3.6.1.2.1.1.1", CPU + ".4294967296", CPU + ".1" * 20):
            for field in ("cpu_oids", "ddm_tx_oids"):
                for value in (oid, [oid], [CPU, oid]):
                    with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                        guard.validate_custom_profile_raw(template(**{field: value}))

    def test_an_oid_above_the_prefix_reads_even_more_than_the_prefix(self):
        with self.assertRaises(ValueError):
            guard.validate_custom_profile_raw(template(enterprise_prefixes=["1.3.6.1.4.1.2011.5.25.31.9"],
                                                       cpu_oids=["1.3.6.1.4.1.2011.5.25"]))

    def test_the_number_of_oids_is_limited_over_all_lists(self):
        oids = [f"{CPU}.{number}" for number in range(64)]
        guard.validate_custom_profile_raw(template(cpu_oids=oids[:32], mem_oids=oids[32:]))
        with self.assertRaises(ValueError):
            guard.validate_custom_profile_raw(template(cpu_oids=oids[:32], mem_oids=[*oids[32:], CPU + ".99"]))

    def test_values_of_the_wrong_kind(self):
        for raw in (None, [], "x", template(cpu_oids={"a": 1}), template(cpu_oids=[[CPU]]), template(cpu_oids=[1.3]),
                    template(enterprise_prefixes=["1.3.x"])):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                guard.validate_custom_profile_raw(raw)

    def test_plan_fields(self):
        plan = {"name": "早班", "enabled": True, "schedule_times": ["08:00"], "scope_type": "all", "scope_refs": [],
                "metrics": ["uptime"], "report_mode": "summary", "max_segments_per_batch": 6, "channels": ["wechat"],
                "hide_address": True, "send_when_all_normal": True, "cutoff_minutes": 5, "catchup_enabled": True,
                "catchup_window_minutes": 60, "retention_days": 30}
        guard.validate_inspection_plan_raw(plan)
        for field in ("set_oids", "write", "effective_from", "schedule_times_json"):
            with self.subTest(field), self.assertRaises(ValueError):
                guard.validate_inspection_plan_raw({**plan, field: "x"})
        with self.assertRaises(ValueError):
            guard.validate_inspection_plan_raw([plan])


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(set_custom_profiles, [])
        self.path = Path(folder.name) / "custom_oid_profiles.json"

    def test_load_custom_profiles_rejects_tampered_file_entry(self):
        good = template()
        self.path.write_text(json.dumps([
            template(id="unknown", set_oids=[CPU]), good, template(id="outside", cpu_oids=["1.3.6.1.6.3.1"])]), encoding="utf-8")
        with self.assertLogs("network_monitor.snmp_inspection", "WARNING") as logs:
            loaded = load_custom_profiles(self.path)
        self.assertEqual([profile["id"] for profile in loaded], ["mine"])
        self.assertEqual(len(logs.output), 2)

    def test_save_refuses_and_leaves_the_file_and_the_registry_alone(self):
        save_custom_profiles(self.path, [template()])
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            save_custom_profiles(self.path, [template(), template(id="b", cpu_oids=["1.3.6.1"])])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([profile["id"] for profile in snmp_profiles.get_custom_profiles()], ["mine"])
        self.assertEqual(len(save_custom_profiles(self.path, load_custom_profiles(self.path))), 1)

    def bundle(self, **members) -> io.BytesIO:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            for name, value in {"targets": [], "settings": {}, **members}.items():
                archive.writestr(f"{name}.json", value if isinstance(value, str) else json.dumps(value))
        data.seek(0)
        return data

    def test_bundle_members_are_checked(self):
        guard.validate_config_bundle(self.bundle())
        guard.validate_config_bundle(self.bundle(custom_oid_profiles=[template()], snmp_inspection_plans=[{"name": "早班"}]))
        for members in ({"custom_oid_profiles": [template(action="set")]}, {"custom_oid_profiles": {"a": 1}},
                        {"custom_oid_profiles": "{damaged"}, {"snmp_inspection_plans": [{"name": "早班", "write": 1}]}):
            with self.subTest(members=members), self.assertRaises(ValueError):
                guard.validate_config_bundle(self.bundle(**members))


class RedactionTests(unittest.TestCase):
    def test_redact_ip_addresses_preserves_timestamps_and_redacts_real_ips(self):
        hidden = "[地址已隐藏]"
        for text, expected in (
            ("核心10.0.0.1交换机", f"核心{hidden}交换机"), ("SW10.0.0.1", f"SW{hidden}"), ("host_10.0.0.1:161", f"host_{hidden}:161"),
            ("10.0.0.1/24，10.0.0.2。", f"{hidden}/24，{hidden}。"), ("到 192.168.001.010 超时.", f"到 {hidden} 超时."),
            ("10.0.0.1.", f"{hidden}."), ("[fe80::1]:161", f"[{hidden}]:161"), ("fe80::1%eth0 down", f"{hidden} down"),
            ("地址:2001:db8::1.", f"地址:{hidden}."), ("addr:2001:db8::1", f"addr:{hidden}"), ("::ffff:10.0.0.1", hidden),
            ("2001:0db8:0:0:0:0:0:1", hidden),
        ):
            with self.subTest(text):
                self.assertEqual(guard.redact_ip_addresses(text), expected)

    def test_what_is_no_address_stays(self):
        for text in ("08:00:05", "2026-12-28 08:00:05", "v4.2.0", "V200R019C10", "v4.2.0.1", "版本 4.2.0.1", "Version 7.1.0.45",
                     "1.3.6.1.2.1.1.1.0", "300.1.1.1", "aa:bb:cc:dd:ee:ff", "std::string", "a :: b", "GE1/0/2", "1.2.3", ""):
            with self.subTest(text):
                self.assertEqual(guard.redact_ip_addresses(text), text)
        self.assertEqual(guard.redact_ip_addresses(None), "")

    def test_a_vlan_is_no_version(self):
        self.assertEqual(guard.redact_ip_addresses("VLAN10.0.0.1 dev10.0.0.2"), "VLAN[地址已隐藏] dev[地址已隐藏]")

    def test_long_input_does_not_take_long(self):
        for text in ("1.2.3." * 20_000, "a:" * 60_000, "::" * 60_000, "1" * 120_000):
            guard.redact_ip_addresses(text)



class DamagedTargetTests(unittest.TestCase):
    def test_a_damaged_port_invalidates_and_does_not_crash(self):
        key = b"k" * 32
        good = {"address": "192.0.2.1", "snmp_community": "public"}
        confirmation = {"credential_fingerprint": guard.compute_credential_fingerprint(good, key), "device_role": "other"}
        for port in ("16x", [161], {}, float("inf"), "161 0"):
            status = guard.evaluate_readonly_status({**good, "snmp_port": port}, confirmation, hmac_key=key, current_custom_profiles=[])
            self.assertEqual(status["status"], "invalidated" if port else "confirmed", port)
        self.assertEqual(guard.compute_credential_fingerprint({**good, "snmp_port": "161"}, key), confirmation["credential_fingerprint"])


if __name__ == "__main__":
    unittest.main()
