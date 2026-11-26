"""SNMP v1/v2c/v3 deep health checks, vendor OID templates, critical ports, and discovery."""
from __future__ import annotations

import asyncio
import contextlib
import platform
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pysnmp.hlapi.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    UsmUserData,
    getCmd,
    nextCmd,
    usmAesCfb128Protocol,
    usmDESPrivProtocol,
    usmHMACMD5AuthProtocol,
    usmHMACSHAAuthProtocol,
    usmNoAuthProtocol,
    usmNoPrivProtocol,
)
from pysnmp.proto.rfc1905 import EndOfMibView, NoSuchInstance, NoSuchObject

from app.core.snmp_profiles import match_vendor_profile

try:  # Optional SHA-256 protocol available in newer pysnmp builds.
    from pysnmp.hlapi.asyncio import usmHMAC192SHA256AuthProtocol as _SHA256_AUTH
except ImportError:  # pragma: no cover
    _SHA256_AUTH = usmHMACSHAAuthProtocol

SYS_DESCR_OID = "1.3.6.1.2.1.1.1.0"
SYS_OBJECT_ID_OID = "1.3.6.1.2.1.1.2.0"
SYS_UPTIME_OID = "1.3.6.1.2.1.1.3.0"
SYS_NAME_OID = "1.3.6.1.2.1.1.5.0"

IF_DESCR_BASE = "1.3.6.1.2.1.2.2.1.2"
IF_SPEED_BASE = "1.3.6.1.2.1.2.2.1.5"
IF_ADMIN_STATUS_BASE = "1.3.6.1.2.1.2.2.1.7"
IF_OPER_STATUS_BASE = "1.3.6.1.2.1.2.2.1.8"
IF_IN_OCTETS_BASE = "1.3.6.1.2.1.2.2.1.10"
IF_IN_ERRORS_BASE = "1.3.6.1.2.1.2.2.1.14"
IF_OUT_OCTETS_BASE = "1.3.6.1.2.1.2.2.1.16"
IF_OUT_ERRORS_BASE = "1.3.6.1.2.1.2.2.1.20"

HR_PROCESSOR_LOAD_BASE = "1.3.6.1.2.1.25.3.3.1.2"
HR_STORAGE_TYPE_BASE = "1.3.6.1.2.1.25.2.3.1.2"
HR_STORAGE_DESCR_BASE = "1.3.6.1.2.1.25.2.3.1.3"
HR_STORAGE_UNITS_BASE = "1.3.6.1.2.1.25.2.3.1.4"
HR_STORAGE_SIZE_BASE = "1.3.6.1.2.1.25.2.3.1.5"
HR_STORAGE_USED_BASE = "1.3.6.1.2.1.25.2.3.1.6"
HR_STORAGE_RAM_TYPE = "1.3.6.1.2.1.25.2.1.2"
HR_STORAGE_FIXED_DISK_TYPE = "1.3.6.1.2.1.25.2.1.4"

# IEEE 802.1AB LLDP-MIB (1.0.8802.1.1.2)
LLDP_LOC_PORT_ID_BASE = "1.0.8802.1.1.2.1.3.7.1.3"
LLDP_LOC_PORT_DESC_BASE = "1.0.8802.1.1.2.1.3.7.1.4"
LLDP_REM_CHASSIS_ID_BASE = "1.0.8802.1.1.2.1.4.1.1.5"
LLDP_REM_PORT_ID_BASE = "1.0.8802.1.1.2.1.4.1.1.7"
LLDP_REM_PORT_DESC_BASE = "1.0.8802.1.1.2.1.4.1.1.8"
LLDP_REM_SYS_NAME_BASE = "1.0.8802.1.1.2.1.4.1.1.9"

_MAX_WALK_STEPS = 512
_END_MARKERS = (EndOfMibView, NoSuchInstance, NoSuchObject)
_IF_STATUS_LABELS = {
    1: "UP",
    2: "DOWN",
    3: "TESTING",
    4: "UNKNOWN",
    5: "DORMANT",
    6: "NOT_PRESENT",
    7: "LOWER_DOWN",
}
_AUTH_PROTOCOLS = {
    "NONE": usmNoAuthProtocol,
    "MD5": usmHMACMD5AuthProtocol,
    "SHA": usmHMACSHAAuthProtocol,
    "SHA256": _SHA256_AUTH,
}
_PRIV_PROTOCOLS = {
    "NONE": usmNoPrivProtocol,
    "DES": usmDESPrivProtocol,
    "AES": usmAesCfb128Protocol,
    "AES128": usmAesCfb128Protocol,
}


@contextlib.contextmanager
def _safe_engine_construction():
    """Avoid pysnmp crash when Windows computer name contains non-ASCII chars."""
    original = platform.node
    platform.node = lambda: "network-monitor"
    try:
        yield
    finally:
        platform.node = original


def _redact(message: str, *secrets: str) -> str:
    """Strip plaintext community / SNMPv3 keys from error text before logs/alerts."""
    for secret in secrets:
        if secret:
            message = message.replace(secret, "<凭据已隐藏>")
    return message


def parse_critical_ports(raw: str | list[str] | None) -> list[str]:
    """Normalize comma/newline-separated critical interface names into a clean list."""
    if not raw:
        return []
    if isinstance(raw, list):
        tokens = [str(item).strip() for item in raw]
    else:
        tokens = [item.strip() for item in str(raw).replace("，", ",").replace("\n", ",").split(",")]
    return [t for t in dict.fromkeys(tokens) if t]


