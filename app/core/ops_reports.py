"""Parent-dependency root-cause suppression, maintenance baseline diff, and HTML ops report."""
from __future__ import annotations

import html
import json
from datetime import datetime, timedelta
from typing import Any

from app.core.availability import Shares, mean_summary, percent_text
from app.utils.database import MonitorDatabase
from app.utils.redaction import redact_text, safe_address
from app.version import APP_AUTHOR, APP_COPYRIGHT, APP_NAME, APP_VERSION

BASELINE_STATE_KEY = "maintenance_baseline_json"


def find_down_ancestor(
    target: dict[str, Any],
    status_by_name: dict[str, str],
    targets_by_name: dict[str, dict[str, Any]],
) -> str | None:
    """Walk the 'parent' chain (cycle-safe) and return the highest down ancestor name, if any."""
    visited: set[str] = {str(target.get("name", ""))}
    current = target
    down_ancestor: str | None = None
    while True:
        parent_name = str(current.get("parent") or "").strip()
        if not parent_name or parent_name in visited:
            break
        visited.add(parent_name)
        if status_by_name.get(parent_name) == "down":
            down_ancestor = parent_name
        parent_obj = targets_by_name.get(parent_name)
        if parent_obj is None:
            break
        current = parent_obj
    return down_ancestor


