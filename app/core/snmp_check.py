"""SNMP v1/v2c/v3 deep health checks, vendor OID templates, critical ports, and discovery."""
from __future__ import annotations

import asyncio
import contextlib
import platform
import queue
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal

from pysnmp.hlapi.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    UsmUserData,
    bulkCmd,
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
from pysnmp.proto.rfc3412 import MsgAndPduDispatcher
from pysnmp.smi.builder import MibBuilder
from pysnmp.smi.instrum import MibInstrumController

from app.core.result_kinds import DNS_FAIL, INTERNAL, OK, REFUSED, TIMEOUT, make_result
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
IF_IN_DISCARDS_BASE = "1.3.6.1.2.1.2.2.1.13"
IF_IN_ERRORS_BASE = "1.3.6.1.2.1.2.2.1.14"
IF_OUT_OCTETS_BASE = "1.3.6.1.2.1.2.2.1.16"
IF_OUT_DISCARDS_BASE = "1.3.6.1.2.1.2.2.1.19"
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

_MAX_WALK_ROWS = 512
_BULK_ROWS = 25  # an answer still fits into one network packet
_NO_BULK = "nm_no_bulk"  # kept with the engine, so for one check of one device
_SILENT = "nm_silent"
_DEADLINE = "nm_deadline"
_WALK_SECONDS = 30.0  # for all tables of one check together
_END_MARKERS = (EndOfMibView, NoSuchInstance, NoSuchObject)
_NO_SUCH_NAME = 2  # the error status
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


_REAL_PLATFORM_NODE = platform.node
_ENGINE_CONSTRUCTION_LOCK = threading.Lock()


def _hostname_needs_ascii_shim() -> bool:
    try:
        _REAL_PLATFORM_NODE().encode("ascii")
        return False
    except Exception:
        return True


_NEEDS_ASCII_HOSTNAME_SHIM = _hostname_needs_ascii_shim()


@contextlib.contextmanager
def _safe_engine_construction():
    """Avoid pysnmp crash when the computer name contains non-ASCII chars.

    pysnmp's SNMP-FRAMEWORK-MIB builds the engine ID from platform.node() on
    every SnmpEngine() and fails on e.g. a Chinese Windows computer name.
    The swap is global, so it is serialized and always restored to the
    function captured at import: unsynchronized concurrent swaps from the
    monitor's worker threads used to leave platform.node permanently
    replaced. It is skipped entirely when the hostname is already ASCII.
    """
    if not _NEEDS_ASCII_HOSTNAME_SHIM:
        yield
        return
    with _ENGINE_CONSTRUCTION_LOCK:
        platform.node = lambda: "network-monitor"
        try:
            yield
        finally:
            platform.node = _REAL_PLATFORM_NODE


class _NoMibCompiler:
    """Stands in for the compiler that pysnmp sets up for every engine as soon as an OID is looked
    up. That alone takes longer than the check (0.1 to 0.2 s of processor time, during which no
    other check goes on), and only names from MIB files need it; here all OIDs are numbers."""

    def compile(self, *names: str, **_options: Any) -> dict[str, str]:
        return dict.fromkeys(names, "missing")


class _CompiledOnce:
    """A folder of MIB modules. pysnmp compiles their source again for every engine."""

    _code: dict[str, tuple[Any, str]] = {}  # for all engines; at worst two threads compile the same

    def __init__(self, source: Any) -> None:
        self._source = source

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)

    def init(self) -> _CompiledOnce:
        return self

    def read(self, name: str) -> tuple[Any, str]:
        path = self._source.fullPath(name)
        if path not in self._code:
            self._code[path] = self._source.read(name)
        return self._code[path]


def new_engine() -> SnmpEngine:
    """The engine for one check; the caller closes its dispatcher."""
    builder = MibBuilder()
    sources = [_CompiledOnce(source) for source in builder.getMibSources()]
    builder.setMibSources(*sources)
    with _safe_engine_construction():
        engine = SnmpEngine(msgAndPduDsp=MsgAndPduDispatcher(MibInstrumController(builder)))
    builder.setMibCompiler(_NoMibCompiler(), "")
    builder.setMibSources(*sources)  # without the folder for compiled files
    return engine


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
        "ruijie", "rgos", "zte", "zxr10", "maipu", "sangfor", "hillstone",
        "topsec", "qianxin", "legendsec", "venustech", "dptech",
        "juniper", "arista", "mikrotik", "fortigate", "firewall", "router",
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