def build_snmp_auth(
    *,
    version: str = "v2c",
    community: str = "public",
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> Any:
    """Construct pysnmp CommunityData (v1/v2c) or UsmUserData (v3)."""
    ver = str(version or "v2c").lower()
    if ver == "v3":
        user = v3_user.strip()
        if not user:
            raise ValueError("SNMPv3 用户名不能为空")
        auth_name = str(v3_auth_proto or "NONE").upper()
        priv_name = str(v3_priv_proto or "NONE").upper()
        auth_proto = _AUTH_PROTOCOLS.get(auth_name, usmHMACSHAAuthProtocol) if v3_auth_key else usmNoAuthProtocol
        priv_proto = _PRIV_PROTOCOLS.get(priv_name, usmAesCfb128Protocol) if (v3_auth_key and v3_priv_key) else usmNoPrivProtocol
        return UsmUserData(
            user,
            authKey=v3_auth_key or None,
            privKey=(v3_priv_key if v3_auth_key else None) or None,
            authProtocol=auth_proto,
            privProtocol=priv_proto,
        )
    return CommunityData(community, mpModel=0 if ver == "v1" else 1)


def format_uptime(timeticks: int | None) -> str:
    """Convert SNMP TimeTicks (1/100 s) into a compact Chinese uptime string."""
    if timeticks is None or timeticks < 0:
        return ""
    total_seconds = int(timeticks) // 100
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}天{hours}小时"
    if hours > 0:
        return f"{hours}小时{minutes}分"
    return f"{minutes}分"


def format_speed(bps: int | None) -> str:
    """Format ifSpeed (bits/sec) into a human-readable link speed."""
    if bps is None or bps <= 0:
        return "-"
    if bps >= 1_000_000_000:
        gbps = bps / 1_000_000_000
        return f"{gbps:.0f}G" if gbps.is_integer() else f"{gbps:.1f}G"
    if bps >= 1_000_000:
        return f"{bps // 1_000_000}M"
    if bps >= 1_000:
        return f"{bps // 1_000}K"
    return f"{bps}bps"


def compute_rate_mbps(prev_octets: int | None, curr_octets: int | None, elapsed_seconds: float) -> float | None:
    """Compute interface throughput in Mbps from two 32-bit octet counter samples."""
    if prev_octets is None or curr_octets is None or elapsed_seconds <= 0:
        return None
    delta = curr_octets - prev_octets
    if delta < 0:
        delta += 2 ** 32
    return round((delta * 8) / (elapsed_seconds * 1_000_000), 2)


def guess_device_role(sys_descr: str, sys_name: str = "") -> str:
    """Heuristically classify a discovered SNMP host as switch, server, or other."""
    haystack = f"{sys_descr} {sys_name}".lower()
    switch_keywords = (
        "switch", "cisco ios", "nx-os", "huawei", "vrp", "h3c", "comware",
        "ruijie", "juniper", "arista", "mikrotik", "fortigate", "firewall", "router",
    )
    if any(word in haystack for word in switch_keywords):
        return "switch"
    server_keywords = (
        "linux", "windows", "ubuntu", "centos", "debian", "red hat", "vmware", "esxi", "freebsd", "synology",
    )
    if any(word in haystack for word in server_keywords):
        return "server"
    return "other"


def _summarize_interfaces(statuses: list[int]) -> str:
    """Summarize an ifOperStatus walk into a concise label."""
    if not statuses:
        return "未获取到端口信息"
    up = sum(1 for status in statuses if status == 1)
    down = sum(1 for status in statuses if status == 2)
    other = len(statuses) - up - down
    text = f"端口 {len(statuses)} 个：{up} up，{down} down"
    return f"{text}，{other} 其他" if other else text


def _format_host_resources(
    cpu_percent: float | None, mem_percent: float | None, disk_percent: float | None = None,
) -> str:
    cpu_text = f"CPU {cpu_percent:.0f}%" if cpu_percent is not None else "CPU 使用率不可用"
    mem_text = f"内存 {mem_percent:.0f}%" if mem_percent is not None else "内存使用率不可用"
    base = f"{cpu_text}，{mem_text}"
    if disk_percent is not None:
        return f"{base}，磁盘最高 {disk_percent:.0f}%"
    return base


async def _walk_column(engine: Any, auth: Any, transport: Any, context: Any, base_oid: str) -> list[tuple[tuple[int, ...], Any]]:
    """GETNEXT-walk a single MIB column, returning (oid_tuple, value) pairs within base_oid's subtree."""
    base_tuple = tuple(int(part) for part in base_oid.split("."))
    results: list[tuple[tuple[int, ...], Any]] = []
    current = base_oid
    for _ in range(_MAX_WALK_STEPS):
        error_indication, error_status, _error_index, var_binds = await nextCmd(
            engine, auth, transport, context, ObjectType(ObjectIdentity(current)), lookupMib=False,
        )
        if error_indication or error_status or not var_binds:
            break
        oid, value = var_binds[0]
        oid_tuple = tuple(int(part) for part in oid.getOid())
        if oid_tuple[: len(base_tuple)] != base_tuple or isinstance(value, _END_MARKERS):
            break
        results.append((oid_tuple, value))
        current = ".".join(str(part) for part in oid_tuple)
    return results