def build_baseline_snapshot(
    snapshot: dict[str, Any], *, label: str = "", now: datetime | None = None,
) -> dict[str, Any]:
    """Capture current fleet health (and critical port states) before a maintenance window."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    items: dict[str, dict[str, Any]] = {}
    for row in snapshot.get("targets", []):
        key = str(row.get("key") or f"{row.get('name')}|{row.get('address')}|{row.get('check_type')}")
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        items[key] = {
            "name": str(row.get("name", "")),
            "address": str(row.get("address", "")),
            "check_type": str(row.get("check_type", "")),
            "status": str(row.get("status", "unknown")),
            "ports_up": metrics.get("ports_up"),
            "critical_port_states": dict(metrics.get("critical_port_states") or {}),
        }
    return {
        "created_at": ts,
        "label": label.strip() or f"基线快照 {ts.replace('T', ' ')}",
        "items": items,
    }


def diff_baseline(baseline: dict[str, Any], current_snapshot: dict[str, Any]) -> dict[str, Any]:
    """Compare a pre-maintenance baseline against the latest monitoring snapshot."""
    base_items: dict[str, dict[str, Any]] = baseline.get("items", {})
    curr_map: dict[str, dict[str, Any]] = {
        str(row.get("key") or f"{row.get('name')}|{row.get('address')}|{row.get('check_type')}"): row
        for row in current_snapshot.get("targets", [])
    }

    new_failures: list[dict[str, Any]] = []
    recovered: list[dict[str, Any]] = []
    still_down: list[dict[str, Any]] = []
    port_regressions: list[str] = []
    unchanged_up = 0

    for key, base in base_items.items():
        curr = curr_map.get(key)
        b_status = str(base.get("status", "unknown"))
        c_status = str(curr.get("status", "unknown")) if curr else "unknown"
        name = str(base.get("name", key))
        addr = str(base.get("address", ""))
        err = str(curr.get("error_msg", "")) if curr else "目标已移除或无数据"

        if b_status == "up" and c_status != "up":
            new_failures.append({"name": name, "address": addr, "before": b_status, "after": c_status, "error": err})
        elif b_status == "down" and c_status == "up":
            recovered.append({"name": name, "address": addr, "before": b_status, "after": c_status})
        elif b_status == "down" and c_status == "down":
            still_down.append({"name": name, "address": addr, "error": err})
        elif b_status == "up" and c_status == "up":
            unchanged_up += 1
            c_metrics = curr.get("metrics") if (curr and isinstance(curr.get("metrics"), dict)) else {}
            b_ports = base.get("critical_port_states") or {}
            c_ports = c_metrics.get("critical_port_states") or {}
            for pname, pstate in b_ports.items():
                if pstate == "UP" and c_ports.get(pname) not in (None, "UP"):
                    port_regressions.append(f"{name} 端口 {pname}：UP → {c_ports.get(pname)}")
            b_up = base.get("ports_up")
            c_up = c_metrics.get("ports_up")
            if isinstance(b_up, int) and isinstance(c_up, int) and c_up < b_up:
                port_regressions.append(f"{name} 活跃端口减少：{b_up} UP → {c_up} UP（减少 {b_up - c_up} 个）")

    return {
        "baseline_time": str(baseline.get("created_at", "")),
        "baseline_label": str(baseline.get("label", "")),
        "compared_at": datetime.now().isoformat(timespec="seconds"),
        "total_checked": len(base_items),
        "unchanged_up": unchanged_up,
        "new_failures": new_failures,
        "recovered": recovered,
        "still_down": still_down,
        "port_regressions": port_regressions,
    }


def save_baseline(database: MonitorDatabase, baseline: dict[str, Any]) -> None:
    database.save_app_state(BASELINE_STATE_KEY, json.dumps(baseline, ensure_ascii=False))


def load_baseline(database: MonitorDatabase) -> dict[str, Any] | None:
    raw = database.load_app_state().get(BASELINE_STATE_KEY, "")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def build_ops_report_data(
    database: MonitorDatabase, targets: list[dict[str, Any]], *, days: int = 30,
) -> dict[str, Any]:
    """Aggregate availability metrics and structured outage incidents over the last N days."""
    hours = max(24, int(days) * 24)
    notes_map = database.load_incident_notes() if hasattr(database, "load_incident_notes") else {}
    target_summaries: list[dict[str, Any]] = []
    incidents: list[dict[str, Any]] = []
    # Full-window SQL aggregates; the previous per-target get_target_history
    # (limit=5000) silently truncated a 30-day report of a 60s-interval target
    # to its last ~3.5 days.
    now = datetime.now().replace(microsecond=0)
    stats_by_key, shares_by_key = database.get_report_stats(targets, start=now - timedelta(hours=hours), end=now)

    for target in targets:
        key = MonitorDatabase.target_key(target)
        stats = stats_by_key.get(key) or {
            "total": 0, "up": 0, "down": 0, "latency_sum": 0.0, "latency_count": 0, "transitions": [],
        }
        total, down = stats["total"], stats["down"]
        avg_lat = round(stats["latency_sum"] / stats["latency_count"], 1) if stats["latency_count"] else None

        # Pair down -> up intervals into structured incident records.
        open_incident: dict[str, Any] | None = None
        outage_count = 0
        for rec in stats["transitions"]:
            st = rec["status"]
            ts = str(rec.get("check_time", ""))
            if st == "down" and open_incident is None:
                outage_count += 1
                open_incident = {
                    "target_key": key,
                    "name": target["name"],
                    "address": target["address"],
                    "check_type": str(target["check_type"]).upper(),
                    "started_at": ts,
                    "recovered_at": None,
                    "duration_minutes": None,
                    "error_msg": str(rec.get("error_msg") or "连接失败"),
                    "resolution": notes_map.get(f"{key}|{ts}", ""),
                }
            elif st == "up" and open_incident is not None:
                open_incident["recovered_at"] = ts
                try:
                    mins = max(0, int((datetime.fromisoformat(ts) - datetime.fromisoformat(open_incident["started_at"])).total_seconds() // 60))
                except ValueError:
                    mins = 0
                open_incident["duration_minutes"] = mins
                incidents.append(open_incident)
                open_incident = None
        if open_incident is not None:
            incidents.append(open_incident)

        target_summaries.append({
            "name": target["name"],
            "address": target["address"],
            "check_type": str(target["check_type"]).upper(),
            "group": str(target.get("group") or "默认"),
            "enabled": bool(target.get("enabled", True)),
            "samples": total,
            **shares_by_key.get(key, Shares()).summary(),
            "avg_latency": avg_lat,
            "outages": outage_count,
            "down_samples": down,
        })

    incidents.sort(key=lambda item: item["started_at"], reverse=True)
    # Deliberately the plain mean of per-target availabilities: every device
    # counts equally, regardless of its check interval (a sample-weighted
    # figure would be dominated by short-interval targets). Labelled as such.
    # Nobody expects results of a disabled target, so its unknown time says nothing.
    overall = mean_summary([row for row in target_summaries if row["enabled"]])
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "days": int(days),
        "total_targets": len(targets),
        "overall_availability": overall["availability"],
        "overall": overall,
        "total_incidents": len(incidents),
        "targets": sorted(target_summaries, key=lambda x: (-x["outages"], x["availability"] if x["availability"] is not None else 101)),
        "incidents": incidents,
    }


_SHARE_COLUMNS = (
    ("availability", "可用率"), ("clear_availability", "扣除维护后"), ("coverage", "覆盖率"),
    ("unknown_share", "未知占比"), ("maintenance_share", "维护占比"),
)


def render_html_ops_report(data: dict[str, Any], *, include_resolution: bool = False) -> str:
    """Render a self-contained printable HTML operations report.

    It is made to be passed on: no logins, and the users' own conclusions only with ``include_resolution``."""
    esc = html.escape

    def about(row: dict[str, Any], field: str) -> str:
        return esc(str(redact_text(str(row.get(field) or ""), row.get("address"))))

    means = data.get("overall") or {"availability": data.get("overall_availability")}
    overall = percent_text(means.get("availability"))
    others = "｜".join(f"{label} {percent_text(means.get(name))}" for name, label in _SHARE_COLUMNS[1:])
    share_heads = "".join(f"<th>{label}</th>" for _name, label in _SHARE_COLUMNS)
    target_row_list: list[str] = []
    for t in data.get("targets", []):
        shares = "".join(f"<td>{percent_text(t.get(name))}</td>" for name, _label in _SHARE_COLUMNS)
        lat_str = "--" if t["avg_latency"] is None else f"{t['avg_latency']:.1f} ms"
        target_row_list.append(
            f"<tr><td>{about(t, 'name')}{'' if t.get('enabled', True) else '（已停用）'}</td><td>{about(t, 'group')}</td><td>{esc(safe_address(t['address']))}</td>"
            f"<td>{esc(t['check_type'])}</td>{shares}<td>{lat_str}</td><td>{t['outages']}</td></tr>"
        )
    target_rows = "\n".join(target_row_list)

    incident_row_list: list[str] = []
    for i in data.get("incidents", []):
        dur_str = "进行中" if i["duration_minutes"] is None else f"{i['duration_minutes']} 分钟"
        rec_str = (i["recovered_at"] or "未恢复").replace("T", " ")
        incident_row_list.append(
            f"<tr><td>{about(i, 'name')}</td><td>{esc(i['started_at'].replace('T', ' '))}</td>"
            f"<td>{esc(rec_str)}</td><td>{dur_str}</td>"
            f"<td>{about(i, 'error_msg')}</td>" + (f"<td>{about(i, 'resolution') or '-'}</td>" if include_resolution else "") + "</tr>"
        )
    incident_rows = (
        "\n".join(incident_row_list)
        or f'<tr><td colspan="{6 if include_resolution else 5}" style="text-align:center;color:#16854B;">统计周期内无故障事件记录</td></tr>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>网哨运维报告（近 {data['days']} 天）</title>
<style>
  body {{ font-family: "Microsoft YaHei UI", "Noto Sans CJK SC", sans-serif; background: #F4F7FB; color: #172033; margin: 0; padding: 28px; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; background: #fff; border-radius: 12px; padding: 28px 32px; box-shadow: 0 4px 20px rgba(15,23,42,.06); }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  .sub {{ color: #64748B; font-size: 13px; margin-bottom: 22px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin-bottom: 26px; }}
  .kpi {{ background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 10px; padding: 14px 18px; }}
  .kpi .label {{ font-size: 12px; color: #64748B; }}
  .kpi .val {{ font-size: 26px; font-weight: 700; color: #0F172A; margin-top: 4px; }}
  h2 {{ font-size: 16px; margin: 24px 0 10px; border-left: 4px solid #2767D8; padding-left: 10px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ border-bottom: 1px solid #E2E8F0; padding: 9px 10px; text-align: left; }}
  th {{ background: #F1F5F9; color: #475569; font-weight: 600; }}
  @media print {{ body {{ background: #fff; padding: 0; }} .wrap {{ box-shadow: none; }} }}
</style>
</head>
<body>
<div class="wrap">
  <h1>网哨 · 网络运维质量报告（近 {data['days']} 天）</h1>
  <div class="sub">生成时间：{esc(str(data['generated_at']).replace('T', ' '))}</div>
  <div class="kpis">
    <div class="kpi"><div class="label">监控目标总数</div><div class="val">{data['total_targets']}</div></div>
    <div class="kpi"><div class="label">各设备平均可用率</div><div class="val" style="color:#16854B;">{overall}</div></div>
    <div class="kpi"><div class="label">累计故障事件数</div><div class="val" style="color:{'#D14343' if data['total_incidents'] else '#16854B'};">{data['total_incidents']}</div></div>
  </div>
  <div class="sub">各设备平均：{others}</div>
  <div class="sub">注：可用率 = 正常时长 ÷（正常时长 + 故障时长）。每次检测代表到下一次检测前的时长，最长 2 个检测周期；其余时间和无法判断的时间计入“未知”。平均值为各启用设备的简单平均，每台设备权重相同。</div>
  <h2>目标可用率与延迟汇总</h2>
  <table>
    <thead><tr><th>名称</th><th>分组</th><th>地址</th><th>类型</th>{share_heads}<th>平均延迟</th><th>故障次数</th></tr></thead>
    <tbody>{target_rows}</tbody>
  </table>
  <h2>{'故障事件复盘清单' if include_resolution else '故障事件清单'}</h2>
  <table>
    <thead><tr><th>目标</th><th>开始时间</th><th>恢复时间</th><th>持续时长</th><th>错误信息</th>{'<th>处理结论 / 备注</th>' if include_resolution else ''}</tr></thead>
    <tbody>{incident_rows}</tbody>
  </table>
  <div style="margin-top:24px;padding-top:12px;border-top:1px solid #E2E8F0;color:#64748B;font-size:12px;display:flex;justify-content:space-between;">
    <span>由 {esc(APP_NAME)} v{esc(APP_VERSION)} (by {esc(APP_AUTHOR)}) 本地离线生成</span>
    <span>{esc(APP_COPYRIGHT)}</span>
  </div>
</div>
</body>
</html>"""
