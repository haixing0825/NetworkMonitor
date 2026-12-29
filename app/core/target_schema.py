"""Target data model used by the web API and batch import."""
from __future__ import annotations

from typing import Any

from app.core.desktop_alert import as_bool
from app.utils.address import AddressError, bare_host, check_new_address

DEVICE_ROLE_LABELS = {"switch": "交换机", "server": "服务器", "other": "其他"}
DEVICE_ROLE_VALUES = {label: value for value, label in DEVICE_ROLE_LABELS.items()}
LOG_LEVEL_LABELS = {"DEBUG": "调试", "INFO": "信息", "WARNING": "警告", "ERROR": "错误"}
LOG_LEVEL_VALUES = {label: value for value, label in LOG_LEVEL_LABELS.items()}
STARTUP_VIEW_LABELS = {"wall": "监控大屏", "workbench": "个人运维工作台"}
STARTUP_VIEW_VALUES = {label: value for value, label in STARTUP_VIEW_LABELS.items()}
SUPPORTED_CHECK_TYPES = ("ping", "tcp", "http", "snmp")
DEFAULT_GROUP = "默认"


def extract_host(address: str) -> str:
    """The bare hostname or IP of a URL, host:port, or [IPv6]:port; what cannot be read is returned as it is."""
    return bare_host(address)