async def _get_one(engine: Any, auth: Any, transport: Any, context: Any, oid: str) -> Any | None:
    error_indication, error_status, _error_index, var_binds = await getCmd(
        engine, auth, transport, context, ObjectType(ObjectIdentity(oid)), lookupMib=False,
    )
    if error_indication or error_status or not var_binds:
        return None
    _oid, value = var_binds[0]
    return None if isinstance(value, _END_MARKERS) else value


async def _fetch_vendor_metric(
    engine: Any, auth: Any, transport: Any, context: Any, oids: tuple[str, ...], *, min_val: float = 0.0, max_val: float = 100.0, mode: str = "max",
) -> float | None:
    """Walk vendor-specific OIDs (Huawei/H3C/Cisco/Ruijie) for switch CPU/Mem/Temp."""
    for oid in oids:
        vals: list[float] = []
        for _oid_tuple, raw_val in await _walk_column(engine, auth, transport, context, oid):
            with contextlib.suppress(ValueError, TypeError):
                v = float(int(raw_val))
                if min_val <= v <= max_val:
                    vals.append(v)
        if vals:
            if mode == "avg":
                return round(sum(vals) / len(vals), 1)
            return round(max(vals), 1)
    return None


async def _fetch_cpu_percent(engine: Any, auth: Any, transport: Any, context: Any) -> float | None:
    loads = []
    for _oid_tuple, value in await _walk_column(engine, auth, transport, context, HR_PROCESSOR_LOAD_BASE):
        with contextlib.suppress(ValueError, TypeError):
            parsed = int(value)
            if parsed >= 0:
                loads.append(parsed)
    return sum(loads) / len(loads) if loads else None


async def _fetch_memory_percent(engine: Any, auth: Any, transport: Any, context: Any) -> float | None:
    ram_index = None
    for oid_tuple, value in await _walk_column(engine, auth, transport, context, HR_STORAGE_TYPE_BASE):
        if value.prettyPrint() == HR_STORAGE_RAM_TYPE:
            ram_index = oid_tuple[-1]
            break
    if ram_index is None:
        return None
    size = await _get_one(engine, auth, transport, context, f"{HR_STORAGE_SIZE_BASE}.{ram_index}")
    used = await _get_one(engine, auth, transport, context, f"{HR_STORAGE_USED_BASE}.{ram_index}")
    if size is None or used is None:
        return None
    with contextlib.suppress(ValueError, TypeError):
        size_value, used_value = int(size), int(used)
        if size_value > 0:
            return used_value / size_value * 100
    return None


async def _fetch_disks(engine: Any, auth: Any, transport: Any, context: Any) -> list[dict[str, Any]]:
    """Fetch fixed-disk storage partitions via HOST-RESOURCES-MIB."""
    disk_indices: list[int] = []
    for oid_tuple, value in await _walk_column(engine, auth, transport, context, HR_STORAGE_TYPE_BASE):
        if value.prettyPrint() == HR_STORAGE_FIXED_DISK_TYPE:
            disk_indices.append(oid_tuple[-1])
    disks: list[dict[str, Any]] = []
    for idx in disk_indices[:16]:
        descr = await _get_one(engine, auth, transport, context, f"{HR_STORAGE_DESCR_BASE}.{idx}")
        units = await _get_one(engine, auth, transport, context, f"{HR_STORAGE_UNITS_BASE}.{idx}")
        size = await _get_one(engine, auth, transport, context, f"{HR_STORAGE_SIZE_BASE}.{idx}")
        used = await _get_one(engine, auth, transport, context, f"{HR_STORAGE_USED_BASE}.{idx}")
        if size is None or used is None:
            continue
        with contextlib.suppress(ValueError, TypeError):
            size_v, used_v = int(size), int(used)
            unit_v = int(units) if units is not None else 0
            if size_v <= 0:
                continue
            pct = round(used_v / size_v * 100, 1)
            total_gb = round(size_v * unit_v / (1024 ** 3), 1) if unit_v > 0 else None
            used_gb = round(used_v * unit_v / (1024 ** 3), 1) if unit_v > 0 else None
            disks.append({
                "name": descr.prettyPrint() if descr is not None else f"Disk-{idx}",
                "percent": pct,
                "used_gb": used_gb,
                "total_gb": total_gb,
            })
    return disks


def evaluate_critical_ports(
    descrs_by_idx: dict[int, str], oper_by_idx: dict[int, int], critical_ports: list[str],
) -> tuple[dict[str, str], list[str]]:
    """Match configured critical port names against walked interface table."""
    if not critical_ports:
        return {}, []
    lower_to_state: dict[str, tuple[str, int]] = {}
    for idx, name in descrs_by_idx.items():
        lower_to_state[name.strip().lower()] = (name.strip(), oper_by_idx.get(idx, 4))

    states: dict[str, str] = {}
    down_ports: list[str] = []
    for wanted in critical_ports:
        key = wanted.strip().lower()
        hit = lower_to_state.get(key)
        if hit is None:
            # Allow substring match (e.g. "GE0/0/24" matching "GigabitEthernet0/0/24" if unique)
            for cand_key, cand_val in lower_to_state.items():
                if key in cand_key:
                    hit = cand_val
                    break
        if hit is None:
            states[wanted] = "MISSING"
            down_ports.append(f"{wanted}(未找到)")
        else:
            actual_name, oper_code = hit
            label = _IF_STATUS_LABELS.get(oper_code, str(oper_code))
            states[actual_name] = label
            if oper_code != 1:
                down_ports.append(f"{actual_name}({label})")
    return states, down_ports


