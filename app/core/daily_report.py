"""Build the daily WeCom inspection summary report."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.core.availability import Shares, combined, describe
from app.core.assets import collect_warranty_warnings
from app.utils.redaction import redact_text, safe_address

_MAX_EXCEPTIONS = 20
_WECOM_LIMIT = 4000


def _collect_resource_and_cert_notices(targets: list[dict[str, Any]], settings: dict[str, Any]) -> list[str]:
    """Scan healthy targets for expiring TLS certificates or high SNMP resource usage."""
    notices: list[str] = []
    cpu_lim = max(0, int(settings.get("snmp_cpu_threshold", 90) or 0))
    mem_lim = max(0, int(settings.get("snmp_mem_threshold", 90) or 0))
    disk_lim = max(0, int(settings.get("snmp_disk_threshold", 90) or 0))
    tls_lim = max(0, int(settings.get("tls_expiry_warn_days", 30) or 0))

    for item in targets:
        if item.get("status") != "up":
            continue
        detail = str(item.get("detail") or "")
        if not detail:
            continue
        name = redact_text(str(item.get("name") or item.get("target_name") or "-"), item.get("address"))
        flags: list[str] = []
        cert_m = re.search(r"证书剩\s*(-?\d+)\s*天", detail)
        if tls_lim > 0 and cert_m and int(cert_m.group(1)) <= tls_lim:
            days = int(cert_m.group(1))
            flags.append(f"证书已过期 {abs(days)} 天" if days < 0 else f"证书剩 {days} 天")
        cpu_m = re.search(r"CPU\s*(\d+(?:\.\d+)?)\s*%", detail)
        if cpu_lim > 0 and cpu_m and float(cpu_m.group(1)) >= cpu_lim:
            flags.append(f"CPU {float(cpu_m.group(1)):.0f}%")
        mem_m = re.search(r"内存\s*(\d+(?:\.\d+)?)\s*%", detail)
        if mem_lim > 0 and mem_m and float(mem_m.group(1)) >= mem_lim:
            flags.append(f"内存 {float(mem_m.group(1)):.0f}%")
        disk_m = re.search(r"磁盘最高\s*(\d+(?:\.\d+)?)\s*%", detail)
        if disk_lim > 0 and disk_m and float(disk_m.group(1)) >= disk_lim:
            flags.append(f"磁盘 {float(disk_m.group(1)):.0f}%")
        if flags:
            notices.append(f"> ⚡ **{name}**：{' / '.join(flags)}")
    return notices


def build_daily_report(
    snapshot: dict[str, Any],
    first_failures: dict[str, str],
    settings: dict[str, Any],
    now: datetime | None = None,
    *,
    paused_note: str = "",
    shares: list[Shares] | None = None,
    in_maintenance: int = 0,
) -> str:
    """Return a WeCom Markdown string summarising the day's monitoring state.

    Args:
        snapshot: result of database.get_dashboard_snapshot(targets)
        first_failures: map of target_key → ISO timestamp of first failure today
        settings: current application settings
        now: report generation time (defaults to datetime.now())
        paused_note: human-readable pause periods for the day; shown at the top
            so readers know the numbers do not cover the paused time
        shares: how the last 24 hours divide, one for each target (None: not shown)
        in_maintenance: how many targets are in maintenance now
    """
    ts = now or datetime.now()
    date_str = ts.strftime("%Y-%m-%d")
    time_str = ts.strftime("%H:%M")

    counts = snapshot.get("status_counts", {})
    total = int(counts.get("total", 0))
    up = int(counts.get("up", 0))
    down = int(counts.get("down", 0))
    unknown = int(counts.get("unknown", 0))

    inspection = snapshot.get("today_inspection") or {}
    insp_total = int(inspection.get("total", 0))
    insp_up = int(inspection.get("up", 0))
    insp_down = int(inspection.get("down", 0))
    insp_status = inspection.get("status", "not_started")

    exceptions = snapshot.get("exceptions", [])

    # Header
    if down > 0:
        title_color = "warning"
        title_text = "每日巡检报告（有异常）"
    else:
        title_color = "info"
        title_text = "每日巡检报告（全部正常）"

    lines: list[str] = [
        f'# <font color="{title_color}">{title_text}</font>',
        f"> **日期**：{date_str}｜**统计截至**：{time_str}",
        f"> **监控目标**：{total} 个｜**正常**：{up}｜**异常**：{down}｜**未知/过期**：{unknown}",
    ]
    if in_maintenance:
        lines.append(f"> **维护中**：{in_maintenance} 个（照常检测，不发告警）")
    if shares is not None:
        lines.append(f"> **近 24 小时**：{describe(combined(shares))}")
    if paused_note:
        lines.insert(1, f'> <font color="warning">**监控暂停**：{paused_note}（暂停期间未检测、未告警）</font>')

    # Inspection summary
    if insp_status == "not_started":
        lines.append("> **网页巡检**：今日未执行")
    else:
        insp_label = "进行中" if insp_status == "running" else "已完成"
        lines.append(
            f"> **网页巡检**：{insp_label}｜应检 {insp_total}｜正常 {insp_up}｜异常 {insp_down}"
        )

    # Exception list
    if exceptions:
        lines.append("")
        lines.append("## 当前异常目标")
        shown = exceptions[:_MAX_EXCEPTIONS]
        for exc in shown:
            key = exc.get("key", "")
            name = exc.get("name", exc.get("target_name", ""))
            addr = exc.get("address", exc.get("target_addr", ""))
            ctype = str(exc.get("check_type", "")).upper()
            error = redact_text(exc.get("error_msg", "") or "", addr)
            name, addr = redact_text(name, addr), safe_address(addr)
            first = first_failures.get(key, "")
            first_label = ""
            if first:
                try:
                    first_dt = datetime.fromisoformat(first)
                    first_label = f"｜首次发现：{first_dt.strftime('%H:%M')}"
                except ValueError:
                    pass
            lines.append(f"> ⚠ **{name}** ({ctype}) {addr}{first_label}")
            if error:
                lines.append(f"> 　错误：{error[:120]}")
        if len(exceptions) > _MAX_EXCEPTIONS:
            lines.append(f"> … 共 {len(exceptions)} 个异常，仅显示前 {_MAX_EXCEPTIONS} 个")
    else:
        lines.append("")
        lines.append("> ✅ 当前无异常目标")

    notices = _collect_resource_and_cert_notices(snapshot.get("targets", []), settings)
    if notices:
        lines.append("")
        lines.append("## 资源与证书提醒")
        lines.extend(notices[:15])

    warranty_warn_days = max(0, int(settings.get("warranty_warn_days", 30) or 0))
    warranty_items = collect_warranty_warnings(
        snapshot.get("targets", []), warn_days=warranty_warn_days, today=ts.date(),
    )
    if warranty_items:
        lines.append("")
        lines.append("## 资产维保到期提醒")
        for item in warranty_items[:15]:
            loc = f"（{item['location']}）" if item.get("location") else ""
            lines.append(f"> 🗓 **{item['name']}**{loc}：{item['label']}")

    lines.append("")
    lines.append(f"*由网哨自动生成于 {date_str} {time_str}*")

    report = "\n".join(lines)
    # Hard truncate to stay within WeCom's message size limit
    if len(report.encode("utf-8")) > _WECOM_LIMIT:
        report = report.encode("utf-8")[:_WECOM_LIMIT].decode("utf-8", errors="ignore")
        report += "\n…（内容已截断）"
    return report
