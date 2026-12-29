"""What an SNMP inspection says: the counts, the comparison with yesterday, and the texts for the robots.

Pure functions: no device, no network, no database. Text from devices and users only gets into a report
through ``_Text.clean``; the raw system description never does.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Literal

from app.core.snmp_inspection.readonly_guard import redact_ip_addresses

RESEND_PREFIX_RESERVE_BYTES = 80
CHANNEL_SEGMENT_LIMITS: dict[str, tuple[str, int]] = {
    "wechat": ("bytes", 3600), "dingtalk": ("chars", 3500), "feishu": ("chars", 3500), "custom": ("chars", 3500), "preview": ("chars", 3500),
}
COLLECTION_STATUSES = ("valid", "failed", "cutoff_incomplete", "skipped")
CONCLUSIONS = ("abnormal", "warning", "data_incomplete", "normal")
NOT_COMPARABLE = {"comparable": False, "note": "不可比"}
REBOOT_TOLERANCE_TICKS = 300 * 100
TICKS_WRAP = 2**32  # sysUpTime starts again after 497 days

DeliveryMode = Literal["suppressed_empty", "suppressed_normal", "all_normal_short", "summary", "detailed"]

METRIC_NAMES = {
    "identity": "设备信息", "uptime": "运行时长", "cpu": "CPU", "mem": "内存", "disk": "磁盘", "temperature": "温度", "critical_ports": "关键口",
    "hardware": "硬件状态", "bandwidth": "带宽", "port_quality": "错包/丢包", "optical_ddm": "光功率",
}
_LEVELS = ("cpu", "mem", "disk", "temperature")
_STATUS_NAMES = {"failed": "采集失败", "cutoff_incomplete": "未完成", "skipped": "跳过"}
_CONCLUSION_NAMES = {"abnormal": "异常", "warning": "预警", "data_incomplete": "数据不全", "normal": "正常"}
_ORDER = ("abnormal", "warning", "failed", "cutoff_incomplete", "data_incomplete", "skipped", "normal")
_SECTIONS = {"abnormal": "优先处理", "warning": "资源预警"}  # all others: to be looked into
_LISTED = 8


def compute_summary_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    """How many devices ended how. Raises ``AssertionError`` if a device would be lost or counted twice."""
    status = Counter(item["collection_status"] for item in items)
    conclusion = Counter(item["conclusion"] for item in items if item["collection_status"] == "valid")
    counts = {"planned": len(items), **{name: status[name] for name in COLLECTION_STATUSES}, **{name: conclusion[name] for name in CONCLUSIONS}}
    if counts["planned"] != sum(counts[name] for name in COLLECTION_STATUSES):
        raise AssertionError(f"巡检计数不一致：采集状态 {dict(status)}")
    if counts["valid"] != sum(counts[name] for name in CONCLUSIONS):
        raise AssertionError(f"巡检计数不一致：结论 {dict(conclusion)}")
    return counts


def _all_normal(counts: dict[str, int]) -> bool:
    return 0 < counts["planned"] == counts["normal"]


def decide_delivery_mode(counts: dict[str, int], *, report_mode: str, send_when_all_normal: bool) -> DeliveryMode:
    if not counts["valid"]:
        return "suppressed_empty"  # knowing nothing is not "all is well"
    if _all_normal(counts):
        return "all_normal_short" if send_when_all_normal else "suppressed_normal"
    return "detailed" if report_mode == "detailed" else "summary"


# --- yesterday ------------------------------------------------------------------------------------------

def _value(item: dict[str, Any], name: str) -> Any:
    metric = item["metrics_json"].get(name) or {}
    return metric.get("value") if metric.get("state") == "ok" else None


def _seconds_between(before: dict[str, Any], now: dict[str, Any]) -> float | None:
    try:  # timestamp() knows about daylight saving time
        return datetime.fromisoformat(now["started_at"]).timestamp() - datetime.fromisoformat(before["started_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _suspected_reboot(before: dict[str, Any], now: dict[str, Any], elapsed: float | None) -> bool | None:
    """Whether the uptime is behind what yesterday's would have become; None if that cannot be told."""
    if elapsed is None or before.get("uptime_ticks") is None or now.get("uptime_ticks") is None:
        return None
    expected = (int(before["uptime_ticks"]) + int(elapsed * 100)) % TICKS_WRAP
    lag = (expected - int(now["uptime_ticks"])) % TICKS_WRAP
    return REBOOT_TOLERANCE_TICKS < lag < TICKS_WRAP - REBOOT_TOLERANCE_TICKS  # just below the wrap: its clock is fast