async def _fetch_interface_table(
    engine: Any, auth: Any, transport: Any, context: Any, *, sample_bandwidth: bool = False,
) -> list[dict[str, Any]]:
    """Walk interface names, speeds, errors, admin/oper statuses, and optional live bandwidth."""
    descrs = {oid[-1]: val.prettyPrint() for oid, val in await _walk_column(engine, auth, transport, context, IF_DESCR_BASE)}
    oper_raw = await _walk_column(engine, auth, transport, context, IF_OPER_STATUS_BASE)
    admin_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_ADMIN_STATUS_BASE)}
    speed_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_SPEED_BASE)}
    in_err_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_IN_ERRORS_BASE)}
    out_err_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_OUT_ERRORS_BASE)}

    in_rates: dict[int, float | None] = {}
    out_rates: dict[int, float | None] = {}
    if sample_bandwidth and oper_raw:
        t1 = time.perf_counter()
        in1 = {oid[-1]: int(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_IN_OCTETS_BASE) if str(val).isdigit()}
        out1 = {oid[-1]: int(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_OUT_OCTETS_BASE) if str(val).isdigit()}
        if in1 or out1:
            await asyncio.sleep(1.5)
            elapsed = time.perf_counter() - t1
            in2 = {oid[-1]: int(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_IN_OCTETS_BASE) if str(val).isdigit()}
            out2 = {oid[-1]: int(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_OUT_OCTETS_BASE) if str(val).isdigit()}
            for idx in set(in1) & set(in2):
                in_rates[idx] = compute_rate_mbps(in1[idx], in2[idx], elapsed)
            for idx in set(out1) & set(out2):
                out_rates[idx] = compute_rate_mbps(out1[idx], out2[idx], elapsed)

    interfaces: list[dict[str, Any]] = []
    for oid_tuple, oper_val in oper_raw:
        idx = oid_tuple[-1]
        oper_int = 4
        with contextlib.suppress(ValueError, TypeError):
            oper_int = int(oper_val)
        admin_int = 1
        if idx in admin_raw:
            with contextlib.suppress(ValueError, TypeError):
                admin_int = int(admin_raw[idx])
        speed_int: int | None = None
        if idx in speed_raw:
            with contextlib.suppress(ValueError, TypeError):
                speed_int = int(speed_raw[idx])
        errors = 0
        for raw_map in (in_err_raw, out_err_raw):
            if idx in raw_map:
                with contextlib.suppress(ValueError, TypeError):
                    errors += max(0, int(raw_map[idx]))
        interfaces.append({
            "index": idx,
            "name": descrs.get(idx, f"if-{idx}"),
            "admin_status": _IF_STATUS_LABELS.get(admin_int, str(admin_int)),
            "oper_status": _IF_STATUS_LABELS.get(oper_int, str(oper_int)),
            "oper_code": oper_int,
            "speed": format_speed(speed_int),
            "in_mbps": in_rates.get(idx),
            "out_mbps": out_rates.get(idx),
            "errors": errors,
        })
    return interfaces