def normalize_target(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a target dict with all optional fields populated with safe defaults."""
    target = dict(raw)
    target.setdefault("name", "")
    target.setdefault("address", "")
    target["check_type"] = str(target.get("check_type", "ping")).lower() or "ping"
    target.setdefault("device_role", "other")
    group = str(target.get("group") or "").strip()
    target["group"] = group or DEFAULT_GROUP
    target.setdefault("interval", 60)
    target["alert_enabled"] = as_bool(target.get("alert_enabled", True))
    target["enabled"] = as_bool(target.get("enabled", True))
    target["baseline"] = as_bool(target.get("baseline"), default=False)
    target.setdefault("snmp_port", 161)
    target.setdefault("snmp_version", "v2c")
    target.setdefault("snmp_community", "public")
    target.setdefault("snmp_v3_user", "")
    target.setdefault("snmp_v3_auth_proto", "SHA")
    target.setdefault("snmp_v3_auth_key", "")
    target.setdefault("snmp_v3_priv_proto", "AES")
    target.setdefault("snmp_v3_priv_key", "")
    target.setdefault("snmp_critical_ports", "")
    target.setdefault("http_expected_text", "")
    target.setdefault("http_timeout_seconds", 5)
    target["http_verify_tls"] = as_bool(target.get("http_verify_tls", True))
    target["notes"] = str(target.get("notes") or "").strip()
    target["parent"] = str(target.get("parent") or "").strip()
    target["asset_tag"] = str(target.get("asset_tag") or "").strip()
    target["location"] = str(target.get("location") or "").strip()
    target["owner"] = str(target.get("owner") or "").strip()
    target["warranty_until"] = str(target.get("warranty_until") or "").strip()
    target["ssh_credential_id"] = str(target.get("ssh_credential_id") or "").strip()
    target["ssh_vendor"] = str(target.get("ssh_vendor") or "auto").strip().lower() or "auto"
    return target


def expand_ip_range(address: str) -> list[tuple[str, str]]:
    """Expand '192.168.1.1-254' into (name, addr) pairs; passthrough otherwise."""
    if "-" in address:
        parts = address.rsplit(".", 1)
        if len(parts) == 2:
            prefix, last = parts
            if "-" in last:
                try:
                    start_s, end_s = last.split("-", 1)
                    start, end = int(start_s), int(end_s)
                    if 0 <= start <= end <= 255:
                        return [(f"{prefix}.{i}", f"{prefix}.{i}") for i in range(start, end + 1)]
                except ValueError:
                    pass
    return [(address, address)]


def parse_batch_targets(
    raw: str,
    existing_names: set[str],
    *,
    default_group: str = DEFAULT_GROUP,
    default_check_type: str = "ping",
    default_role: str = "other",
    default_snmp_community: str = "public",
    same_names: bool = False,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Parse multiline batch target input into (created, skipped_duplicates, errors).

    ``same_names``: leave it to the caller what to do with names that are there already; only a line
    that says the very same as an earlier one is skipped."""
    created: list[dict[str, Any]] = []
    skipped: list[str] = []
    errors: list[str] = []
    seen = set(existing_names)
    group = default_group.strip() or DEFAULT_GROUP
    fallback_type = default_check_type.lower() if default_check_type.lower() in SUPPORTED_CHECK_TYPES else "ping"
    community = default_snmp_community.strip() or "public"

    for line_no, raw_line in enumerate(raw.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            name, address, check_type = parts[0], parts[1], parts[2].lower() or fallback_type
            entries = [(name, address)]
        elif len(parts) == 2:
            name, address = parts[0], parts[1]
            check_type = fallback_type
            entries = [(name, address)]
        else:
            address = parts[0]
            check_type = fallback_type
            entries = expand_ip_range(address)

        if check_type not in SUPPORTED_CHECK_TYPES:
            # A comma in a password ends up here: then the "type" is a part of it.
            errors.append(f"第 {line_no} 行：不支持的检测类型" + (f" '{check_type}'" if "@" not in raw_line else ""))
            continue

        for entry_name, entry_addr in entries:
            if not entry_name or not entry_addr:
                errors.append(f"第 {line_no} 行：名称或地址为空")
                continue
            try:
                check_new_address(entry_addr)
            except AddressError as error:
                errors.append(f"第 {line_no} 行：{error}")
                continue
            line = (entry_name, entry_addr, check_type) if same_names else entry_name
            if line in seen:
                skipped.append(entry_name)
                continue
            created.append(
                normalize_target({
                    "name": entry_name,
                    "address": entry_addr,
                    "check_type": check_type,
                    "device_role": default_role,
                    "group": group,
                    "interval": 60,
                    "alert_enabled": True,
                    "enabled": True,
                    "snmp_port": 161,
                    "snmp_version": "v2c",
                    "snmp_community": community,
                    "http_expected_text": "",
                    "http_timeout_seconds": 5,
                    "http_verify_tls": True,
                })
            )
            seen.add(line)
    return created, skipped, errors


def _as_int(raw: Any, label: str) -> int:
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是数字。") from None


def validate_target(
    raw: dict[str, Any],
    *,
    existing_names: set[str] | frozenset[str] = frozenset(),
    require_name: bool = True,
    unchanged_address: str | None = None,
) -> dict[str, Any]:
    """Validate a target draft from the web UI and return it normalized.

    Applies the rules of the desktop target dialog, plus a host check so an
    address can never be read as a command-line option by ping/snmp tools.
    ``unchanged_address``: of a target that is there already; as long as it stays, an old
    address with a login can be saved. Raises ``ValueError`` with a user-facing Chinese
    message that does not repeat the address.
    """
    from app.core.assets import validate_warranty_date
    from app.utils.netutil import is_safe_host_argument

    value = dict(raw)
    value["name"] = str(value.get("name") or "").strip()
    value["address"] = str(value.get("address") or "").strip()
    value["check_type"] = str(value.get("check_type") or "ping").strip().lower()
    if require_name and not value["name"]:
        raise ValueError("名称不能为空。")
    if require_name and value["name"] in existing_names:
        raise ValueError("监控目标名称不能重复。")
    if not value["address"]:
        raise ValueError("目标地址不能为空。")
    if value["check_type"] not in SUPPORTED_CHECK_TYPES:
        raise ValueError(f"不支持的检测类型：{value['check_type']}")
    if value["address"] != str(unchanged_address or "").strip():
        check_new_address(value["address"])
    if not is_safe_host_argument(extract_host(value["address"])):
        raise ValueError("目标地址只能包含字母、数字、点、横线、下划线和冒号，且不能以横线开头。")
    value["interval"] = _as_int(value.get("interval", 60), "检测间隔")
    if value["interval"] < 1:
        raise ValueError("检测间隔必须至少为 1 秒。")
    if str(value.get("device_role") or "other") not in DEVICE_ROLE_LABELS:
        value["device_role"] = "other"
    if value["check_type"] == "snmp":
        value["snmp_port"] = _as_int(value.get("snmp_port", 161), "SNMP 端口")
        if not 1 <= value["snmp_port"] <= 65535:
            raise ValueError("SNMP 端口必须在 1-65535 范围内。")
        if str(value.get("snmp_version") or "v2c") == "v3":
            if not str(value.get("snmp_v3_user") or "").strip():
                raise ValueError("SNMPv3 用户名不能为空。")
        elif not str(value.get("snmp_community") or "public").strip():
            raise ValueError("SNMP Community 字符串不能为空。")
    if value["check_type"] == "http":
        try:
            timeout = float(value.get("http_timeout_seconds", 5))
        except (TypeError, ValueError):
            raise ValueError("HTTP 超时必须是数字。") from None
        if not 1 <= timeout <= 60:
            raise ValueError("HTTP 超时必须在 1-60 秒范围内。")
        value["http_timeout_seconds"] = timeout
    value["warranty_until"] = validate_warranty_date(value.get("warranty_until"))
    if str(value.get("parent") or "").strip() == value["name"] and value["name"]:
        raise ValueError("上游依赖设备不能是自身。")
    return normalize_target(value)
