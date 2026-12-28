"""SNMP ARP + MAC (BRIDGE-MIB / Q-BRIDGE-MIB) endpoint locator with uplink/Trunk filtering."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pysnmp.hlapi.asyncio import ContextData, UdpTransportTarget

from app.core.snmp_check import (
    IF_DESCR_BASE,
    IF_SPEED_BASE,
    _redact,
    _walk_column,
    build_snmp_auth,
    format_speed,
    new_engine,
    snmp_name,
)

# Standard RFC MIBs for L3 ARP & L2 MAC forwarding tables
ARP_PHYS_ADDR_BASE = "1.3.6.1.2.1.4.22.1.2"          # ipNetToMediaPhysAddress.<ifIndex>.<a.b.c.d>
DOT1D_BASE_PORT_IFINDEX = "1.3.6.1.2.1.17.1.4.1.2"   # dot1dBasePortIfIndex.<bridgePort>
DOT1D_TP_FDB_PORT_BASE = "1.3.6.1.2.1.17.4.3.1.2"    # dot1dTpFdbPort.<m1.m2.m3.m4.m5.m6>
DOT1Q_TP_FDB_PORT_BASE = "1.3.6.1.2.1.17.7.1.2.2.1.2"  # dot1qTpFdbPort.<vlan>.<m1.m2.m3.m4.m5.m6>

_MAX_TABLE_ROWS = 20_000  # devices behind one core switch, not ports

_TRUNK_NAME_RE = re.compile(
    r"(?:trunk|eth-trunk|port-channel|po\d+|bridge-aggregation|b-agg|bagg|aggregate|lag\d*|ae\d+)",
    re.IGNORECASE,
)
_UPLINK_PORT_NOTE_RE = re.compile(r"上联口[:：]\s*([^\s\-<>]+)")


def normalize_mac(raw: Any) -> str:
    """Normalize any MAC representation (colon, hyphen, Cisco dot, 0x hex, bytes) to AA:BB:CC:DD:EE:FF."""
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 6:
        return ":".join(f"{b:02X}" for b in raw)
    if hasattr(raw, "asOctets"):
        with contextlib.suppress(Exception):
            octets = bytes(raw.asOctets())
            if len(octets) == 6:
                return ":".join(f"{b:02X}" for b in octets)
    text = raw.prettyPrint() if hasattr(raw, "prettyPrint") else str(raw)
    text = str(text or "").strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    hex_only = re.sub(r"[^0-9a-fA-F]", "", text)
    if len(hex_only) != 12:
        return ""
    hex_upper = hex_only.upper()
    return ":".join(hex_upper[i : i + 2] for i in range(0, 12, 2))


def parse_locator_query(raw: str) -> tuple[str, str]:
    """Classify a user query as ('ip', ipv4_str) or ('mac', normalized_mac)."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("请输入要定位的终端 IP 或 MAC 地址。")
    with contextlib.suppress(ValueError):
        ip_obj = ipaddress.IPv4Address(text)
        return "ip", str(ip_obj)
    mac = normalize_mac(text)
    if mac:
        return "mac", mac
    raise ValueError("输入格式无法识别：请输入有效的 IPv4 地址（如 192.168.10.55）或 MAC 地址（如 AA:BB:CC:DD:EE:FF / aabb-ccdd-eeff）。")


def parse_arp_table(rows: list[tuple[tuple[int, ...], Any]]) -> list[dict[str, str]]:
    """Parse walked ipNetToMediaPhysAddress rows into [{ip, mac, if_index}]."""
    entries: list[dict[str, str]] = []
    for oid_tuple, val in rows:
        if len(oid_tuple) < 5:
            continue
        ip_str = ".".join(str(part) for part in oid_tuple[-4:])
        if_idx = str(oid_tuple[-5])
        mac = normalize_mac(val)
        if mac:
            entries.append({"ip": ip_str, "mac": mac, "if_index": if_idx})
    return entries