async def _check_async(
    address: str,
    port: int,
    version: str,
    community: str,
    device_role: str,
    timeout: float,
    *,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
    critical_ports: list[str] | None = None,
) -> dict[str, object]:
    secrets = (community, v3_auth_key, v3_priv_key)
    with _safe_engine_construction():
        engine = SnmpEngine()
    try:
        auth = build_snmp_auth(
            version=version, community=community,
            v3_user=v3_user, v3_auth_proto=v3_auth_proto, v3_auth_key=v3_auth_key,
            v3_priv_proto=v3_priv_proto, v3_priv_key=v3_priv_key,
        )
        transport = UdpTransportTarget((address, port), timeout=timeout, retries=1)
        context = ContextData()

        start = time.perf_counter()
        error_indication, error_status, _error_index, var_binds = await getCmd(
            engine, auth, transport, context,
            ObjectType(ObjectIdentity(SYS_DESCR_OID)),
            ObjectType(ObjectIdentity(SYS_NAME_OID)),
            ObjectType(ObjectIdentity(SYS_UPTIME_OID)),
            ObjectType(ObjectIdentity(SYS_OBJECT_ID_OID)),
            lookupMib=False,
        )
        if error_indication:
            return {"status": "down", "latency": None, "error_msg": _redact(str(error_indication), *secrets), "detail": ""}
        if error_status:
            return {"status": "down", "latency": None, "error_msg": _redact(error_status.prettyPrint(), *secrets), "detail": ""}
        latency = round((time.perf_counter() - start) * 1000, 2)

        sys_descr = var_binds[0][1].prettyPrint() if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
        sys_name = var_binds[1][1].prettyPrint() if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
        uptime_text = ""
        uptime_seconds: int | None = None
        if len(var_binds) > 2 and not isinstance(var_binds[2][1], _END_MARKERS):
            with contextlib.suppress(ValueError, TypeError):
                ticks = int(var_binds[2][1])
                uptime_seconds = ticks // 100
                uptime_text = format_uptime(ticks)
        sys_object_id = var_binds[3][1].prettyPrint() if len(var_binds) > 3 and not isinstance(var_binds[3][1], _END_MARKERS) else ""
        profile = match_vendor_profile(sys_object_id, sys_descr)

        metrics: dict[str, Any] = {"vendor": profile["id"]}
        if uptime_seconds is not None:
            metrics["uptime_seconds"] = uptime_seconds

        detail_parts = [f"设备名：{sys_name}"] if sys_name else []
        if uptime_text:
            detail_parts.append(f"运行 {uptime_text}")

        if device_role == "switch":
            oper_walk = await _walk_column(engine, auth, transport, context, IF_OPER_STATUS_BASE)
            oper_by_idx: dict[int, int] = {}
            statuses: list[int] = []
            for oid_tuple, value in oper_walk:
                with contextlib.suppress(ValueError, TypeError):
                    code = int(value)
                    statuses.append(code)
                    oper_by_idx[oid_tuple[-1]] = code
            detail_parts.append(_summarize_interfaces(statuses))
            if statuses:
                metrics["ports_total"] = len(statuses)
                metrics["ports_up"] = sum(1 for s in statuses if s == 1)
                metrics["ports_down"] = sum(1 for s in statuses if s == 2)

            wanted_ports = parse_critical_ports(critical_ports)
            if wanted_ports:
                descrs = {oid[-1]: val.prettyPrint() for oid, val in await _walk_column(engine, auth, transport, context, IF_DESCR_BASE)}
                port_states, down_ports = evaluate_critical_ports(descrs, oper_by_idx, wanted_ports)
                metrics["critical_port_states"] = port_states
                if down_ports:
                    metrics["critical_ports_down"] = down_ports
                    detail_parts.append(f"关键口异常：{'、'.join(down_ports)}")

            # Collect switch-level CPU/Mem/Temp via vendor OID profile when matched.
            if profile["id"] != "generic":
                sw_cpu = await _fetch_vendor_metric(engine, auth, transport, context, profile["cpu_oids"], min_val=0, max_val=100)
                sw_mem = await _fetch_vendor_metric(engine, auth, transport, context, profile["mem_oids"], min_val=0, max_val=100)
                sw_temp = await _fetch_vendor_metric(engine, auth, transport, context, profile["temp_oids"], min_val=1, max_val=140)
                if sw_cpu is not None:
                    metrics["cpu"] = sw_cpu
                    detail_parts.append(f"CPU {sw_cpu:.0f}%")
                if sw_mem is not None:
                    metrics["mem"] = sw_mem
                    detail_parts.append(f"内存 {sw_mem:.0f}%")
                if sw_temp is not None:
                    metrics["temp"] = sw_temp
                    detail_parts.append(f"温度 {sw_temp:.0f}℃")

        elif device_role == "server":
            cpu_percent = await _fetch_cpu_percent(engine, auth, transport, context)
            mem_percent = await _fetch_memory_percent(engine, auth, transport, context)
            disks = await _fetch_disks(engine, auth, transport, context)
            max_disk = max((float(d["percent"]) for d in disks), default=None)
            if cpu_percent is not None:
                metrics["cpu"] = round(cpu_percent, 1)
            if mem_percent is not None:
                metrics["mem"] = round(mem_percent, 1)
            if max_disk is not None:
                metrics["disk"] = round(max_disk, 1)
            detail_parts.append(_format_host_resources(cpu_percent, mem_percent, max_disk))

        return {
            "status": "up",
            "latency": latency,
            "error_msg": "",
            "detail": "，".join(detail_parts),
            "metrics": metrics,
        }
    except Exception as error:
        return {"status": "down", "latency": None, "error_msg": _redact(str(error), *secrets), "detail": ""}
    finally:
        engine.closeDispatcher()