def _incomplete(engine: Any) -> bool:
    """Whether the device stopped answering during a walk, so that rows are missing."""
    return bool(engine.getUserContext(_SILENT))


@dataclass(frozen=True)
class WalkResult:
    """The rows of one column and whether that is all of them. ``complete``: the table was read to its
    end; ``no_such``: the device says there is none; ``truncated``: there may be more; ``timeout`` and
    ``error``: it broke off, with the rows until then; ``not_asked``: nothing was sent, because the device
    had stopped answering before or the time for all tables was over."""

    rows: list[tuple[tuple[int, ...], Any]]
    status: Literal["complete", "truncated", "timeout", "error", "no_such", "not_asked"]
    error_msg: str = ""


@dataclass(frozen=True)
class GetResult:
    """One value; it is None unless ``status`` is ok. The states are those of WalkResult."""

    value: Any
    status: Literal["ok", "no_such", "timeout", "error", "not_asked"]
    error_msg: str = ""


def _describe(auth: Any, error: Any) -> str:
    text = error.prettyPrint() if hasattr(error, "prettyPrint") else str(error)
    return _redact(text or type(error).__name__, *(str(getattr(auth, name, None) or "") for name in ("communityName", "authKey", "privKey")))


def _is_timeout(error_indication: Any) -> bool:
    return "timeout" in str(error_indication).lower()


def extend_engine_deadline(engine: Any, extra_seconds: float) -> None:
    """Give the walks of this check more time, for a pause between two samples. Before the first walk
    the time has not begun, and there is nothing to extend."""
    deadline = engine.getUserContext(_DEADLINE)
    if deadline is not None and extra_seconds > 0:
        engine.setUserContext(**{_DEADLINE: deadline + extra_seconds})


async def _walk(
    engine: Any, auth: Any, transport: Any, context: Any, base_oid: str, *, max_rows: int, allow_bulk: bool = True,
) -> WalkResult:
    """See ``_walk_column``. A table that ends within the last answer may have a few more than max_rows."""
    base_tuple = tuple(int(part) for part in base_oid.split("."))
    results: list[tuple[tuple[int, ...], Any]] = []
    if _incomplete(engine):
        return WalkResult(results, "not_asked", "设备此前已停止响应")
    if engine.getUserContext(_DEADLINE) is None:
        engine.setUserContext(**{_DEADLINE: time.monotonic() + _WALK_SECONDS})
    bulk = allow_bulk and getattr(auth, "mpModel", 1) != 0 and not engine.getUserContext(_NO_BULK)
    current = base_tuple
    asked = False
    while len(results) < max_rows:
        if time.monotonic() > engine.getUserContext(_DEADLINE):
            engine.setUserContext(**{_SILENT: True})
            return WalkResult(results, "timeout" if asked else "not_asked", "已超出本次采集的遍历时间")
        start = ObjectType(ObjectIdentity(".".join(str(part) for part in current)))
        asked = True
        if bulk:
            answer = await bulkCmd(engine, auth, transport, context, 0, _BULK_ROWS, start, lookupMib=False)
        else:
            answer = await nextCmd(engine, auth, transport, context, start, lookupMib=False)
        error_indication, error_status, _error_index, table = answer
        if error_indication or error_status or not table:
            if bulk:
                bulk = False
                engine.setUserContext(**{_NO_BULK: True})
                continue
            if _is_timeout(error_indication):
                engine.setUserContext(**{_SILENT: True})
                return WalkResult(results, "timeout", _describe(auth, error_indication))
            if not error_indication and error_status and int(error_status) == _NO_SUCH_NAME:  # how SNMP v1 says "the end"
                return WalkResult(results, "complete" if results else "no_such")
            return WalkResult(results, "error", _describe(auth, error_indication or error_status or "设备返回了空响应"))
        for row in table:  # a table: rows of columns, and one column was asked for
            oid, value = row[0]
            oid_tuple = tuple(int(part) for part in oid)
            if oid_tuple[: len(base_tuple)] != base_tuple or isinstance(value, _END_MARKERS):
                return WalkResult(results, "complete" if results else "no_such")
            if oid_tuple <= current:
                return WalkResult(results, "error", "设备返回的 OID 没有递增")
            results.append((oid_tuple, value))
            current = oid_tuple
    return WalkResult(results[:max_rows], "truncated")


