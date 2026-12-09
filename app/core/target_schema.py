"""Target data model shared by the desktop UI and the web API (no tkinter imports)."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from app.core.desktop_alert import as_bool

DEVICE_ROLE_LABELS = {"switch": "交换机", "server": "服务器", "other": "其他"}
DEVICE_ROLE_VALUES = {label: value for value, label in DEVICE_ROLE_LABELS.items()}
LOG_LEVEL_LABELS = {"DEBUG": "调试", "INFO": "信息", "WARNING": "警告", "ERROR": "错误"}
LOG_LEVEL_VALUES = {label: value for value, label in LOG_LEVEL_LABELS.items()}
STARTUP_VIEW_LABELS = {"wall": "监控大屏", "workbench": "个人运维工作台"}
STARTUP_VIEW_VALUES = {label: value for value, label in STARTUP_VIEW_LABELS.items()}
SUPPORTED_CHECK_TYPES = ("ping", "tcp", "http", "snmp")
DEFAULT_GROUP = "默认"


def extract_host(address: str) -> str:
    """Extract a bare hostname or IP from a URL, host:port, or [IPv6]:port."""
    text = str(address or "").strip()
    if not text:
        return ""
    if "://" in text:
        parsed = urlparse(text)
        return parsed.hostname or text
    if text.startswith("[") and "]" in text:
        return text[1 : text.index("]")]
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            return host.strip()
    return text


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
