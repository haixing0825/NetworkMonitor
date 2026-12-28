"""Asks one device for the SNMP inspection: only reads, only what was confirmed, and only now.

What comes out is a row for ``snmp_inspection_items``. Every value was measured within this call; what
could not be measured says so (``missing``), and is neither zero nor what it was before. The regular
check is never used, and its counters are left alone.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import socket
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any

from pysnmp.hlapi.asyncio import ContextData, UdpTransportTarget

from app.core import snmp_check
from app.core.desktop_alert import as_bool
from app.core.result_gate import held
from app.core.result_kinds import DNS_FAIL, INTERNAL, REFUSED, TIMEOUT
from app.core.snmp_check import WalkResult, extend_engine_deadline, get_one_detailed, walk_column_detailed
from app.core.snmp_inspection.readonly_guard import evaluate_readonly_status, verify_matched_profile_approved
from app.core.snmp_profiles import match_vendor_profile
from app.utils.database import MonitorDatabase

_logger = logging.getLogger("network_monitor.snmp_inspection")

DEVICE_LIMIT_SECONDS = 45.0
LEASE_WAIT_SECONDS = 30.0  # at most, for a regular check of the device to end
SNMP_TIMEOUT_SECONDS = 3.0
_WATCH_SECONDS = 0.25  # how soon a pause or the end of the program is noticed
_LISTED_PORTS = 20

IF_HC_IN_OCTETS_BASE = "1.3.6.1.2.1.31.1.1.1.6"
IF_HC_OUT_OCTETS_BASE = "1.3.6.1.2.1.31.1.1.1.10"
_ERROR_BASES = (snmp_check.IF_IN_ERRORS_BASE, snmp_check.IF_OUT_ERRORS_BASE)
_DISCARD_BASES = (snmp_check.IF_IN_DISCARDS_BASE, snmp_check.IF_OUT_DISCARDS_BASE)

ALWAYS = ("identity", "uptime")
METRIC_GROUPS = (*ALWAYS, "resources", "temperature", "critical_ports", "hardware", "bandwidth", "port_quality", "optical_ddm")
ROLE_APPLICABLE_METRICS: dict[str, frozenset[str]] = {
    "switch": frozenset(METRIC_GROUPS),
    "server": frozenset({"identity", "uptime", "resources", "temperature", "hardware"}),
    "other": frozenset(ALWAYS),  # and what the matched template covers
}
_TEMPLATE_COVERS = {
    "resources": ("cpu_oids", "mem_oids"), "temperature": ("temp_oids",), "hardware": ("fan_status_oids", "psu_status_oids"),
    "optical_ddm": ("ddm_rx_oids", "ddm_tx_oids"),
}
NOTHING_APPLIES = "无适用巡检指标，请核对设备角色或模板"

_THRESHOLDS = {  # metric: (setting, default, tag)
    "cpu": ("snmp_cpu_threshold", 90, "cpu_high"), "mem": ("snmp_mem_threshold", 90, "mem_high"),
    "disk": ("snmp_disk_threshold", 90, "disk_high"), "temperature": ("snmp_temp_threshold", 75, "temperature_high"),
}
_USM_ERRORS = ("authentic", "digest", "crypt", "cipher", "username", "securityname", "securitylevel", "authprotocol", "privprotocol",
               "timewindow", "groupname")

_VRP_VERSION = re.compile(r"\bV\d{3}R\d{3}[A-Z0-9]*")
_VERSION = re.compile(r"\bVersion\s+(\d[\w.()\-]*)(?:,?\s+Release\s+([\w.]+))?")
_LINUX = re.compile(r"\ALinux \S+ (\d\S*)")
_WINDOWS = re.compile(r"Windows Version (\d[\d.]*)")
_CISCO_IMAGE = re.compile(r"\(([A-Z0-9]+)-[A-Z0-9_]+-M\)")
_MODEL = re.compile(r"(?<![\w.\-])((?:RG-|WS-|ZXR10 )?(?:CE|AR|NE|USG|MSR|S|C|N)\d{3,5}[A-Z0-9]*(?:-[A-Z0-9]+)*)(?![\w.])")


class _Superseded(Exception):
    """Monitoring was paused, the computer slept, the target was changed, or the program ends."""


class _Failed(Exception):
    def __init__(self, kind: str, text: str, status: str = "failed") -> None:
        super().__init__(text)
        self.kind, self.status = kind, status


def target_ref(target: dict[str, Any]) -> str:
    """What confirmations, plans and results know a target by; it survives another name or address."""
    return str(target.get("check_id") or "") or MonitorDatabase.target_key(target)


def new_item(target: dict[str, Any], status: str, *, error_kind: str = "", error_msg: str = "") -> dict[str, Any]:
    """A row about a device of which nothing is known (yet)."""
    now = datetime.now().isoformat(timespec="seconds")
    return {
        "target_ref": target_ref(target), "asset_id": str(target.get("asset_id") or ""), "target_key": MonitorDatabase.target_key(target),
        "target_name": str(target["name"]), "display_name": str(target["name"]), "target_group": str(target.get("group") or "默认"),
        "target_addr": str(target["address"]), "device_role": str(target.get("device_role") or "other"), "collection_status": status,
        "conclusion": "", "tags_json": [], "in_maintenance": 0, "started_at": now, "finished_at": now, "latency_ms": None,
        "uptime_ticks": None, "error_kind": error_kind, "error_msg": error_msg, "metrics_json": {}, "diff_json": {},
    }


def superseded_item(target: dict[str, Any]) -> dict[str, Any]:
    return new_item(target, "cutoff_incomplete", error_kind="superseded", error_msg="采集期间监控暂停、电脑休眠或目标已更改，本次结果作废")


def cutoff_item(target: dict[str, Any]) -> dict[str, Any]:
    return new_item(target, "cutoff_incomplete", error_kind="cutoff", error_msg="到达汇总截止时间，采集未完成")


def parse_model_version(sys_descr: str) -> tuple[str, str]:
    """Model and version where the description names them in a known way, else empty. The description
    itself is not kept: it may hold anything."""
    system = next((f"{name} {found.group(1)}" for name, pattern in (("Linux", _LINUX), ("Windows", _WINDOWS))
                   if (found := pattern.search(sys_descr))), "")
    if system:
        return "", system
    model = _CISCO_IMAGE.search(sys_descr) or _MODEL.search(sys_descr)
    vrp, version = _VRP_VERSION.search(sys_descr), _VERSION.search(sys_descr)
    text = vrp.group() if vrp else " Release ".join(part for part in version.groups() if part) if version else ""
    return model.group(1) if model else "", text


def find_port(wanted: str, names: dict[int, str], *, complete: bool) -> tuple[str, int | None]:
    """(``hit``, index), or ``MISSING``, ``AMBIGUOUS`` or ``UNREAD`` without one.

    A part of a name will do if it fits only one port and does not cut a number in two: "1/0/2" is
    neither "1/0/20" nor "11/0/2". In a table that was cut off another one might fit, too.
    """
    key = wanted.strip().lower()
    lowered = {index: name.strip().lower() for index, name in names.items()}
    hits = [index for index, name in lowered.items() if name == key]
    if not hits and not complete:
        return "UNREAD", None
    if not hits:
        begin = r"(?<![0-9])" if key[:1].isdigit() else ""
        end = r"(?![0-9]|[/.:][0-9])" if key[-1:].isdigit() else ""
        part = re.compile(begin + re.escape(key) + end)
        hits = [index for index, name in lowered.items() if part.search(name)]
    if len(hits) == 1:
        return "hit", hits[0]
    return ("AMBIGUOUS" if hits else "MISSING"), None


def _metric(state: str, value: Any = None, **more: Any) -> dict[str, Any]:
    return {"state": state, "value": value, **more}


def _numbers(rows: Iterable[tuple[tuple[int, ...], Any]]) -> dict[int, int]:
    found = {}
    for name, value in rows:
        with contextlib.suppress(TypeError, ValueError):
            found[name[-1]] = int(value)
    return found


def _broke_off(*results: WalkResult) -> bool:
    return any(result.status not in ("complete", "no_such") for result in results)


def _limit(settings: dict[str, Any], key: str, default: int) -> float:
    try:
        return max(0.0, float(settings.get(key, default) or 0))
    except (TypeError, ValueError):
        return float(default)


class _Device:
    """One conversation with one device."""

    def __init__(self, target: dict[str, Any], groups: list[str], settings: dict[str, Any], interval: float) -> None:
        self.target, self.groups, self.settings, self.interval = target, groups, settings, interval
        self.role = str(target.get("device_role") or "other")
        self.version = str(target.get("snmp_version") or "v2c").lower()
        self.metrics: dict[str, Any] = {}
        self.latency_ms: float | None = None
        self.uptime_ticks: int | None = None
        self.answered = False
        self._names: dict[int, str] = {}
        self._names_complete = False

    # ---------------------------------------------------------------- asking
    async def collect(self, custom_profiles: list[dict[str, Any]], confirmation: dict[str, Any] | None) -> None:
        engine = snmp_check.new_engine()
        try:
            auth = snmp_check.build_snmp_auth(
                version=self.version, community=str(self.target.get("snmp_community") or ""),
                v3_user=str(self.target.get("snmp_v3_user") or ""), v3_auth_proto=str(self.target.get("snmp_v3_auth_proto") or "SHA"),
                v3_auth_key=str(self.target.get("snmp_v3_auth_key") or ""), v3_priv_proto=str(self.target.get("snmp_v3_priv_proto") or "AES"),
                v3_priv_key=str(self.target.get("snmp_v3_priv_key") or ""))
            address = (str(self.target["address"]).strip(), int(self.target.get("snmp_port") or 161))
            self._with = (engine, auth, UdpTransportTarget(address, timeout=SNMP_TIMEOUT_SECONDS, retries=1), ContextData())
            profile = await self._who_is_it(custom_profiles)
            # Nothing but the system group has been asked for so far, and nothing else ever is without this.
            approved, reason = verify_matched_profile_approved(profile, confirmation)
            if not approved:
                raise _Failed("readonly_invalidated", reason, "skipped")
            await self._measure(profile)
        finally:
            engine.closeDispatcher()

    async def _get(self, oid: str) -> snmp_check.GetResult:
        return await get_one_detailed(*self._with, oid)

    async def _walk(self, base: str) -> WalkResult:
        return await walk_column_detailed(*self._with, base)

    async def _who_is_it(self, custom_profiles: list[dict[str, Any]]) -> dict[str, Any]:
        """The four values of the system group, and the template that fits."""
        begin = time.perf_counter()
        descr = await self._get(snmp_check.SYS_DESCR_OID)
        self.latency_ms = round((time.perf_counter() - begin) * 1000, 2)
        if descr.status in ("timeout", "error", "not_asked"):
            raise self._refused(descr)
        self.answered = True
        object_id = await self._get(snmp_check.SYS_OBJECT_ID_OID)
        uptime = await self._get(snmp_check.SYS_UPTIME_OID)
        name = await self._get(snmp_check.SYS_NAME_OID)
        if not any(result.status == "ok" for result in (descr, object_id, uptime, name)):
            raise _Failed(REFUSED, "设备没有提供 system 组信息，请核对 SNMP 访问权限")
        sys_descr = snmp_check.snmp_name(descr.value) if descr.status == "ok" else ""
        profile = match_vendor_profile(object_id.value.prettyPrint() if object_id.status == "ok" else "", sys_descr,
                                       custom_profiles=custom_profiles)
        model, version = parse_model_version(sys_descr)
        self.metrics["identity"] = _metric("ok", snmp_check.snmp_name(name.value) if name.status == "ok" else "",
                                           vendor=str(profile["label"]), model=model, version=version)
        with contextlib.suppress(TypeError, ValueError):
            self.uptime_ticks = int(uptime.value) if uptime.status == "ok" else None
        self.metrics["uptime"] = _metric("missing") if self.uptime_ticks is None else _metric(
            "ok", snmp_check.format_uptime(self.uptime_ticks), seconds=self.uptime_ticks // 100)
        return profile

    def _refused(self, result: snmp_check.GetResult) -> _Failed:
        if result.status != "error":
            return _Failed(TIMEOUT, self.timeout_text())
        words = result.error_msg.lower().replace(" ", "").replace("_", "")
        if self.version == "v3" and any(word in words for word in _USM_ERRORS):
            return _Failed("auth_failed", f"SNMPv3 认证或加密失败，请核对用户名、协议与密钥（{result.error_msg}）")
        return _Failed(REFUSED, f"设备拒绝了读取（{result.error_msg}）")

    def timeout_text(self) -> str:
        return "超时" if self.version == "v3" or self.answered else "超时（也可能是团体字错误）"

    async def _measure(self, profile: dict[str, Any]) -> None:
        applicable = ROLE_APPLICABLE_METRICS.get(self.role, ROLE_APPLICABLE_METRICS["other"])
        if self.role not in ("switch", "server"):
            applicable |= {group for group, fields in _TEMPLATE_COVERS.items() if any(profile.get(field) for field in fields)}
        wanted = [group for group in self.groups if group in applicable]
        for group in self.groups:
            if group not in applicable:
                names = ("cpu", "mem", "disk") if group == "resources" else (group,)
                self.metrics.update({name: _metric("unsupported") for name in names if name not in self.metrics})
        ports = snmp_check.parse_critical_ports(self.target.get("snmp_critical_ports"))
        if self.role == "switch" and (ports and "critical_ports" in wanted or {"bandwidth", "port_quality", "optical_ddm"} & set(wanted)):
            table = await self._walk(snmp_check.IF_DESCR_BASE)
            self._names = {name[-1]: snmp_check.snmp_name(value) for name, value in table.rows}
            self._names_complete = not _broke_off(table)
        if "critical_ports" in wanted:
            await self._critical_ports(ports)
        if "resources" in wanted:
            await self._resources(profile)
        if "temperature" in wanted:
            self.metrics["temperature"] = await self._highest(profile["temp_oids"], 1, 140, "℃")
        if "hardware" in wanted:
            await self._hardware(profile)
        if "optical_ddm" in wanted:
            await self._light(profile)
        if {"bandwidth", "port_quality"} & set(wanted):
            await self._sample("bandwidth" in wanted, "port_quality" in wanted, ports)

    # ---------------------------------------------------------------- measuring
    async def _critical_ports(self, wanted: list[str]) -> None:
        if not wanted:
            self.metrics["critical_ports"] = _metric("unsupported", reason="未配置关键口")
            return
        states: dict[str, str] = {}
        for port in wanted:
            found, index = find_port(port, self._names, complete=self._names_complete)
            if index is None:
                states[port] = found
                continue
            status = await self._get(f"{snmp_check.IF_OPER_STATUS_BASE}.{index}")
            code = _numbers([((index,), status.value)]).get(index) if status.status == "ok" else None
            states[self._names[index]] = (
                snmp_check._IF_STATUS_LABELS.get(code, str(code)) if code is not None
                else "MISSING" if status.status == "no_such" else "UNREAD")

        def those(*labels: str) -> list[str]:
            return [port for port, state in states.items() if state in labels]

        unread, missing = those("UNREAD"), those("MISSING", "AMBIGUOUS")
        read = [port for port in states if port not in unread and port not in missing]
        self.metrics["critical_ports"] = _metric(
            "ok" if read else "missing", states, down=[port for port in read if states[port] != "UP"], unread=unread, missing=missing,
            incomplete=bool(unread or missing))

    async def _highest(self, oids: Iterable[str], low: float, high: float, unit: str) -> dict[str, Any]:
        """The highest value of the first table that has a usable one."""
        incomplete = False
        for oid in oids:
            table = await self._walk(oid)
            broke_off = _broke_off(table)
            values = [value for value in _numbers(table.rows).values() if low <= value <= high]
            if values:
                return _metric("ok", round(float(max(values)), 1), unit=unit, **({"incomplete": True} if broke_off else {}))
            incomplete |= broke_off
        return _metric("missing" if incomplete else "unsupported", unit=unit)

    async def _resources(self, profile: dict[str, Any]) -> None:
        cpu = mem = disk = _metric("unsupported", unit="%")
        if self.role == "server":
            cpu, mem, disk = await self._host_resources()
        # What the template offers; for a server only where the host resources have nothing.
        if cpu["state"] == "unsupported":
            cpu = await self._highest(profile["cpu_oids"], 0, 100, "%")
        if mem["state"] == "unsupported":
            mem = await self._highest(profile["mem_oids"], 0, 100, "%")
        self.metrics.update(cpu=cpu, mem=mem, disk=disk)

    async def _host_resources(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        load = await self._walk(snmp_check.HR_PROCESSOR_LOAD_BASE)
        loads = [value for value in _numbers(load.rows).values() if 0 <= value <= 100]
        if _broke_off(load):
            cpu = _metric("missing", unit="%")  # the average of a part of the processors is no average
        else:
            cpu = _metric("ok", round(sum(loads) / len(loads), 1), unit="%") if loads else _metric("unsupported", unit="%")

        kinds = await self._walk(snmp_check.HR_STORAGE_TYPE_BASE)
        sizes, used = await self._walk(snmp_check.HR_STORAGE_SIZE_BASE), await self._walk(snmp_check.HR_STORAGE_USED_BASE)
        names = await self._walk(snmp_check.HR_STORAGE_DESCR_BASE)
        kind_of = {name[-1]: value.prettyPrint() for name, value in kinds.rows}
        size_of, used_of = _numbers(sizes.rows), _numbers(used.rows)
        name_of = {name[-1]: snmp_check.snmp_name(value) for name, value in names.rows}
        broke_off = _broke_off(kinds, sizes, used)

        def percents(kind: str) -> dict[int, float]:
            return {index: round(used_of[index] / size_of[index] * 100, 1) for index, found in kind_of.items()
                    if found == kind and size_of.get(index, 0) > 0 and used_of.get(index, -1) >= 0}

        memory, disks = percents(snmp_check.HR_STORAGE_RAM_TYPE), percents(snmp_check.HR_STORAGE_FIXED_DISK_TYPE)
        nothing = _metric("missing" if broke_off else "unsupported", unit="%")
        mem = _metric("ok", next(iter(memory.values())), unit="%") if memory else nothing
        disk = _metric("ok", max(disks.values()), unit="%", incomplete=broke_off, disks=[
            {"name": name_of.get(index) or f"Disk-{index}", "percent": percent} for index, percent in disks.items()]) if disks else nothing
        return cpu, mem, disk

    async def _hardware(self, profile: dict[str, Any]) -> None:
        parts: dict[str, Any] = {}
        incomplete = False
        for part, label in (("fan", "风扇"), ("psu", "电源")):
            for oid in profile.get(f"{part}_status_oids", ()):
                table = await self._walk(oid)
                incomplete |= _broke_off(table)
                found = snmp_check.evaluate_hardware_statuses(
                    table.rows, tuple(profile.get(f"{part}_ok_values", (1,))), label, tuple(profile.get("absent_values", ())))
                if found is not None:
                    parts[part] = found
                    break
        if parts:
            self.metrics["hardware"] = _metric("ok", parts, issues=[fault for found in parts.values() for fault in found["faults"]],
                                               incomplete=incomplete)
        else:
            self.metrics["hardware"] = _metric("missing" if incomplete else "unsupported")

    async def _light(self, profile: dict[str, Any]) -> None:
        maps: list[dict[int, float]] = []
        incomplete = False
        for field in ("ddm_rx_oids", "ddm_tx_oids"):
            found: dict[int, float] = {}
            for oid in profile.get(field, ()):
                table = await self._walk(oid)
                incomplete |= _broke_off(table)
                found = snmp_check.parse_ddm_power_values(table.rows, scale=float(profile.get("ddm_scale") or 0.01))
                if found:
                    break
            maps.append(found)
        if not maps[0]:  # what is sent says nothing about what arrives
            self.metrics["optical_ddm"] = _metric("missing" if incomplete else "unsupported")
            return
        limit = self.settings.get("snmp_ddm_low_rx_dbm", -20.0)
        try:
            limit = float(limit)
        except (TypeError, ValueError):
            limit = -20.0
        light = snmp_check.summarize_optical_ddm(*maps, low_rx_dbm=limit, name_map=self._names)
        self.metrics["optical_ddm"] = _metric(
            "ok", light["min_rx_dbm"], unit="dBm", threshold=limit, channels=light["channels"],
            low_ports=light["low_optical_ports"] if limit < 0 else [], incomplete=incomplete)

    async def _sample(self, bandwidth: bool, quality: bool, critical: list[str]) -> None:
        """Counters now and a moment later. Never mended: one that went down, or a table that was not
        read to its end both times, gives no rate."""
        if bandwidth and self.version == "v1":
            self.metrics["bandwidth"] = _metric("unsupported", reason="SNMP v1 没有 64 位计数器")
            bandwidth = False
        bases = [*((IF_HC_IN_OCTETS_BASE, IF_HC_OUT_OCTETS_BASE) if bandwidth else ()), *((*_ERROR_BASES, *_DISCARD_BASES) if quality else ())]
        first: dict[str, tuple[float, WalkResult]] = {}
        for base in bases:
            first[base] = time.monotonic(), await self._walk(base)
        state = {base: "ok" if table.status == "complete" else "unsupported" if table.status == "no_such" else "missing"
                 for base, (_begin, table) in first.items()}
        per_second: dict[str, dict[int, float | None]] = {base: {} for base in bases}
        seconds: list[float] = []
        if "ok" in state.values():
            extend_engine_deadline(self._with[0], self.interval)
            await asyncio.sleep(self.interval)
            for base in [base for base in bases if state[base] == "ok"]:
                begin, table = time.monotonic(), await self._walk(base)
                if table.status != "complete":
                    state[base] = "missing"
                    continue
                elapsed = begin - first[base][0]
                seconds.append(elapsed)
                before, after = _numbers(first[base][1].rows), _numbers(table.rows)
                for index in before.keys() | after.keys():
                    whole = index in before and index in after and after[index] >= before[index]
                    per_second[base][index] = (after[index] - before[index]) / elapsed if whole else None
        interval = round(sum(seconds) / len(seconds), 2) if seconds else self.interval

        def rows(used: Iterable[str]) -> tuple[str, dict[int, list[float]], list[str]]:
            """The state, the rates of each port in the order of ``used``, and the ports without."""
            there = [base for base in used if state[base] != "unsupported"]
            if not there:
                return "unsupported", {}, []
            if any(state[base] == "missing" for base in there):
                return "missing", {}, []
            whole, without = {}, []
            for index in sorted({index for base in there for index in per_second[base]}):
                rates = [per_second[base].get(index) if base in there else 0.0 for base in used]
                if any(rate is None for rate in rates):
                    without.append(self._port_name(index))
                else:
                    whole[index] = [rate for rate in rates if rate is not None]
            return "ok" if whole else "missing", whole, without

        if bandwidth:
            found, rates, without = rows((IF_HC_IN_OCTETS_BASE, IF_HC_OUT_OCTETS_BASE))
            if "unsupported" in (state[IF_HC_IN_OCTETS_BASE], state[IF_HC_OUT_OCTETS_BASE]) and found == "ok":
                found, rates = "missing", {}  # one direction is not the traffic of a port
            wanted = {name.strip().lower() for name in critical}
            ports = [{"port": self._port_name(index), "in_mbps": round(rate[0] * 8 / 1e6, 2), "out_mbps": round(rate[1] * 8 / 1e6, 2)}
                     for index, rate in rates.items()]
            ports.sort(key=lambda port: (port["port"].lower() not in wanted, -max(port["in_mbps"], port["out_mbps"])))
            self.metrics["bandwidth"] = _metric(found, ports[:_LISTED_PORTS + len(wanted)] if found == "ok" else None, unit="Mbps",
                                                ports=len(ports), interval_s=interval, missing_ports=without[:_LISTED_PORTS],
                                                incomplete=bool(without))
        if quality:
            found, rates, without = rows((*_ERROR_BASES, *_DISCARD_BASES))
            limit = _limit(self.settings, "snmp_port_error_threshold", 10)
            ports = [{"port": self._port_name(index), "errors_per_min": round((rate[0] + rate[1]) * 60, 1),
                      "discards_per_min": round((rate[2] + rate[3]) * 60, 1)} for index, rate in rates.items()]
            ports.sort(key=lambda port: -(port["errors_per_min"] + port["discards_per_min"]))
            bad = [port for port in ports if port["errors_per_min"] + port["discards_per_min"] > 0]
            self.metrics["port_quality"] = _metric(
                found, bad[:_LISTED_PORTS] if found == "ok" else None, unit="/min", threshold=limit, ports=len(ports), interval_s=interval,
                breached=[port["port"] for port in bad if limit and port["errors_per_min"] + port["discards_per_min"] >= limit],
                missing_ports=without[:_LISTED_PORTS], incomplete=bool(without))

    def _port_name(self, index: int) -> str:
        return self._names.get(index) or f"if-{index}"

    # ---------------------------------------------------------------- judging
    def conclude(self) -> tuple[str, list[str], str]:
        """The one conclusion, the tags, and what to look into if nothing was measured."""
        metrics, tags = self.metrics, []
        for name, (setting, default, tag) in _THRESHOLDS.items():
            metric, limit = metrics.get(name), _limit(self.settings, setting, default)
            if metric is not None and metric["state"] == "ok":
                metric["threshold"] = limit
                if limit and metric["value"] >= limit:
                    tags.append(tag)
        warning = bool(tags)
        ports = metrics.get("critical_ports", {})
        if metrics.get("port_quality", {}).get("breached"):
            tags.append("port_errors")
            warning = True
        if metrics.get("optical_ddm", {}).get("low_ports"):
            tags.append("low_optical_power")
            warning = True
        abnormal = bool(ports.get("down"))
        if abnormal:
            tags.insert(0, "critical_port_down")
        if metrics.get("hardware", {}).get("issues") and as_bool(self.settings.get("snmp_hardware_alert_enabled", True)):
            tags.insert(0, "hardware_fault")
            abnormal = True
        if ports.get("missing"):
            tags.append("critical_port_not_found")
        incomplete = any(metric["state"] == "missing" or metric.get("incomplete") for metric in metrics.values())
        if incomplete:
            tags.append("missing_metrics")
        business = [name for name in metrics if name not in ALWAYS]
        nothing = bool(business) and not any(metrics[name]["state"] == "ok" for name in business)
        if nothing:
            tags.append("no_metrics")
        conclusion = ("abnormal" if abnormal else "warning" if warning or ports.get("unread")
                      else "data_incomplete" if incomplete or nothing else "normal")
        return conclusion, tags, NOTHING_APPLIES if nothing and not incomplete else ""


async def _while_wanted(work: Awaitable[None], wanted: Callable[[], bool]) -> None:
    """``work``, given up as soon as nobody wants its result any more."""
    task = asyncio.ensure_future(work)
    try:
        while not (await asyncio.wait({task}, timeout=_WATCH_SECONDS))[0]:
            if not wanted():
                raise _Superseded
        task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def collect_target_inspection(
    target: dict[str, Any], *, plan: dict[str, Any], settings: dict[str, Any], confirmation: dict[str, Any] | None, hmac_key: bytes,
    current_custom_profiles: list[dict[str, Any]], monitor: Any, deadline_mono: float, gate_ticket: Any | None = None,
    dual_sample_interval_s: float = 2.0,
) -> dict[str, Any]:
    """The row of one device for ``snmp_inspection_items``; never raises.

    ``deadline_mono``: the cutoff of the batch, by ``time.monotonic()``. ``gate_ticket``: a ticket of
    the ``ResultGate`` (or something with its ``is_current`` and ``hold``); once it is worthless the
    device is not asked any further, and nothing it said counts. The device is borrowed from the regular
    checks for as long as it is asked.
    """
    begun = datetime.now().isoformat(timespec="seconds")

    def current() -> bool:
        return gate_ticket is None or gate_ticket.is_current()

    try:
        item = _collect(target, plan, settings, confirmation, hmac_key, current_custom_profiles, monitor, deadline_mono, current,
                        dual_sample_interval_s)
    except _Superseded:
        item = superseded_item(target)
    except _Failed as error:
        item = new_item(target, error.status, error_kind=error.kind, error_msg=str(error)[:300])
    except Exception as error:
        text = _without_secrets(target, str(error))
        unresolved = isinstance(error, socket.gaierror) or "transport address" in text.lower()
        if not unresolved:
            _logger.error("SNMP 巡检采集 %s 时出错（%s）：%s", target.get("name", "未知"), type(error).__name__, text)
        item = new_item(target, "failed", error_kind=DNS_FAIL if unresolved else INTERNAL,
                        error_msg="设备地址无法解析" if unresolved else f"采集出错：{text[:200]}")
    with held(gate_ticket) as valid:
        counts = valid
    if not counts and item["collection_status"] != "skipped":
        item = superseded_item(target)
    return {**item, "started_at": begun, "finished_at": datetime.now().isoformat(timespec="seconds")}


def _without_secrets(target: dict[str, Any], text: str) -> str:
    return snmp_check._redact(text, *(str(target.get(name) or "") for name in ("snmp_community", "snmp_v3_auth_key", "snmp_v3_priv_key")))


def _collect(
    target: dict[str, Any], plan: dict[str, Any], settings: dict[str, Any], confirmation: dict[str, Any] | None, hmac_key: bytes,
    custom_profiles: list[dict[str, Any]], monitor: Any, deadline: float, current: Callable[[], bool], interval: float,
) -> dict[str, Any]:
    allowed = evaluate_readonly_status(target, confirmation, hmac_key=hmac_key, current_custom_profiles=custom_profiles)
    if allowed["status"] != "confirmed":
        raise _Failed(f"readonly_{allowed['status']}", allowed["reason"], "skipped")
    if not current():
        raise _Superseded
    left = deadline - time.monotonic()
    if left <= 0:
        return cutoff_item(target)
    chosen = set(plan.get("metrics_json") or ())
    device = _Device(target, [group for group in METRIC_GROUPS if group in ALWAYS or group in chosen], settings, interval)
    with monitor.lease_target(target, timeout_s=min(LEASE_WAIT_SECONDS, left)) as lent:
        if not lent:
            raise _Failed("busy", "设备一直在被其他检测占用，未能采集", "cutoff_incomplete")
        if not current():
            raise _Superseded
        left = deadline - time.monotonic()
        if left <= 0:
            return cutoff_item(target)
        limit = min(DEVICE_LIMIT_SECONDS, left)
        try:
            asyncio.run(_limited(device, custom_profiles, confirmation, current, limit))
        except asyncio.TimeoutError:
            if left <= DEVICE_LIMIT_SECONDS:
                return cutoff_item(target)
            raise _Failed(TIMEOUT, f"{device.timeout_text()}：单台设备采集超过 {DEVICE_LIMIT_SECONDS:.0f} 秒上限") from None
    conclusion, tags, note = device.conclude()
    return {**new_item(target, "valid", error_msg=note), "conclusion": conclusion, "tags_json": tags, "latency_ms": device.latency_ms,
            "uptime_ticks": device.uptime_ticks, "metrics_json": device.metrics}


async def _limited(
    device: _Device, custom_profiles: list[dict[str, Any]], confirmation: dict[str, Any] | None, current: Callable[[], bool], limit: float,
) -> None:
    await asyncio.wait_for(_while_wanted(device.collect(custom_profiles, confirmation), current), timeout=limit)