async def _walk_column(
    engine: Any, auth: Any, transport: Any, context: Any, base_oid: str, *, max_rows: int = _MAX_WALK_ROWS,
) -> list[tuple[tuple[int, ...], Any]]:
    """Walk a single MIB column, returning (oid_tuple, value) pairs within base_oid's subtree.

    Reads many rows per request (GETBULK), or one (GETNEXT) for SNMP v1 and for devices that do not
    answer GETBULK. A device that stops answering, or takes too long for all its tables together, is
    not asked for the rest: each column would wait for the timeout again. _incomplete() tells.
    """
    return (await _walk(engine, auth, transport, context, base_oid, max_rows=max_rows)).rows


async def walk_column_detailed(
    engine: Any, auth: Any, transport: Any, context: Any, base_oid: str, *, max_rows: int = _MAX_WALK_ROWS, allow_bulk: bool = True,
) -> WalkResult:
    """``_walk_column`` that also says how it ended. It never raises, and never returns more than
    ``max_rows``: whoever gets that many is told that there may be more."""
    try:
        result = await _walk(engine, auth, transport, context, base_oid, max_rows=max_rows, allow_bulk=allow_bulk)
    except Exception as error:
        return WalkResult([], "error", _describe(auth, error))
    return WalkResult(result.rows[:max_rows], "truncated") if len(result.rows) >= max_rows else result


async def get_one_detailed(engine: Any, auth: Any, transport: Any, context: Any, oid: str) -> GetResult:
    """Read one value. Like a walk it does not ask a device that has stopped answering; it never raises."""
    if _incomplete(engine):
        return GetResult(None, "not_asked", "设备此前已停止响应")
    deadline = engine.getUserContext(_DEADLINE)
    if deadline is not None and time.monotonic() > deadline:
        return GetResult(None, "not_asked", "已超出本次采集的遍历时间")
    try:
        error_indication, error_status, _error_index, var_binds = await getCmd(
            engine, auth, transport, context, ObjectType(ObjectIdentity(oid)), lookupMib=False,
        )
    except Exception as error:
        return GetResult(None, "error", _describe(auth, error))
    if _is_timeout(error_indication):
        engine.setUserContext(**{_SILENT: True})
        return GetResult(None, "timeout", _describe(auth, error_indication))
    if not error_indication and error_status and int(error_status) == _NO_SUCH_NAME:
        return GetResult(None, "no_such")
    if error_indication or error_status or not var_binds:
        return GetResult(None, "error", _describe(auth, error_indication or error_status or "设备返回了空响应"))
    value = var_binds[0][1]
    return GetResult(None, "no_such") if isinstance(value, _END_MARKERS) else GetResult(value, "ok")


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
                "name": snmp_name(descr) if descr is not None else f"Disk-{idx}",
                "percent": pct,
                "used_gb": used_gb,
                "total_gb": total_gb,
            })
    return disks


def evaluate_critical_ports(
    descrs_by_idx: dict[int, str], oper_by_idx: dict[int, int], critical_ports: list[str], *, complete: bool = True,
) -> tuple[dict[str, str], list[str]]:
    """Match configured critical port names against walked interface table.

    Of a table that was cut off (``complete=False``) a port that was read counts as always; one that
    is not there is "UNREAD" instead of missing, also where only a part of its name fits another.
    """
    if not critical_ports:
        return {}, []
    lower_to_state: dict[str, tuple[str, int]] = {}
    for idx, name in descrs_by_idx.items():
        if not complete and idx not in oper_by_idx:
            continue
        lower_to_state[name.strip().lower()] = (name.strip(), oper_by_idx.get(idx, 4))

    states: dict[str, str] = {}
    down_ports: list[str] = []
    for wanted in critical_ports:
        key = wanted.strip().lower()
        hit = lower_to_state.get(key)
        if hit is None and not complete:
            states[wanted] = "UNREAD"
            continue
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


_PORT_COUNTER_LOCK = threading.Lock()
_PORT_COUNTER_CACHE: dict[tuple[str, int], tuple[float, dict[int, tuple[int, int, int, int]]]] = {}


def _counter32_delta(prev_val: int, curr_val: int) -> int:
    delta = curr_val - prev_val
    if delta < 0:
        delta += 2 ** 32
    return delta