def parse_fdb_entries(
    dot1d_rows: list[tuple[tuple[int, ...], Any]],
    dot1q_rows: list[tuple[tuple[int, ...], Any]],
    bridge_to_ifindex: dict[int, int],
    if_descrs: dict[int, str],
    if_speeds: dict[int, int | None],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Combine Q-BRIDGE and BRIDGE FDB walks into structured MAC rows and per-port MAC counts."""
    by_mac_port: dict[tuple[str, str], dict[str, Any]] = {}

    def _add(mac_tuple: tuple[int, ...], bridge_port_raw: Any, vlan: str) -> None:
        if len(mac_tuple) != 6:
            return
        try:
            bridge_port = int(bridge_port_raw)
        except (ValueError, TypeError):
            return
        if bridge_port <= 0:
            return
        mac = ":".join(f"{b & 0xFF:02X}" for b in mac_tuple)
        if_idx = bridge_to_ifindex.get(bridge_port, bridge_port)
        port_name = if_descrs.get(if_idx, f"Port-{bridge_port}")
        speed_txt = format_speed(if_speeds.get(if_idx))
        key = (mac, port_name)
        existing = by_mac_port.get(key)
        if existing is None or (existing["vlan"] == "-" and vlan != "-"):
            by_mac_port[key] = {
                "mac": mac,
                "vlan": vlan,
                "bridge_port": bridge_port,
                "if_index": if_idx,
                "port_name": port_name,
                "speed": speed_txt,
            }

    # Prefer dot1q (includes VLAN ID) then fill gaps from dot1d.
    for oid_tuple, val in dot1q_rows:
        if len(oid_tuple) >= 7:
            vlan = str(oid_tuple[-7])
            _add(oid_tuple[-6:], val, vlan)
    for oid_tuple, val in dot1d_rows:
        if len(oid_tuple) >= 6:
            _add(oid_tuple[-6:], val, "-")

    entries = list(by_mac_port.values())
    port_counts = Counter(item["port_name"] for item in entries)
    return entries, dict(port_counts)


def _extract_uplink_port_hints(notes: str) -> set[str]:
    hints: set[str] = set()
    for match in _UPLINK_PORT_NOTE_RE.finditer(str(notes or "")):
        port = match.group(1).strip().lower()
        if port:
            hints.add(port)
    return hints


def rank_endpoint_matches(
    target_mac: str,
    switch_tables: list[dict[str, Any]],
    *,
    trunk_mac_threshold: int = 8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Match target_mac across switch FDB snapshots and separate access ports from uplink/Trunks."""
    wanted = normalize_mac(target_mac)
    threshold = max(2, int(trunk_mac_threshold or 8))
    access_matches: list[dict[str, Any]] = []
    uplink_matches: list[dict[str, Any]] = []

    for sw in switch_tables:
        sw_name = str(sw.get("switch_name") or "-")
        sw_addr = str(sw.get("switch_address") or "")
        location = str(sw.get("location") or "")
        uplink_hints = _extract_uplink_port_hints(str(sw.get("notes") or ""))
        port_counts: dict[str, int] = sw.get("port_mac_counts") or {}

        for entry in sw.get("fdb_entries", []):
            if normalize_mac(entry.get("mac")) != wanted:
                continue
            port_name = str(entry.get("port_name") or "-")
            learned = int(port_counts.get(port_name, 1))
            is_trunk_name = bool(_TRUNK_NAME_RE.search(port_name))
            is_lldp_uplink = port_name.lower() in uplink_hints
            is_uplink = learned >= threshold or is_trunk_name or is_lldp_uplink

            reason = "接入端口（精准命中）"
            if is_lldp_uplink:
                reason = f"LLDP 上联口（学习 {learned} MAC）"
            elif is_trunk_name:
                reason = f"Trunk/聚合口（学习 {learned} MAC）"
            elif learned >= threshold:
                reason = f"疑似上联口（学习 {learned} MAC ≥ {threshold}）"

            row = {
                "switch_name": sw_name,
                "switch_address": sw_addr,
                "port_name": port_name,
                "vlan": str(entry.get("vlan") or "-"),
                "speed": str(entry.get("speed") or "-"),
                "port_mac_count": learned,
                "location": location,
                "is_uplink": is_uplink,
                "classification": reason,
            }
            if is_uplink:
                uplink_matches.append(row)
            else:
                access_matches.append(row)

    access_matches.sort(key=lambda r: (r["port_mac_count"], r["switch_name"], r["port_name"]))
    uplink_matches.sort(key=lambda r: (r["port_mac_count"], r["switch_name"], r["port_name"]))
    return access_matches, uplink_matches


async def _query_switch_arp_async(target: dict[str, Any], timeout: float) -> list[dict[str, str]]:
    community = str(target.get("snmp_community", "public"))
    v3_auth = str(target.get("snmp_v3_auth_key", ""))
    v3_priv = str(target.get("snmp_v3_priv_key", ""))
    engine = new_engine()
    try:
        auth = build_snmp_auth(
            version=str(target.get("snmp_version", "v2c")),
            community=community,
            v3_user=str(target.get("snmp_v3_user", "")),
            v3_auth_proto=str(target.get("snmp_v3_auth_proto", "SHA")),
            v3_auth_key=v3_auth,
            v3_priv_proto=str(target.get("snmp_v3_priv_proto", "AES")),
            v3_priv_key=v3_priv,
        )
        transport = UdpTransportTarget((str(target["address"]).strip(), int(target.get("snmp_port", 161))), timeout=timeout, retries=0)
        context = ContextData()
        rows = await _walk_column(engine, auth, transport, context, ARP_PHYS_ADDR_BASE, max_rows=_MAX_TABLE_ROWS)
        return parse_arp_table(rows)
    except Exception:
        return []
    finally:
        engine.closeDispatcher()


async def _query_switch_fdb_async(target: dict[str, Any], timeout: float) -> dict[str, Any]:
    community = str(target.get("snmp_community", "public"))
    v3_auth = str(target.get("snmp_v3_auth_key", ""))
    v3_priv = str(target.get("snmp_v3_priv_key", ""))
    engine = new_engine()
    try:
        auth = build_snmp_auth(
            version=str(target.get("snmp_version", "v2c")),
            community=community,
            v3_user=str(target.get("snmp_v3_user", "")),
            v3_auth_proto=str(target.get("snmp_v3_auth_proto", "SHA")),
            v3_auth_key=v3_auth,
            v3_priv_proto=str(target.get("snmp_v3_priv_proto", "AES")),
            v3_priv_key=v3_priv,
        )
        transport = UdpTransportTarget((str(target["address"]).strip(), int(target.get("snmp_port", 161))), timeout=timeout, retries=0)
        context = ContextData()
        dot1q_rows = await _walk_column(engine, auth, transport, context, DOT1Q_TP_FDB_PORT_BASE, max_rows=_MAX_TABLE_ROWS)
        dot1d_rows = await _walk_column(engine, auth, transport, context, DOT1D_TP_FDB_PORT_BASE, max_rows=_MAX_TABLE_ROWS)
        if not dot1q_rows and not dot1d_rows:
            return {"switch_name": target.get("name", ""), "switch_address": target.get("address", ""), "fdb_entries": [], "port_mac_counts": {}}
        b2i_rows = await _walk_column(engine, auth, transport, context, DOT1D_BASE_PORT_IFINDEX)
        bridge_to_if: dict[int, int] = {}
        for oid_tuple, val in b2i_rows:
            with contextlib.suppress(ValueError, TypeError):
                bridge_to_if[oid_tuple[-1]] = int(val)
        if_descrs = {oid[-1]: snmp_name(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_DESCR_BASE)}
        if_speeds: dict[int, int | None] = {}
        for oid, val in await _walk_column(engine, auth, transport, context, IF_SPEED_BASE):
            with contextlib.suppress(ValueError, TypeError):
                if_speeds[oid[-1]] = int(val)
        entries, counts = parse_fdb_entries(dot1d_rows, dot1q_rows, bridge_to_if, if_descrs, if_speeds)
        return {
            "switch_name": str(target.get("name") or ""),
            "switch_address": str(target.get("address") or ""),
            "location": str(target.get("location") or ""),
            "notes": str(target.get("notes") or ""),
            "fdb_entries": entries,
            "port_mac_counts": counts,
        }
    except Exception as error:
        return {
            "switch_name": str(target.get("name") or ""),
            "switch_address": str(target.get("address") or ""),
            "fdb_entries": [],
            "port_mac_counts": {},
            "error": _redact(str(error), community, v3_auth, v3_priv),
        }
    finally:
        engine.closeDispatcher()


def locate_endpoint(
    query: str,
    targets: list[dict[str, Any]],
    *,
    trunk_mac_threshold: int = 8,
    timeout: float = 2.0,
    max_workers: int = 12,
) -> dict[str, Any]:
    """Locate an endpoint IP or MAC across all managed SNMP switches/routers."""
    try:
        query_type, normalized = parse_locator_query(query)
    except ValueError as error:
        return {"ok": False, "error": str(error)}

    snmp_targets = [
        t for t in targets
        if str(t.get("check_type", "")).lower() == "snmp"
        and t.get("enabled", True)
        and str(t.get("address", "")).strip()
    ]
    if not snmp_targets:
        return {"ok": False, "error": "当前没有启用的 SNMP 监控目标，无法执行 ARP/MAC 定位。"}

    resolved_ip = normalized if query_type == "ip" else ""
    resolved_mac = normalized if query_type == "mac" else ""
    arp_sources: list[str] = []

    # Step 1: Resolve IP <-> MAC from L3 ARP tables across managed SNMP devices.
    def _arp_worker(target: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
        try:
            return str(target.get("name") or ""), asyncio.run(_query_switch_arp_async(target, timeout))
        except Exception:
            return str(target.get("name") or ""), []

    with ThreadPoolExecutor(max_workers=min(max_workers, len(snmp_targets)), thread_name_prefix="arp-scan") as pool:
        for dev_name, arp_rows in pool.map(_arp_worker, snmp_targets):
            for entry in arp_rows:
                if query_type == "ip" and entry["ip"] == resolved_ip:
                    if not resolved_mac:
                        resolved_mac = entry["mac"]
                    if dev_name and dev_name not in arp_sources:
                        arp_sources.append(dev_name)
                elif query_type == "mac" and entry["mac"] == resolved_mac:
                    if not resolved_ip:
                        resolved_ip = entry["ip"]
                    if dev_name and dev_name not in arp_sources:
                        arp_sources.append(dev_name)

    if not resolved_mac:
        return {
            "ok": True,
            "query_type": query_type,
            "ip": resolved_ip,
            "mac": "",
            "arp_sources": arp_sources,
            "access_matches": [],
            "uplink_matches": [],
            "scanned_switches": len(snmp_targets),
            "note": f"已扫描 {len(snmp_targets)} 台 SNMP 设备的 ARP 表，未查到 IP {resolved_ip} 对应的 MAC 地址（请确认终端在线且三层网关已纳管）。",
        }

    # Step 2: Query L2 FDB MAC tables across managed switches (or non-server SNMP devices).
    l2_targets = [t for t in snmp_targets if str(t.get("device_role", "other")).lower() != "server"] or snmp_targets

    def _fdb_worker(target: dict[str, Any]) -> dict[str, Any]:
        try:
            return asyncio.run(_query_switch_fdb_async(target, timeout))
        except Exception:
            return {"switch_name": str(target.get("name") or ""), "fdb_entries": [], "port_mac_counts": {}}

    with ThreadPoolExecutor(max_workers=min(max_workers, len(l2_targets)), thread_name_prefix="fdb-scan") as pool:
        switch_tables = list(pool.map(_fdb_worker, l2_targets))

    access_matches, uplink_matches = rank_endpoint_matches(
        resolved_mac, switch_tables, trunk_mac_threshold=trunk_mac_threshold,
    )
    return {
        "ok": True,
        "query_type": query_type,
        "ip": resolved_ip,
        "mac": resolved_mac,
        "arp_sources": arp_sources,
        "access_matches": access_matches,
        "uplink_matches": uplink_matches,
        "scanned_switches": len(l2_targets),
        "note": "",
    }