def attach_yesterday_diffs(
    items: list[dict[str, Any]], prev_items: dict[str, dict[str, Any]], *, elapsed_seconds: float | None,
) -> list[dict[str, Any]]:
    """Copies of the items with ``diff_json``; a suspected reboot is a warning.

    ``prev_items``: yesterday's valid items of the same plan and time by ``target_ref``.
    ``elapsed_seconds``: the time between the two; None takes it from the items.
    """
    return [_with_diff(item, prev_items.get(item["target_ref"]), elapsed_seconds) for item in items]


def _with_diff(item: dict[str, Any], before: dict[str, Any] | None, elapsed: float | None) -> dict[str, Any]:
    if item["collection_status"] != "valid":
        return {**item, "diff_json": {}}
    if before is None:
        return {**item, "diff_json": dict(NOT_COMPARABLE)}
    rebooted = _suspected_reboot(before, item, _seconds_between(before, item) if elapsed is None else elapsed)
    diff: dict[str, Any] = {"comparable": True, "suspected_reboot": rebooted}
    for name in _LEVELS:
        now, then = _value(item, name), _value(before, name)
        if now is not None and then is not None:
            diff[name] = {"previous": then, "change": round(now - then, 1)}
    ports, earlier = _value(item, "critical_ports"), _value(before, "critical_ports")
    if ports is not None and earlier is not None:
        down, was_down = item["metrics_json"]["critical_ports"].get("down", ()), before["metrics_json"]["critical_ports"].get("down", ())
        diff["ports"] = {"new_down": [port for port in down if earlier.get(port) == "UP"], "still_down": [port for port in down if port in was_down],
                         "recovered": [port for port in was_down if ports.get(port) == "UP"]}
    changed = {**item, "diff_json": diff}
    if rebooted:
        changed["tags_json"] = [*item["tags_json"], "suspected_reboot"]
        if item["conclusion"] != "abnormal":
            changed["conclusion"] = "warning"
    return changed


# --- texts ----------------------------------------------------------------------------------------------

_HARMLESS = str.maketrans({"<": "＜", ">": "＞", "*": "＊", "`": "'"})