def compute_port_error_deltas(
    prev_map: dict[int, tuple[int, int, int, int]],
    curr_map: dict[int, tuple[int, int, int, int]],
    elapsed_seconds: float,
    descrs_by_idx: dict[int, str],
) -> dict[str, Any]:
    """Compute per-interface error & discard deltas and rates between two poll snapshots."""
    if not prev_map or not curr_map or elapsed_seconds <= 0:
        return {"errors_delta": 0, "discards_delta": 0, "hotspots": []}
    total_err = 0
    total_disc = 0
    hotspots: list[dict[str, Any]] = []
    for idx in set(prev_map) & set(curr_map):
        p_in_e, p_out_e, p_in_d, p_out_d = prev_map[idx]
        c_in_e, c_out_e, c_in_d, c_out_d = curr_map[idx]
        d_err = _counter32_delta(p_in_e, c_in_e) + _counter32_delta(p_out_e, c_out_e)
        d_disc = _counter32_delta(p_in_d, c_in_d) + _counter32_delta(p_out_d, c_out_d)
        # Ignore implausible single-poll spikes caused by device reboot/counter reset.
        if d_err > 10_000_000 or d_disc > 10_000_000:
            continue
        total_err += d_err
        total_disc += d_disc
        combined = d_err + d_disc
        if combined > 0:
            rate_min = round(combined * 60.0 / elapsed_seconds, 1)
            hotspots.append({
                "index": idx,
                "port": descrs_by_idx.get(idx, f"if-{idx}"),
                "errors_delta": d_err,
                "discards_delta": d_disc,
                "delta": combined,
                "rate_per_min": rate_min,
            })
    hotspots.sort(key=lambda item: (-item["delta"], item["port"]))
    return {"errors_delta": total_err, "discards_delta": total_disc, "hotspots": hotspots[:10]}


def evaluate_hardware_statuses(
    raw_rows: list[tuple[tuple[int, ...], Any]],
    ok_values: tuple[int, ...],
    component_label: str,
    absent_values: tuple[int, ...] = (),
) -> dict[str, Any] | None:
    """Evaluate walked fan/PSU integer status codes against expected normal codes."""
    if not raw_rows:
        return None
    ok_set = set(ok_values or (1,))
    total = 0
    ok_count = 0
    faults: list[str] = []
    for oid_tuple, raw_val in raw_rows:
        try:
            code = int(raw_val)
        except (ValueError, TypeError):
            continue
        if code in absent_values and code not in ok_set:
            continue
        total += 1
        if code in ok_set:
            ok_count += 1
        else:
            slot = oid_tuple[-1] if oid_tuple else total
            faults.append(f"{component_label}#{slot}(状态码 {code})")
    if total == 0:
        return None
    return {
        "component": component_label,
        "total": total,
        "ok": ok_count,
        "fault_count": len(faults),
        "faults": faults,
    }


def parse_ddm_power_values(
    raw_rows: list[tuple[tuple[int, ...], Any]],
    *,
    scale: float = 0.01,
) -> dict[int, float]:
    """Convert raw vendor DDM integer readings into dBm, discarding invalid sentinels."""
    result: dict[int, float] = {}
    factor = float(scale or 0.01)
    for oid_tuple, raw_val in raw_rows:
        if not oid_tuple:
            continue
        try:
            num = int(raw_val)
        except (ValueError, TypeError):
            continue
        # Common vendor sentinel values for 'no transceiver / unsupported' (e.g. -2147483648, 2147483647, -40000)
        if abs(num) > 100_000:
            continue
        dbm = round(num * factor, 2)
        if -45.0 <= dbm <= 15.0:
            result[oid_tuple[-1]] = dbm
    return result