async def _inspect_device_async(
    address: str,
    port: int,
    version: str,
    community: str,
    device_role: str,
    timeout: float,
    *,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> dict[str, Any]:
    """Perform a rich on-demand SNMP inspection returning structured device state."""
    secrets = (community, v3_auth_key, v3_priv_key)
    with _safe_engine_construction():
        engine = SnmpEngine()
    try:
        auth = build_snmp_auth(
            version=version, community=community,
            v3_user=v3_user, v3_auth_proto=v3_auth_proto, v3_auth_key=v3_auth_key,
            v3_priv_proto=v3_priv_proto, v3_priv_key=v3_priv_key,
        )
        transport = UdpTransportTarget((address, port), timeout=timeout, retries=1)
        context = ContextData()

        start = time.perf_counter()
        error_indication, error_status, _error_index, var_binds = await getCmd(
            engine, auth, transport, context,
            ObjectType(ObjectIdentity(SYS_DESCR_OID)),
            ObjectType(ObjectIdentity(SYS_NAME_OID)),
            ObjectType(ObjectIdentity(SYS_UPTIME_OID)),
            ObjectType(ObjectIdentity(SYS_OBJECT_ID_OID)),
            lookupMib=False,
        )
        if error_indication:
            return {"ok": False, "error_msg": _redact(str(error_indication), *secrets)}
        if error_status:
            return {"ok": False, "error_msg": _redact(error_status.prettyPrint(), *secrets)}
        latency = round((time.perf_counter() - start) * 1000, 2)

        sys_descr = var_binds[0][1].prettyPrint() if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
        sys_name = var_binds[1][1].prettyPrint() if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
        uptime_text = ""
        if len(var_binds) > 2 and not isinstance(var_binds[2][1], _END_MARKERS):
            with contextlib.suppress(ValueError, TypeError):
                uptime_text = format_uptime(int(var_binds[2][1]))
        sys_object_id = var_binds[3][1].prettyPrint() if len(var_binds) > 3 and not isinstance(var_binds[3][1], _END_MARKERS) else ""
        profile = match_vendor_profile(sys_object_id, sys_descr)

        data: dict[str, Any] = {
            "ok": True,
            "address": address,
            "latency": latency,
            "sys_name": sys_name,
            "sys_descr": sys_descr,
            "vendor_label": profile["label"],
            "uptime": uptime_text or "-",
            "device_role": device_role,
            "interfaces": [],
            "cpu_percent": None,
            "mem_percent": None,
            "temp_c": None,
            "disks": [],
        }
        if device_role in ("switch", "other"):
            data["interfaces"] = await _fetch_interface_table(engine, auth, transport, context, sample_bandwidth=True)
            if profile["id"] != "generic":
                data["cpu_percent"] = await _fetch_vendor_metric(engine, auth, transport, context, profile["cpu_oids"], min_val=0, max_val=100)
                data["mem_percent"] = await _fetch_vendor_metric(engine, auth, transport, context, profile["mem_oids"], min_val=0, max_val=100)
                data["temp_c"] = await _fetch_vendor_metric(engine, auth, transport, context, profile["temp_oids"], min_val=1, max_val=140)
        if device_role in ("server", "other"):
            if data["cpu_percent"] is None:
                data["cpu_percent"] = await _fetch_cpu_percent(engine, auth, transport, context)
            if data["mem_percent"] is None:
                data["mem_percent"] = await _fetch_memory_percent(engine, auth, transport, context)
            data["disks"] = await _fetch_disks(engine, auth, transport, context)
        return data
    except Exception as error:
        return {"ok": False, "error_msg": _redact(str(error), *secrets)}
    finally:
        engine.closeDispatcher()


def check(
    address: str,
    *,
    port: int = 161,
    version: str = "v2c",
    community: str = "public",
    device_role: str = "other",
    timeout: float = 3.0,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
    critical_ports: list[str] | str | None = None,
) -> dict[str, object]:
    """Run one SNMP v1/v2c/v3 health check."""
    try:
        return asyncio.run(
            _check_async(
                address, port, version, community, device_role, timeout,
                v3_user=v3_user, v3_auth_proto=v3_auth_proto, v3_auth_key=v3_auth_key,
                v3_priv_proto=v3_priv_proto, v3_priv_key=v3_priv_key,
                critical_ports=parse_critical_ports(critical_ports),
            )
        )
    except Exception as error:  # pragma: no cover
        return {"status": "down", "latency": None, "error_msg": _redact(str(error), community, v3_auth_key, v3_priv_key), "detail": ""}


def inspect_device(
    address: str,
    *,
    port: int = 161,
    version: str = "v2c",
    community: str = "public",
    device_role: str = "other",
    timeout: float = 3.0,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> dict[str, Any]:
    """Run an on-demand detailed SNMP inspection for the GUI detail dialog."""
    try:
        return asyncio.run(
            _inspect_device_async(
                address, port, version, community, device_role, timeout,
                v3_user=v3_user, v3_auth_proto=v3_auth_proto, v3_auth_key=v3_auth_key,
                v3_priv_proto=v3_priv_proto, v3_priv_key=v3_priv_key,
            )
        )
    except Exception as error:  # pragma: no cover
        return {"ok": False, "error_msg": _redact(str(error), community, v3_auth_key, v3_priv_key)}


def _probe_discovery_host(
    address: str, port: int, version: str, community: str, timeout: float,
) -> dict[str, Any] | None:
    """Quick single-GET SNMP probe used during subnet discovery."""
    async def _run() -> dict[str, Any] | None:
        with _safe_engine_construction():
            engine = SnmpEngine()
        try:
            auth = CommunityData(community, mpModel=0 if version.lower() == "v1" else 1)
            transport = UdpTransportTarget((address, port), timeout=timeout, retries=0)
            context = ContextData()
            start = time.perf_counter()
            err_ind, err_stat, _idx, var_binds = await getCmd(
                engine, auth, transport, context,
                ObjectType(ObjectIdentity(SYS_DESCR_OID)),
                ObjectType(ObjectIdentity(SYS_NAME_OID)),
                ObjectType(ObjectIdentity(SYS_UPTIME_OID)),
                lookupMib=False,
            )
            if err_ind or err_stat or not var_binds:
                return None
            latency = round((time.perf_counter() - start) * 1000, 1)
            sys_descr = var_binds[0][1].prettyPrint() if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
            sys_name = var_binds[1][1].prettyPrint() if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
            uptime_text = ""
            if len(var_binds) > 2 and not isinstance(var_binds[2][1], _END_MARKERS):
                with contextlib.suppress(ValueError, TypeError):
                    uptime_text = format_uptime(int(var_binds[2][1]))
            return {
                "address": address,
                "sys_name": sys_name or address,
                "sys_descr": sys_descr,
                "uptime": uptime_text or "-",
                "device_role": guess_device_role(sys_descr, sys_name),
                "latency": latency,
            }
        except Exception:
            return None
        finally:
            engine.closeDispatcher()

    try:
        return asyncio.run(_run())
    except Exception:
        return None


def discover_snmp_devices(
    addresses: list[str],
    *,
    port: int = 161,
    version: str = "v2c",
    community: str = "public",
    timeout: float = 1.0,
    stop_event: threading.Event | None = None,
    result_queue: "queue.Queue[dict[str, Any]] | None" = None,
    max_workers: int = 24,
) -> list[dict[str, Any]]:
    """Concurrently probe candidate IP addresses for SNMP-enabled devices."""
    found: list[dict[str, Any]] = []
    if not addresses:
        if result_queue is not None:
            result_queue.put({"done": True})
        return found

    def worker(addr: str) -> dict[str, Any] | None:
        if stop_event and stop_event.is_set():
            return None
        res = _probe_discovery_host(addr, port, version, community, timeout)
        if result_queue is not None:
            result_queue.put({"probed": addr, "device": res})
        return res

    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(addresses))), thread_name_prefix="snmp-discover") as pool:
        futures = [pool.submit(worker, addr) for addr in addresses]
        for fut in futures:
            if stop_event and stop_event.is_set():
                break
            item = fut.result()
            if item is not None:
                found.append(item)

    if result_queue is not None:
        result_queue.put({"done": True})
    return found