class _Text:
    """The words about devices, without addresses if those are to be hidden."""

    def __init__(self, hide_address: bool) -> None:
        self.hide = hide_address

    def clean(self, value: Any, limit: int = 40) -> str:
        """One line that neither calls people nor holds a link."""
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if self.hide:  # before it is cut, or a part of an address would stay
            text = redact_ip_addresses(text)
        text = text.translate(_HARMLESS).replace("](", "] (")
        return text if len(text) <= limit else text[:limit - 1] + "…"

    def some(self, values: Iterable[Any], unit: str = "个") -> str:
        names = [self.clean(value) for value in values]
        return "、".join(names[:_LISTED]) + (f" 等 {len(names)} {unit}" if len(names) > _LISTED else "")

    def name(self, item: dict[str, Any]) -> str:
        where = [self.clean(item["target_group"], 20)] if item["target_group"] else []
        if not self.hide and item["target_addr"]:
            where.append(self.clean(item["target_addr"], 60))
        if item.get("in_maintenance"):
            where.append("维护中")
        return f"**{self.clean(item['display_name'] or item['target_name'])}**" + (f"（{' · '.join(where)}）" if where else "")

    def findings(self, item: dict[str, Any]) -> list[str]:
        """What is wrong with a device or not known about it, the worst first."""
        if item["collection_status"] != "valid":
            return [f"{_STATUS_NAMES[item['collection_status']]}，{self.clean(item['error_msg'], 120) or '原因未知'}"]
        metrics, diff = item["metrics_json"], item["diff_json"]
        found = [*self._ports(metrics.get("critical_ports") or {}, diff.get("ports"))]
        issues = (metrics.get("hardware") or {}).get("issues")
        if issues:
            found.append(f"硬件 {self.some(issues, '项')}")
        found += [self._level(name, metrics[name], diff.get(name)) for name in _LEVELS if self._too_high(metrics.get(name))]
        found += self._quality(metrics.get("port_quality") or {})
        light = metrics.get("optical_ddm") or {}
        if light.get("low_ports"):
            weak = self.some(f"{port.get('port') or port.get('name') or '光口'} {port['rx_dbm']} dBm" for port in light["low_ports"])
            found.append(f"收光偏低 {weak}（阈值 {light['threshold']:g} dBm）")
        if diff.get("suspected_reboot"):
            found.append(f"疑似重启（已运行 {self.clean(_value(item, 'uptime')) or '时长未知'}）")
        for label, those in (("未取到", [name for name, metric in metrics.items() if metric["state"] == "missing"]),
                             ("部分未取到", [name for name, metric in metrics.items() if metric["state"] == "ok" and metric.get("incomplete")])):
            if those:
                found.append(f"{label}：{'、'.join(METRIC_NAMES.get(name, name) for name in those)}")
        if item["error_msg"]:
            found.append(self.clean(item["error_msg"], 120))
        if found and diff.get("comparable") is False:
            found.append("昨日不可比")
        return found

    def _ports(self, metric: dict[str, Any], diff: dict[str, list[str]] | None) -> list[str]:
        states, found = metric.get("value") or {}, []
        for port in metric.get("down", ())[:_LISTED]:
            since = "" if diff is None else ("（昨日正常，新增中断）" if port in diff["new_down"]
                                             else "（昨日已中断）" if port in diff["still_down"] else "（昨日未取到）")
            found.append(f"{self.clean(port)} {states[port]}{since}")
        if len(metric.get("down", ())) > _LISTED:
            found.append(f"共 {len(metric['down'])} 个关键口中断")
        if metric.get("unread"):
            found.append(f"关键口未读到 {self.some(metric['unread'])}")
        if metric.get("missing"):
            found.append(f"关键口未找到或不唯一 {self.some(metric['missing'])}")
        if diff and diff["recovered"]:
            found.append(f"{self.some(diff['recovered'])} 已恢复")
        return found

    @staticmethod
    def _too_high(metric: dict[str, Any] | None) -> bool:
        return bool(metric and metric["state"] == "ok" and metric.get("threshold") and metric["value"] >= metric["threshold"])

    @staticmethod
    def _level(name: str, metric: dict[str, Any], change: dict[str, float] | None) -> str:
        unit = metric.get("unit", "")
        against = f"，较昨日 {change['change']:+.1f}{' 个百分点' if unit == '%' else unit}" if change else ""
        return f"{METRIC_NAMES[name]} {metric['value']:g}{unit}（阈值 {metric['threshold']:g}{unit}{against}）"

    def _quality(self, metric: dict[str, Any]) -> list[str]:
        breached = set(metric.get("breached") or ())
        if not breached:
            return []
        ports = self.some(f"{port['port']} {port['errors_per_min'] + port['discards_per_min']:.1f}/分钟"
                          for port in metric["value"] if port["port"] in breached)
        return [f"错包/丢包 {ports}（阈值 {metric['threshold']:g}/分钟，{metric['interval_s']:g} 秒采样折算）"]

    def values(self, item: dict[str, Any]) -> str:
        """The measured values of a device in one line; none for a device that did not answer this time."""
        if item["collection_status"] != "valid":
            return ""
        metrics = item["metrics_json"]
        who = metrics.get("identity") or {}
        words = [self.clean(who.get(name)) for name in ("model", "version") if who.get(name)] or [self.clean(who.get("vendor"))]
        parts = [" ".join(word for word in words if word)]
        system_name = self.clean(_value(item, "identity"))
        if system_name and system_name != self.clean(item["display_name"]):
            parts.append(f"系统名 {system_name}")
        if _value(item, "uptime"):
            parts.append(f"运行 {self.clean(_value(item, 'uptime'))}")
        parts += [f"{METRIC_NAMES[name]} {_value(item, name):g}{metrics[name].get('unit', '')}" for name in _LEVELS if _value(item, name) is not None]
        ports = _value(item, "critical_ports")
        if ports:
            parts.append(f"关键口 {sum(state == 'UP' for state in ports.values())}/{len(ports)} UP")
        if _value(item, "hardware") and not metrics["hardware"].get("issues"):
            parts.append("硬件正常")
        busiest = _value(item, "bandwidth")
        if busiest:
            top = max(busiest, key=lambda port: max(port["in_mbps"], port["out_mbps"]))
            parts.append(f"最忙端口 {self.clean(top['port'])} 入 {top['in_mbps']:g} / 出 {top['out_mbps']:g} Mbps")
        if _value(item, "optical_ddm") is not None:
            parts.append(f"最低收光 {_value(item, 'optical_ddm'):g} dBm")
        return " · ".join(part for part in parts if part)