def summarize_optical_ddm(
    rx_map: dict[int, float],
    tx_map: dict[int, float],
    *,
    low_rx_dbm: float = -20.0,
    name_map: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Combine Rx/Tx dBm readings into structured optical health data."""
    indices = sorted(set(rx_map) | set(tx_map))
    names = name_map or {}
    channels: list[dict[str, Any]] = []
    low_ports: list[dict[str, Any]] = []
    rx_values: list[float] = []
    for idx in indices:
        rx = rx_map.get(idx)
        tx = tx_map.get(idx)
        port_name = names.get(idx, f"Opt-{idx}")
        is_low = rx is not None and rx <= low_rx_dbm
        item = {
            "index": idx,
            "name": port_name,
            "rx_dbm": rx,
            "tx_dbm": tx,
            "low_rx": is_low,
        }
        channels.append(item)
        if rx is not None:
            rx_values.append(rx)
        if is_low:
            low_ports.append(item)
    return {
        "channels": channels,
        "min_rx_dbm": min(rx_values) if rx_values else None,
        "low_optical_ports": low_ports,
    }


async def _fetch_hardware_and_ddm(
    engine: Any,
    auth: Any,
    transport: Any,
    context: Any,
    profile: dict[str, Any],
    *,
    descrs_by_idx: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Gracefully collect vendor fan/PSU health and optical DDM Rx/Tx power."""
    absent = tuple(profile.get("absent_values", ()))
    fan_summary: dict[str, Any] | None = None
    for oid in profile.get("fan_status_oids", ()):
        rows = await _walk_column(engine, auth, transport, context, oid)
        fan_summary = evaluate_hardware_statuses(rows, tuple(profile.get("fan_ok_values", (1,))), "风扇", absent)
        if fan_summary is not None:
            break

    psu_summary: dict[str, Any] | None = None
    for oid in profile.get("psu_status_oids", ()):
        rows = await _walk_column(engine, auth, transport, context, oid)
        psu_summary = evaluate_hardware_statuses(rows, tuple(profile.get("psu_ok_values", (1,))), "电源", absent)
        if psu_summary is not None:
            break

    ddm_scale = float(profile.get("ddm_scale", 0.01) or 0.01)
    rx_map: dict[int, float] = {}
    for oid in profile.get("ddm_rx_oids", ()):
        rows = await _walk_column(engine, auth, transport, context, oid)
        rx_map = parse_ddm_power_values(rows, scale=ddm_scale)
        if rx_map:
            break
    tx_map: dict[int, float] = {}
    for oid in profile.get("ddm_tx_oids", ()):
        rows = await _walk_column(engine, auth, transport, context, oid)
        tx_map = parse_ddm_power_values(rows, scale=ddm_scale)
        if tx_map:
            break

    ddm_summary = summarize_optical_ddm(rx_map, tx_map, name_map=descrs_by_idx) if (rx_map or tx_map) else {
        "channels": [], "min_rx_dbm": None, "low_optical_ports": [],
    }
    issues: list[str] = []
    if fan_summary and fan_summary["faults"]:
        issues.extend(fan_summary["faults"])
    if psu_summary and psu_summary["faults"]:
        issues.extend(psu_summary["faults"])

    return {
        "fan": fan_summary,
        "psu": psu_summary,
        "hardware_issues": issues,
        "ddm": ddm_summary,
    }


async def _fetch_interface_table(
    engine: Any, auth: Any, transport: Any, context: Any, *, sample_bandwidth: bool = False,
) -> list[dict[str, Any]]:
    """Walk interface names, speeds, errors, discards, admin/oper statuses, and optional live bandwidth."""
    descrs = {oid[-1]: snmp_name(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_DESCR_BASE)}
    oper_raw = await _walk_column(engine, auth, transport, context, IF_OPER_STATUS_BASE)
    admin_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_ADMIN_STATUS_BASE)}
    speed_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_SPEED_BASE)}
    in_err_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_IN_ERRORS_BASE)}
    out_err_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_OUT_ERRORS_BASE)}
    in_disc_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_IN_DISCARDS_BASE)}
    out_disc_raw = {oid[-1]: val for oid, val in await _walk_column(engine, auth, transport, context, IF_OUT_DISCARDS_BASE)}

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
        discards = 0
        for raw_map in (in_disc_raw, out_disc_raw):
            if idx in raw_map:
                with contextlib.suppress(ValueError, TypeError):
                    discards += max(0, int(raw_map[idx]))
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
            "discards": discards,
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
    engine = new_engine()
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
            indication = str(error_indication)
            kind = TIMEOUT if "timeout" in indication.lower() else REFUSED
            return make_result(kind, error_msg=_redact(indication, *secrets), detail="")
        if error_status:
            return make_result(REFUSED, error_msg=_redact(error_status.prettyPrint(), *secrets), detail="")
        latency = round((time.perf_counter() - start) * 1000, 2)

        sys_descr = snmp_name(var_binds[0][1]) if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
        sys_name = snmp_name(var_binds[1][1]) if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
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

            descrs: dict[int, str] = {}
            wanted_ports = parse_critical_ports(critical_ports)
            if wanted_ports:
                descrs = {oid[-1]: snmp_name(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_DESCR_BASE)}
                port_states, down_ports = evaluate_critical_ports(
                    descrs, oper_by_idx, wanted_ports, complete=not _incomplete(engine))
                unread = [name for name, state in port_states.items() if state == "UNREAD"]
                if unread:
                    metrics["critical_ports_unread"] = unread
                metrics["critical_port_states"] = port_states
                if down_ports:
                    metrics["critical_ports_down"] = down_ports
                    detail_parts.append(f"关键口异常：{'、'.join(down_ports)}")

            # Collect port error/discard delta rates on real SNMP agents (full 4-OID response).
            if len(var_binds) >= 4 and oper_by_idx:
                in_err_map = {oid[-1]: int(v) for oid, v in await _walk_column(engine, auth, transport, context, IF_IN_ERRORS_BASE) if str(v).isdigit()}
                out_err_map = {oid[-1]: int(v) for oid, v in await _walk_column(engine, auth, transport, context, IF_OUT_ERRORS_BASE) if str(v).isdigit()}
                in_disc_map = {oid[-1]: int(v) for oid, v in await _walk_column(engine, auth, transport, context, IF_IN_DISCARDS_BASE) if str(v).isdigit()}
                out_disc_map = {oid[-1]: int(v) for oid, v in await _walk_column(engine, auth, transport, context, IF_OUT_DISCARDS_BASE) if str(v).isdigit()}
                curr_counters = {
                    idx: (in_err_map.get(idx, 0), out_err_map.get(idx, 0), in_disc_map.get(idx, 0), out_disc_map.get(idx, 0))
                    for idx in oper_by_idx
                }
                now_mono = time.monotonic()
                cache_key = (address, port)
                prev_entry = None
                if not _incomplete(engine):  # a missing counter would pass for one that started again
                    with _PORT_COUNTER_LOCK:
                        prev_entry = _PORT_COUNTER_CACHE.get(cache_key)
                        _PORT_COUNTER_CACHE[cache_key] = (now_mono, curr_counters)
                if prev_entry is not None:
                    prev_ts, prev_counters = prev_entry
                    if not descrs and any(curr_counters.get(i) != prev_counters.get(i) for i in curr_counters):
                        descrs = {oid[-1]: snmp_name(val) for oid, val in await _walk_column(engine, auth, transport, context, IF_DESCR_BASE)}
                    delta_info = compute_port_error_deltas(prev_counters, curr_counters, now_mono - prev_ts, descrs)
                    metrics["port_errors_delta"] = delta_info["errors_delta"]
                    metrics["port_discards_delta"] = delta_info["discards_delta"]
                    if delta_info["hotspots"]:
                        metrics["port_error_hotspots"] = delta_info["hotspots"]
                        total_bad = delta_info["errors_delta"] + delta_info["discards_delta"]
                        if total_bad > 0:
                            detail_parts.append(f"错/丢包 +{total_bad}")

            # Collect switch-level CPU/Mem/Temp, fan/PSU hardware status, and optical DDM via vendor profile.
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

                hw_ddm = await _fetch_hardware_and_ddm(engine, auth, transport, context, profile, descrs_by_idx=descrs)
                if hw_ddm["hardware_issues"]:
                    metrics["hardware_issues"] = hw_ddm["hardware_issues"]
                    detail_parts.append(f"硬件异常({len(hw_ddm['hardware_issues'])})")
                if hw_ddm["ddm"]["min_rx_dbm"] is not None:
                    metrics["min_rx_dbm"] = hw_ddm["ddm"]["min_rx_dbm"]
                if hw_ddm["ddm"]["low_optical_ports"]:
                    metrics["low_optical_ports"] = hw_ddm["ddm"]["low_optical_ports"]
                    detail_parts.append(f"低光功率 {hw_ddm['ddm']['min_rx_dbm']:.1f}dBm")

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
            if profile["id"] != "generic" and profile.get("category") in ("bmc", "custom"):
                hw_ddm = await _fetch_hardware_and_ddm(engine, auth, transport, context, profile)
                if hw_ddm["hardware_issues"]:
                    metrics["hardware_issues"] = hw_ddm["hardware_issues"]
                    detail_parts.append(f"硬件异常({len(hw_ddm['hardware_issues'])})")

        if _incomplete(engine):
            detail_parts.append("设备中途停止应答，数据不完整")
        return make_result(OK, latency=latency, detail="，".join(detail_parts), metrics=metrics)
    except Exception as error:
        text = str(error)
        kind = DNS_FAIL if "transport address" in text.lower() or isinstance(error, socket.gaierror) else INTERNAL
        return make_result(kind, error_msg=_redact(text, *secrets), detail="")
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
    engine = new_engine()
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

        sys_descr = snmp_name(var_binds[0][1]) if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
        sys_name = snmp_name(var_binds[1][1]) if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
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
            "fan_status": None,
            "psu_status": None,
            "hardware_issues": [],
            "optical_ddm": [],
        }
        if device_role in ("switch", "other"):
            data["interfaces"] = await _fetch_interface_table(engine, auth, transport, context, sample_bandwidth=True)
            if_name_map = {int(i["index"]): str(i["name"]) for i in data["interfaces"]}
            if profile["id"] != "generic":
                data["cpu_percent"] = await _fetch_vendor_metric(engine, auth, transport, context, profile["cpu_oids"], min_val=0, max_val=100)
                data["mem_percent"] = await _fetch_vendor_metric(engine, auth, transport, context, profile["mem_oids"], min_val=0, max_val=100)
                data["temp_c"] = await _fetch_vendor_metric(engine, auth, transport, context, profile["temp_oids"], min_val=1, max_val=140)
                hw_ddm = await _fetch_hardware_and_ddm(engine, auth, transport, context, profile, descrs_by_idx=if_name_map)
                data["fan_status"] = hw_ddm["fan"]
                data["psu_status"] = hw_ddm["psu"]
                data["hardware_issues"] = hw_ddm["hardware_issues"]
                data["optical_ddm"] = hw_ddm["ddm"]["channels"]
        if device_role in ("server", "other"):
            if data["cpu_percent"] is None:
                data["cpu_percent"] = await _fetch_cpu_percent(engine, auth, transport, context)
            if data["mem_percent"] is None:
                data["mem_percent"] = await _fetch_memory_percent(engine, auth, transport, context)
            data["disks"] = await _fetch_disks(engine, auth, transport, context)
            if profile["id"] != "generic" and data["fan_status"] is None and data["psu_status"] is None:
                hw_ddm = await _fetch_hardware_and_ddm(engine, auth, transport, context, profile)
                data["fan_status"] = hw_ddm["fan"]
                data["psu_status"] = hw_ddm["psu"]
                data["hardware_issues"] = hw_ddm["hardware_issues"]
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
        return make_result(INTERNAL, error_msg=_redact(str(error), community, v3_auth_key, v3_priv_key), detail="")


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
        engine = new_engine()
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
            sys_descr = snmp_name(var_binds[0][1]) if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
            sys_name = snmp_name(var_binds[1][1]) if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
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

    try:
        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(addresses))), thread_name_prefix="snmp-discover") as pool:
            futures = [pool.submit(worker, addr) for addr in addresses]
            for fut in futures:
                if stop_event and stop_event.is_set():
                    break
                item = fut.result()
                if item is not None:
                    found.append(item)
    finally:
        # The dialog polls until "done"; a probe that raises must not leave
        # it scanning forever.
        if result_queue is not None:
            result_queue.put({"done": True})
    return found