def _snmp_text(value: Any) -> str:
    """Decode an SNMP value into a clean printable string."""
    if value is None:
        return ""
    if hasattr(value, "prettyPrint"):
        text = str(value.prettyPrint()).strip()
    else:
        text = str(value).strip()
    return text.strip("\x00").strip()


def parse_lldp_neighbors(
    loc_port_ids: list[tuple[tuple[int, ...], Any]],
    loc_port_descs: list[tuple[tuple[int, ...], Any]],
    rem_sys_names: list[tuple[tuple[int, ...], Any]],
    rem_port_ids: list[tuple[tuple[int, ...], Any]],
    rem_port_descs: list[tuple[tuple[int, ...], Any]],
    rem_chassis_ids: list[tuple[tuple[int, ...], Any]] | None = None,
) -> list[dict[str, str]]:
    """Combine walked LLDP local/remote columns into structured neighbor records.

    LLDP remote entries are indexed by ``(timeMark, localPortNum, remIndex)``,
    i.e. the last three OID arcs.
    """
    local_ports: dict[int, str] = {}
    for oid_tuple, val in loc_port_ids:
        if oid_tuple:
            txt = _snmp_text(val)
            if txt:
                local_ports[oid_tuple[-1]] = txt
    for oid_tuple, val in loc_port_descs:
        if oid_tuple:
            txt = _snmp_text(val)
            if txt:
                local_ports[oid_tuple[-1]] = txt

    entries: dict[tuple[int, int, int], dict[str, str]] = {}

    def _slot(oid_tuple: tuple[int, ...]) -> dict[str, str] | None:
        if len(oid_tuple) < 3:
            return None
        key = (oid_tuple[-3], oid_tuple[-2], oid_tuple[-1])
        local_num = key[1]
        return entries.setdefault(
            key,
            {
                "local_port": local_ports.get(local_num, f"Port-{local_num}"),
                "remote_sys_name": "",
                "remote_port": "",
                "remote_chassis": "",
            },
        )

    for oid_tuple, val in rem_sys_names:
        slot = _slot(oid_tuple)
        if slot is not None:
            slot["remote_sys_name"] = _snmp_text(val)
    for oid_tuple, val in rem_port_ids:
        slot = _slot(oid_tuple)
        if slot is not None and not slot["remote_port"]:
            slot["remote_port"] = _snmp_text(val)
    for oid_tuple, val in rem_port_descs:
        slot = _slot(oid_tuple)
        txt = _snmp_text(val)
        if slot is not None and txt:
            slot["remote_port"] = txt
    for oid_tuple, val in (rem_chassis_ids or []):
        slot = _slot(oid_tuple)
        if slot is not None:
            slot["remote_chassis"] = _snmp_text(val)

    return [
        item
        for item in entries.values()
        if item["remote_sys_name"] or item["remote_chassis"]
    ]