def _kind(item: dict[str, Any]) -> str:
    return item["conclusion"] if item["collection_status"] == "valid" else item["collection_status"]


def _clock(when: Any) -> str:
    return str(when or "")[11:16]


def _cut(text: str, budget: int, size: Callable[[str], int]) -> str:
    if size(text) <= budget:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if size(text[:middle] + "…") <= budget else (low, middle - 1)
    return text[:low] + "…"


def _pack(entries: list[tuple[str, str]], budgets: list[int], size: Callable[[str], int]) -> tuple[list[str], int]:
    """Lays (heading, text) into as many bodies as there are budgets, and says how many texts got a place.
    A heading stands above its first text and is repeated in the next body."""
    bodies: list[str] = []
    body, above, placed = "", "", 0
    for heading, text in entries:
        while len(bodies) < len(budgets):
            block = f"**{heading}**\n{text}\n" if heading and heading != above else f"{text}\n"
            if size(body + block) <= budgets[len(bodies)]:
                body, above, placed = body + block, heading, placed + 1
                break
            bodies.append(body)
            body, above = "", ""
        else:
            break
    if len(bodies) < len(budgets) and body:
        bodies.append(body)
    return bodies, placed


def render_report_segments(
    run: dict[str, Any], items: list[dict[str, Any]], *, channel: str, report_mode: str, hide_address: bool, max_segments: int = 6,
) -> list[dict[str, Any]]:
    """The report as at most ``max_segments`` messages, each with room for the header of a resend.

    What does not fit is counted in the last one. The normal devices are the first to go.
    """
    unit, limit = CHANNEL_SEGMENT_LIMITS[channel]
    budget = limit - RESEND_PREFIX_RESERVE_BYTES
    max_segments = max(1, max_segments)

    def size(text: str) -> int:
        return len(text.encode("utf-8")) if unit == "bytes" else len(text)

    words, counts = _Text(hide_address), compute_summary_counts(items)
    plan = words.clean(run.get("plan_name")) or "SNMP 巡检"
    scope = words.clean((run.get("config_snapshot_json") or {}).get("scope_label")) or "全部设备"
    times = f"{_clock(run.get('started_at'))}–{_clock(run.get('finished_at') or run.get('started_at'))}"
    if _all_normal(counts):
        return _segments(channel, "all_normal_short", [(f"网哨 · {plan}", (
            f"{scope}{plan}完成，{counts['planned']} 台全部采集成功，未发现已配置项目异常，关键口无新增中断。采集时间 {times}。"))])

    title = f"网哨 · {plan} ｜ {scope} ｜ {times}"
    day = f"日期 {run['plan_date']}" if run.get("plan_date") else ""
    head = "\n".join((
        f"计划 {counts['planned']} 台｜有效 {counts['valid']}｜失败 {counts['failed']}｜未完成 {counts['cutoff_incomplete']}｜跳过 {counts['skipped']}",
        f"异常 {counts['abnormal']}｜预警 {counts['warning']}｜数据不全 {counts['data_incomplete']}｜正常 {counts['normal']}",
        " · ".join(part for part in (day, "设备地址已隐藏" if hide_address else "") if part))).rstrip() + "\n"
    ordered = sorted(items, key=lambda item: _ORDER.index(_kind(item)))
    trouble = [item for item in ordered if _kind(item) != "normal"]
    normal = [item for item in ordered if _kind(item) == "normal"]
    footer_room = size("另有 99999 台需关注的设备、其余 99999 台正常设备请在本机执行记录查看。\n")
    one = budget // 3  # of the room of a message, at most, for one device

    if report_mode != "detailed":
        entries = [(_SECTIONS.get(_kind(item), "待核实"), _cut(f"- {words.name(item)}：{'；'.join(words.findings(item)) or '请查看执行记录'}", one, size))
                   for item in trouble]
        continued = size(f"# {title}（续 99/99）\n")
        first = budget - footer_room - continued - size(head)
        bodies, placed = _pack(entries, [first] + [budget - footer_room - continued] * (max_segments - 1), size)
        bodies = bodies or [""]
        footer = [f"另有 {len(trouble) - placed} 台需关注的设备请在本机执行记录查看。"] if placed < len(trouble) else []
        footer += [f"其余 {len(normal)} 台设备正常。"] if normal else []
        footer += ["没有可巡检的设备。"] if not items else []
        bodies[0] = head + bodies[0]
        bodies[-1] += "".join(footer)
        return _segments(channel, "summary", [
            (title if number == 1 else f"{title}（续 {number}/{len(bodies)}）", body) for number, body in enumerate(bodies, 1)])

    def block(item: dict[str, Any]) -> tuple[str, str]:
        kind = _kind(item)
        lines = [f"[{_CONCLUSION_NAMES.get(kind) or _STATUS_NAMES[kind]}] {words.name(item)}", words.values(item),
                 *(f"- {finding}" for finding in words.findings(item))]
        return "", _cut("\n".join(line for line in lines if line), one, size)

    detail_title = f"网哨 · {scope} ｜ {words.clean(run.get('slot_time')) or _clock(run.get('started_at'))} 批次 ｜ 设备明细"
    budgets = [budget - footer_room - size(f"# {detail_title} 99/99\n")] * (max_segments - 1)
    entries = [block(item) for item in ordered]
    bodies, placed = _pack(entries, budgets, size)
    left_out = 0
    if placed < len(entries):
        bodies, placed = _pack(entries[:len(trouble)], budgets, size)
        left_out = len(normal)
    overview = head
    for name, kinds in (("异常", ("abnormal",)), ("预警", ("warning",)), ("待核实", ("failed", "cutoff_incomplete", "data_incomplete", "skipped"))):
        those = [item["display_name"] or item["target_name"] for item in trouble if _kind(item) in kinds]
        if those:
            overview += f"**{name}**：{words.some(those, '台')}\n"
    if not items:
        overview += "没有可巡检的设备。"
    pages = [(title, _cut(overview, budget - footer_room - size(f"# {title}\n"), size))]
    pages += [(f"{detail_title} {number}/{len(bodies)}", body) for number, body in enumerate(bodies, 1)]
    lost = [f"另有 {len(trouble) - placed} 台需关注的设备"] if placed < len(trouble) else []
    lost += [f"其余 {left_out} 台正常设备"] if left_out else []
    if lost:
        pages[-1] = pages[-1][0], f"{pages[-1][1].rstrip()}\n{'、'.join(lost)}请在本机执行记录查看。"
    return _segments(channel, "detailed", pages)


def _segments(channel: str, report_mode: str, pages: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"report_mode": report_mode, "channel": channel, "segment_index": number, "segment_total": len(pages), "title": title,
             "content_markdown": f"# {title}\n{body.rstrip()}"} for number, (title, body) in enumerate(pages, 1)]


def prepend_resend_header(content: str, original_started_at: str) -> str:
    """Says that a report is an old one. The room for this is kept free in every segment."""
    return f"【历史补发 · 原采集于 {str(original_started_at)[:16].replace('T', ' ')}】\n{content}"
