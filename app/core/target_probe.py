"""One-shot connectivity probe for a target draft ("测试连接" before saving)."""
from __future__ import annotations

import re
from typing import Any

from app.core import http_check, ping_check, snmp_check, tcp_check
from app.core.desktop_alert import as_bool
from app.core.result_kinds import INTERNAL, make_result


def probe_target_once(target: dict[str, Any], settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one immediate connectivity test for a target definition."""
    cfg = settings or {}
    check_type = str(target.get("check_type", "ping")).lower()
    address = str(target.get("address", "")).strip()
    if not address:
        return make_result(INTERNAL, error_msg="请先填写目标地址", detail="")
    if check_type == "ping":
        return ping_check.check(
            address,
            count=max(1, min(3, int(cfg.get("ping_count", 1)))),
            timeout_ms=int(cfg.get("ping_timeout_ms", 2000)),
        )
    if check_type == "tcp":
        return tcp_check.check(address)
    if check_type == "http":
        return http_check.check(
            address,
            timeout_seconds=float(target.get("http_timeout_seconds", 5)),
            expected_text=str(target.get("http_expected_text", "")),
            verify_tls=as_bool(target.get("http_verify_tls", True)),
        )
    if check_type == "snmp":
        return snmp_check.check(
            address,
            port=int(target.get("snmp_port", 161)),
            version=str(target.get("snmp_version", "v2c")),
            community=str(target.get("snmp_community", "public")),
            device_role=str(target.get("device_role", "other")),
            v3_user=str(target.get("snmp_v3_user", "")),
            v3_auth_proto=str(target.get("snmp_v3_auth_proto", "SHA")),
            v3_auth_key=str(target.get("snmp_v3_auth_key", "")),
            v3_priv_proto=str(target.get("snmp_v3_priv_proto", "AES")),
            v3_priv_key=str(target.get("snmp_v3_priv_key", "")),
            critical_ports=target.get("snmp_critical_ports", ""),
        )
    return make_result(INTERNAL, error_msg=f"不支持的检测类型：{check_type}", detail="")


def extract_snmp_sys_name(detail: str) -> str:
    match = re.search(r"设备名：([^，,]+)", str(detail or ""))
    return match.group(1).strip() if match else ""