async def _fetch_lldp_neighbors_async(
    address: str,
    port: int,
    version: str,
    community: str,
    timeout: float,
    *,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> dict[str, Any]:
    with _safe_engine_construction():
        engine = SnmpEngine()
    try:
        auth = build_snmp_auth(
            version=version,
            community=community,
            v3_user=v3_user,
            v3_auth_proto=v3_auth_proto,
            v3_auth_key=v3_auth_key,
            v3_priv_proto=v3_priv_proto,
            v3_priv_key=v3_priv_key,
        )
        transport = UdpTransportTarget((address, port), timeout=timeout, retries=0)
        context = ContextData()
        sys_name_val = await _get_one(engine, auth, transport, context, SYS_NAME_OID)
        sys_name = _snmp_text(sys_name_val)
        rem_sys_names = await _walk_column(engine, auth, transport, context, LLDP_REM_SYS_NAME_BASE)
        if not rem_sys_names:
            return {"ok": True, "sys_name": sys_name, "neighbors": []}
        loc_port_ids = await _walk_column(engine, auth, transport, context, LLDP_LOC_PORT_ID_BASE)
        loc_port_descs = await _walk_column(engine, auth, transport, context, LLDP_LOC_PORT_DESC_BASE)
        rem_port_ids = await _walk_column(engine, auth, transport, context, LLDP_REM_PORT_ID_BASE)
        rem_port_descs = await _walk_column(engine, auth, transport, context, LLDP_REM_PORT_DESC_BASE)
        rem_chassis = await _walk_column(engine, auth, transport, context, LLDP_REM_CHASSIS_ID_BASE)
        neighbors = parse_lldp_neighbors(
            loc_port_ids, loc_port_descs, rem_sys_names, rem_port_ids, rem_port_descs, rem_chassis,
        )
        return {"ok": True, "sys_name": sys_name, "neighbors": neighbors}
    except Exception as error:
        return {"ok": False, "sys_name": "", "neighbors": [], "error": _redact(str(error), community, v3_auth_key, v3_priv_key)}
    finally:
        engine.closeDispatcher()


def fetch_lldp_neighbors(
    address: str,
    *,
    port: int = 161,
    version: str = "v2c",
    community: str = "public",
    timeout: float = 2.0,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> dict[str, Any]:
    """Query one SNMP target's LLDP neighbor table (1.0.8802.1.1.2.1.4.1.1)."""
    try:
        return asyncio.run(
            _fetch_lldp_neighbors_async(
                address,
                port,
                version,
                community,
                timeout,
                v3_user=v3_user,
                v3_auth_proto=v3_auth_proto,
                v3_auth_key=v3_auth_key,
                v3_priv_proto=v3_priv_proto,
                v3_priv_key=v3_priv_key,
            )
        )
    except Exception as error:  # pragma: no cover
        return {"ok": False, "sys_name": "", "neighbors": [], "error": _redact(str(error), community, v3_auth_key, v3_priv_key)}


def match_lldp_suggestions(
    targets: list[dict[str, Any]],
    lldp_results: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Match scanned LLDP neighbors against managed targets and propose uplink links.

    Returns suggestions without modifying targets; items where the child already
    has a manually set ``parent`` are flagged with ``has_existing_parent=True``.
    """
    alias_to_target: dict[str, str] = {}
    targets_by_name: dict[str, dict[str, Any]] = {}
    for target in targets:
        name = str(target.get("name") or "").strip()
        if not name:
            continue
        targets_by_name[name] = target
        alias_to_target[name.lower()] = name
        addr = str(target.get("address") or "").strip().lower()
        if addr:
            alias_to_target[addr] = name
        scanned = lldp_results.get(name) or {}
        sys_name = str(scanned.get("sys_name") or "").strip()
        if sys_name:
            alias_to_target[sys_name.lower()] = name
            short_sys = sys_name.split(".")[0].strip().lower()
            if short_sys:
                alias_to_target.setdefault(short_sys, name)

    def _resolve_peer(remote_sys_name: str) -> str | None:
        raw = str(remote_sys_name or "").strip()
        if not raw:
            return None
        low = raw.lower()
        if low in alias_to_target:
            return alias_to_target[low]
        short = low.split(".")[0].strip()
        if short in alias_to_target:
            return alias_to_target[short]
        for alias, target_name in alias_to_target.items():
            if len(alias) >= 4 and (alias in low or low in alias):
                return target_name
        return None

    seen_pairs: set[tuple[str, str]] = set()
    suggestions: list[dict[str, Any]] = []
    for child_name, payload in lldp_results.items():
        child_target = targets_by_name.get(child_name)
        if not child_target:
            continue
        existing_parent = str(child_target.get("parent") or "").strip()
        for nb in payload.get("neighbors", []):
            peer_name = _resolve_peer(str(nb.get("remote_sys_name") or ""))
            if not peer_name or peer_name == child_name:
                continue
            pair_key = (child_name, peer_name)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            # Avoid proposing an exact reverse edge when the peer already points to child_name.
            peer_parent = str((targets_by_name.get(peer_name) or {}).get("parent") or "").strip()
            if peer_parent == child_name:
                continue
            suggestions.append(
                {
                    "child": child_name,
                    "suggested_parent": peer_name,
                    "local_port": str(nb.get("local_port") or "-"),
                    "remote_port": str(nb.get("remote_port") or "-"),
                    "remote_sys_name": str(nb.get("remote_sys_name") or peer_name),
                    "existing_parent": existing_parent,
                    "has_existing_parent": bool(existing_parent and existing_parent != peer_name),
                    "already_bound": existing_parent == peer_name,
                }
            )
    suggestions.sort(key=lambda item: (item["already_bound"], item["has_existing_parent"], item["child"], item["suggested_parent"]))
    return suggestions


def discover_lldp_links(
    targets: list[dict[str, Any]],
    *,
    timeout: float = 2.0,
    max_workers: int = 8,
) -> tuple[list[dict[str, Any]], int]:
    """Concurrently scan managed SNMP targets for LLDP neighbors and return (suggestions, scanned_count)."""
    snmp_targets = [
        t for t in targets
        if str(t.get("check_type", "")).lower() == "snmp" and t.get("enabled", True) and str(t.get("address", "")).strip()
    ]
    if not snmp_targets:
        return [], 0

    results: dict[str, dict[str, Any]] = {}

    def _worker(target: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        res = fetch_lldp_neighbors(
            str(target["address"]).strip(),
            port=int(target.get("snmp_port", 161)),
            version=str(target.get("snmp_version", "v2c")),
            community=str(target.get("snmp_community", "public")),
            timeout=timeout,
            v3_user=str(target.get("snmp_v3_user", "")),
            v3_auth_proto=str(target.get("snmp_v3_auth_proto", "SHA")),
            v3_auth_key=str(target.get("snmp_v3_auth_key", "")),
            v3_priv_proto=str(target.get("snmp_v3_priv_proto", "AES")),
            v3_priv_key=str(target.get("snmp_v3_priv_key", "")),
        )
        return str(target.get("name", "")), res

    with ThreadPoolExecutor(max_workers=min(max_workers, len(snmp_targets)), thread_name_prefix="lldp-scan") as pool:
        for name, res in pool.map(_worker, snmp_targets):
            if name:
                results[name] = res

    return match_lldp_suggestions(targets, results), len(snmp_targets)