def snmp_name(value: Any) -> str:
    """A name or description as people wrote it. prettyPrint() shows anything but ASCII as 0x…:
    Chinese names (UTF-8, or GBK on older devices) and those Windows ends with a zero byte."""
    try:
        raw = bytes(value).strip(b"\x00 \r\n\t")
    except (TypeError, ValueError):
        return _snmp_text(value)
    for encoding in ("utf-8", "gbk"):
        with contextlib.suppress(UnicodeDecodeError):
            decoded = " ".join(raw.decode(encoding).split())  # one line: it becomes part of messages
            if decoded.isprintable():
                return decoded
    return _snmp_text(value)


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
            txt = snmp_name(val)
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
            slot["remote_sys_name"] = snmp_name(val)
    for oid_tuple, val in rem_port_ids:
        slot = _slot(oid_tuple)
        if slot is not None and not slot["remote_port"]:
            slot["remote_port"] = _snmp_text(val)
    for oid_tuple, val in rem_port_descs:
        slot = _slot(oid_tuple)
        txt = snmp_name(val)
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
    engine = new_engine()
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
        sys_name = snmp_name(sys_name_val) if sys_name_val is not None else ""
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


async def _probe_oid_profile_async(
    address: str,
    profile: dict[str, Any],
    *,
    port: int = 161,
    version: str = "v2c",
    community: str = "public",
    timeout: float = 3.0,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> dict[str, Any]:
    """Live-test a custom OID profile against an SNMP device and report each metric reading."""
    secrets = (community, v3_auth_key, v3_priv_key)
    engine = new_engine()
    try:
        auth = build_snmp_auth(
            version=version, community=community,
            v3_user=v3_user, v3_auth_proto=v3_auth_proto, v3_auth_key=v3_auth_key,
            v3_priv_proto=v3_priv_proto, v3_priv_key=v3_priv_key,
        )
        transport = UdpTransportTarget((address, port), timeout=timeout, retries=1)
        context = ContextData()
        err_ind, err_stat, _idx, var_binds = await getCmd(
            engine, auth, transport, context,
            ObjectType(ObjectIdentity(SYS_DESCR_OID)),
            ObjectType(ObjectIdentity(SYS_NAME_OID)),
            ObjectType(ObjectIdentity(SYS_OBJECT_ID_OID)),
            lookupMib=False,
        )
        if err_ind:
            return {"ok": False, "error": _redact(str(err_ind), *secrets)}
        if err_stat:
            return {"ok": False, "error": _redact(err_stat.prettyPrint(), *secrets)}
        sys_descr = snmp_name(var_binds[0][1]) if len(var_binds) > 0 and not isinstance(var_binds[0][1], _END_MARKERS) else ""
        sys_name = snmp_name(var_binds[1][1]) if len(var_binds) > 1 and not isinstance(var_binds[1][1], _END_MARKERS) else ""
        sys_oid = var_binds[2][1].prettyPrint() if len(var_binds) > 2 and not isinstance(var_binds[2][1], _END_MARKERS) else ""

        cpu = await _fetch_vendor_metric(engine, auth, transport, context, tuple(profile.get("cpu_oids", ())), min_val=0, max_val=100)
        mem = await _fetch_vendor_metric(engine, auth, transport, context, tuple(profile.get("mem_oids", ())), min_val=0, max_val=100)
        temp = await _fetch_vendor_metric(engine, auth, transport, context, tuple(profile.get("temp_oids", ())), min_val=1, max_val=140)
        hw_ddm = await _fetch_hardware_and_ddm(engine, auth, transport, context, profile)
        return {
            "ok": True,
            "sys_name": sys_name,
            "sys_descr": sys_descr,
            "sys_object_id": sys_oid,
            "cpu": cpu,
            "mem": mem,
            "temp": temp,
            "fan": hw_ddm["fan"],
            "psu": hw_ddm["psu"],
            "ddm_count": len(hw_ddm["ddm"]["channels"]),
            "min_rx_dbm": hw_ddm["ddm"]["min_rx_dbm"],
        }
    except Exception as error:
        return {"ok": False, "error": _redact(str(error), *secrets)}
    finally:
        engine.closeDispatcher()


def probe_oid_profile(
    address: str,
    profile: dict[str, Any],
    *,
    port: int = 161,
    version: str = "v2c",
    community: str = "public",
    timeout: float = 3.0,
    v3_user: str = "",
    v3_auth_proto: str = "SHA",
    v3_auth_key: str = "",
    v3_priv_proto: str = "AES",
    v3_priv_key: str = "",
) -> dict[str, Any]:
    """Synchronously test a custom OID profile against one live SNMP device."""
    try:
        return asyncio.run(
            _probe_oid_profile_async(
                address, profile, port=port, version=version, community=community, timeout=timeout,
                v3_user=v3_user, v3_auth_proto=v3_auth_proto, v3_auth_key=v3_auth_key,
                v3_priv_proto=v3_priv_proto, v3_priv_key=v3_priv_key,
            )
        )
    except Exception as error:  # pragma: no cover
        return {"ok": False, "error": _redact(str(error), community, v3_auth_key, v3_priv_key)}
