"""What the SNMP inspection may read, on whose confirmation, and what it must not show (S0).

An administrator confirms for each device that its SNMP account can only read. The confirmation holds
for exactly the address, credentials and role it was given for, and for the custom OID templates that
existed at that time. It is tied to a key that never leaves this computer, so a database that was copied
elsewhere confirms nothing there.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import zipfile
from pathlib import Path
from typing import Any, BinaryIO

from app.utils.private_files import ensure_private_file_permissions, write_private_file

_logger = logging.getLogger("network_monitor.snmp_inspection")

HMAC_KEY_FILE = ".snmp_ro_hmac.key"  # not *.json: neither the upgrade backup nor the config bundle takes it
_KEY_BYTES = 32
_key_lock = threading.Lock()

MAX_PROFILE_OIDS = 64
OID_FIELDS = ("cpu_oids", "mem_oids", "temp_oids", "fan_status_oids", "psu_status_oids", "ddm_rx_oids", "ddm_tx_oids")
PROFILE_FIELDS = frozenset({
    "id", "label", "name", "category", "custom", "enterprise_prefixes", "keywords", "fan_ok_values", "psu_ok_values",
    "ddm_scale", *OID_FIELDS,
})
# What a client may say about a plan. ``effective_from`` and the time stamps are the server's own.
PLAN_FIELDS = frozenset({
    "name", "enabled", "schedule_times", "scope_type", "scope_refs", "metrics", "report_mode", "max_segments_per_batch",
    "channels", "hide_address", "send_when_all_normal", "cutoff_minutes", "catchup_enabled", "catchup_window_minutes",
    "retention_days",
})
_OID = re.compile(r"\.?[0-9]+(?:\.[0-9]+){3,31}")
_PREFIX = re.compile(r"\.?[0-9]+(?:\.[0-9]+)*\.?")
_STANDARD_ROOTS = ("1.3.6.1.2.1.", "1.0.8802.1.1.2.")
_ENTERPRISES = "1.3.6.1.4.1."
_MIN_ENTERPRISE_ARCS = 3  # <enterprise>.<sub1>.<sub2>

HIDDEN_ADDRESS = "[地址已隐藏]"


# --- the key and the confirmation ---------------------------------------------------------------------

def load_or_create_hmac_key(config_dir: Path) -> bytes:
    """The 32 random bytes of this computer. Load them once and keep them: where they can be neither
    read nor stored each call returns new ones, so that nothing counts as confirmed, and nothing crashes."""
    path = Path(config_dir) / HMAC_KEY_FILE
    with _key_lock:
        try:
            if path.exists():
                if not ensure_private_file_permissions(path):
                    _logger.warning("无法收紧或核验 SNMP 本机密钥文件权限，已使用临时密钥，此前的只读确认失效")
                    return secrets.token_bytes(_KEY_BYTES)
                key = _decode_key(path.read_bytes())
                if key is not None:
                    return key
                _logger.warning("SNMP 只读确认的本机密钥已损坏，已重新生成；此前的只读确认全部失效")
            key = secrets.token_bytes(_KEY_BYTES)
            write_private_file(path, key.hex())
            return key
        except OSError as error:
            _logger.warning("无法读写 SNMP 只读确认的本机密钥（%s），只读确认暂时无法生效", type(error).__name__)
            return secrets.token_bytes(_KEY_BYTES)


def _decode_key(raw: bytes) -> bytes | None:
    if len(raw) == _KEY_BYTES:
        return raw
    try:
        key = bytes.fromhex(raw.decode("ascii"))
    except ValueError:
        return None
    return key if len(key) == _KEY_BYTES else None


def compute_credential_fingerprint(target: dict[str, Any], hmac_key: bytes) -> str:
    """Of everything that decides which device is asked and as whom."""
    port = target.get("snmp_port") or 161
    try:
        port = int(port)
    except (TypeError, ValueError, OverflowError):
        port = repr(port)  # written into the file by hand: matches nothing that was confirmed
    fields = [
        str(target.get("address") or "").strip(),
        port,
        str(target.get("snmp_version") or "v2c"),
        str(target.get("snmp_community") or ""),
        str(target.get("snmp_v3_user") or ""),
        str(target.get("snmp_v3_auth_proto") or ""),
        str(target.get("snmp_v3_auth_key") or ""),
        str(target.get("snmp_v3_priv_proto") or ""),
        str(target.get("snmp_v3_priv_key") or ""),
    ]
    text = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return hmac.new(hmac_key, text.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def compute_custom_profile_digest(profile: dict[str, Any]) -> str:
    """Of what a template matches and what it reads; its name does not count. Raw and normalized
    templates have the same digest."""
    from app.core.snmp_profiles import (
        _parse_str_tuple,  # snmp_profiles imports this module
    )

    content = {
        "enterprise_prefixes": sorted(_parse_str_tuple(profile.get("enterprise_prefixes"), ensure_dot_prefix=True)),
        "keywords": sorted({word.lower() for word in _parse_str_tuple(profile.get("keywords"))}),
        "oids": sorted({oid for field in OID_FIELDS for oid in _parse_str_tuple(profile.get(field))}),
    }
    text = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def snapshot_approved_custom_profiles(profiles: list[dict[str, Any]]) -> dict[str, str]:
    """``approved_custom_profiles_json`` for a confirmation given now."""
    return {str(profile.get("id") or ""): compute_custom_profile_digest(profile) for profile in profiles}


def _approved(confirmation: dict[str, Any] | None) -> dict[str, Any]:
    stored = (confirmation or {}).get("approved_custom_profiles_json")
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            stored = None
    return stored if isinstance(stored, dict) else {}


def evaluate_readonly_status(
    target: dict[str, Any], confirmation: dict[str, Any] | None, *, hmac_key: bytes,
    current_custom_profiles: list[dict[str, Any]],
) -> dict[str, Any]:
    """``status`` is confirmed, unconfirmed or invalidated, and ``reason`` says why in words.

    ``custom_profiles_changed``: there are templates this confirmation does not cover. It still holds;
    a device that turns out to match one of them is skipped by ``verify_matched_profile_approved``.
    """
    def result(status: str, reason: str, changed: bool = False) -> dict[str, Any]:
        return {"status": status, "reason": reason, "custom_profiles_changed": changed}

    if not confirmation:
        return result("unconfirmed", "尚未确认该设备的 SNMP 账号为只读")
    stored = str(confirmation.get("credential_fingerprint") or "")
    if not hmac.compare_digest(stored.encode("utf-8"), compute_credential_fingerprint(target, hmac_key).encode("ascii")):
        return result("invalidated", "设备地址或 SNMP 凭据已变更，或本机密钥已更换，请重新确认只读授权")
    if str(confirmation.get("device_role") or "other") != str(target.get("device_role") or "other"):
        return result("invalidated", "设备角色已变更，请重新确认只读授权")
    approved = _approved(confirmation)
    if any(approved.get(profile_id) != digest
           for profile_id, digest in snapshot_approved_custom_profiles(current_custom_profiles).items()):
        return result("confirmed", "自定义 OID 模板有变更，需复核确认", changed=True)
    return result("confirmed", "")


def verify_matched_profile_approved(profile: dict[str, Any], confirmation: dict[str, Any] | None) -> tuple[bool, str]:
    """Whether the vendor OIDs of the matched template may be read: ask after the system group and before
    anything else is sent. Built-in templates always may."""
    if not profile.get("custom"):
        return True, ""
    if _approved(confirmation).get(str(profile.get("id") or "")) == compute_custom_profile_digest(profile):
        return True, ""
    return False, "只读授权已失效：命中未批准自定义模板"


# --- what may be asked for ----------------------------------------------------------------------------

def _refuse_unknown(raw: Any, allowed: frozenset[str], what: str) -> None:
    if not isinstance(raw, dict):
        raise ValueError(f"{what}格式无效。")
    if unknown := sorted(str(field)[:40] for field in raw if field not in allowed):
        raise ValueError(f"{what}包含不支持的字段：{', '.join(unknown[:5])}")


def _entries(raw: Any, field: str) -> list[str]:
    """Split like ``snmp_profiles._parse_str_tuple``, but without mending anything."""
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("\n", ",").split(",")
    if not isinstance(raw, (list, tuple)) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"模板字段 {field} 格式无效。")
    return [item.strip() for item in raw if item.strip()]


def _check_oid(text: str, prefixes: list[str]) -> None:
    shown = text[:80]
    if not _OID.fullmatch(text) or any(int(arc) >= 2**32 for arc in text.lstrip(".").split(".")):
        raise ValueError(f"OID 格式无效：{shown}")
    oid = text.lstrip(".")
    if oid.startswith(_ENTERPRISES):
        if len(oid[len(_ENTERPRISES):].split(".")) < _MIN_ENTERPRISE_ARCS:
            raise ValueError(f"OID 范围过大：{shown}（厂商私有 OID 在 1.3.6.1.4.1 下至少还需 3 级）")
    elif not oid.startswith(_STANDARD_ROOTS):
        raise ValueError(f"OID 不在允许的只读范围内：{shown}")
    if any(f"{prefix}.".startswith(f"{oid}.") for prefix in prefixes):
        raise ValueError(f"不能把企业 OID 前缀直接作为读取 OID：{shown}")


def validate_custom_profile_raw(raw: dict[str, Any]) -> None:
    """Call before ``normalize_oid_profile``, which drops what it does not know. Raises ValueError."""
    _refuse_unknown(raw, PROFILE_FIELDS, "OID 模板")
    prefixes = []
    for prefix in _entries(raw.get("enterprise_prefixes"), "enterprise_prefixes"):
        if not _PREFIX.fullmatch(prefix):
            raise ValueError(f"企业 OID 前缀格式无效：{prefix[:80]}")
        prefixes.append(prefix.strip("."))
    oids = [oid for field in OID_FIELDS for oid in _entries(raw.get(field), field)]
    if len(oids) > MAX_PROFILE_OIDS:
        raise ValueError(f"单个模板最多 {MAX_PROFILE_OIDS} 个 OID，当前 {len(oids)} 个。")
    for oid in oids:
        _check_oid(oid, prefixes)


def validate_inspection_plan_raw(raw: dict[str, Any]) -> None:
    """Refuses every field a client has no say in; the values are for whoever stores the plan."""
    _refuse_unknown(raw, PLAN_FIELDS, "巡检计划")


def validate_config_bundle(source: Path | BinaryIO, *, max_member_bytes: int | None = None) -> None:
    """Refuse a configuration bundle that brings a template or a plan which could not be saved here."""
    checks = {"custom_oid_profiles.json": validate_custom_profile_raw, "snmp_inspection_plans.json": validate_inspection_plan_raw}
    with zipfile.ZipFile(source) as archive:
        for name in checks.keys() & set(archive.namelist()):
            with archive.open(name) as member:
                data = member.read(-1 if max_member_bytes is None else max_member_bytes + 1)
            if max_member_bytes is not None and len(data) > max_member_bytes:
                raise ValueError(f"配置包中的 {name} 过大。")
            entries = json.loads(data.decode("utf-8"))
            if not isinstance(entries, list):
                raise ValueError(f"配置包中的 {name} 格式无效。")
            for entry in entries:
                checks[name](entry)


# --- what must not be shown ---------------------------------------------------------------------------

_IPV4 = re.compile(r"(?<![0-9])(?<![0-9]\.)[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?!\.?[0-9])")
_IPV6 = re.compile(r"(?:[0-9A-Fa-f]{1,4}:|::)[0-9A-Fa-f:.]{1,64}(?:%[0-9A-Za-z_.\-]{1,32})?(?![0-9A-Za-z:])")
# "v4.2.0.1", "版本 4.2.0.1": said to be a version. "VLAN10.0.0.1" is not.
_SAYS_VERSION = re.compile(r"(?:(?<![0-9A-Za-z])(?:v|ver|version|release)|版本|版本号|固件)[ .:：]{0,3}\Z", re.IGNORECASE)


def redact_ip_addresses(text: str) -> str:
    """Replace every IPv4 and IPv6 address; times, MAC addresses, OIDs and versions stay."""
    def ipv6(match: re.Match[str]) -> str:
        found = match.group()
        bare = found.rstrip(".:") if not found.endswith("::") else found
        try:
            ipaddress.IPv6Address(bare)
        except ValueError:
            return found
        return HIDDEN_ADDRESS + found[len(bare):]

    def ipv4(match: re.Match[str]) -> str:
        found = match.group()
        try:
            ipaddress.IPv4Address(".".join(str(int(part)) for part in found.split(".")))  # 010 is written, too
        except ValueError:
            return found
        before = match.string[max(0, match.start() - 12):match.start()]
        return found if _SAYS_VERSION.search(before) else HIDDEN_ADDRESS

    return _IPV4.sub(ipv4, _IPV6.sub(ipv6, str(text or "")))
