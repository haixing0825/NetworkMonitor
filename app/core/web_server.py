"""Built-in 100% offline, strictly read-only LAN Web dashboard backed by Python stdlib."""
from __future__ import annotations

import hmac
import html
import ipaddress
import json
import logging
import secrets
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from app.core.assets import collect_warranty_warnings
from app.core.ops_reports import build_ops_report_data
from app.core.topology import build_topology_graph
from app.version import APP_AUTHOR, APP_COPYRIGHT, APP_NAME, APP_VERSION

_SESSION_COOKIE = "nm_ro_session"
_SESSION_TTL_SECONDS = 12 * 3600
# Brute-force protection for the (often short, PIN-style) access password.
_LOGIN_MAX_FAILURES = 5
_LOGIN_FAILURE_WINDOW_SECONDS = 300
_LOGIN_LOCKOUT_SECONDS = 300
_MAX_LOGIN_BODY_BYTES = 4096
# Each browser poll fires several /api requests at once; they share one
# state snapshot. The 7-day incident aggregate is far more expensive and
# changes slowly, so it is refreshed at most once a minute.
_STATE_CACHE_SECONDS = 3.0
_INCIDENTS_CACHE_SECONDS = 60.0

# Only non-sensitive display fields are ever exposed by the read-only Web API.
_SAFE_TARGET_FIELDS = (
    "key", "name", "address", "check_type", "device_role", "group", "parent",
    "status", "stale", "latency", "error_msg", "check_time", "detail", "metrics",
    "error_kind", "error_kind_label", "asset_tag", "location", "owner", "warranty_until",
)


def sanitize_target_rows(
    targets: list[dict[str, Any]], snapshot: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Merge target metadata with snapshot state while strictly stripping all secrets."""
    snap_by_key: dict[str, dict[str, Any]] = {}
    if isinstance(snapshot, dict):
        for row in snapshot.get("targets", []):
            key = str(row.get("key") or f"{row.get('name')}|{row.get('address')}|{row.get('check_type')}")
            snap_by_key[key] = row

    cleaned: list[dict[str, Any]] = []
    for target in targets:
        key = f"{target.get('name', '')}|{target.get('address', '')}|{target.get('check_type', '')}"
        snap = snap_by_key.get(key, {})
        merged = {
            "key": key,
            "name": str(target.get("name") or ""),
            "address": str(target.get("address") or ""),
            "check_type": str(target.get("check_type") or "ping").lower(),
            "device_role": str(target.get("device_role") or "other"),
            "group": str(target.get("group") or "默认"),
            "parent": str(target.get("parent") or ""),
            "enabled": bool(target.get("enabled", True)),
            "status": str(snap.get("status") or ("unknown" if target.get("enabled", True) else "disabled")),
            "stale": bool(snap.get("stale", True)),
            "latency": snap.get("latency"),
            "error_msg": str(snap.get("error_msg") or ""),
            "check_time": str(snap.get("check_time") or ""),
            "detail": str(snap.get("detail") or ""),
            "metrics": snap.get("metrics") if isinstance(snap.get("metrics"), dict) else {},
            # The hint is deliberately not exposed on the LAN: it describes the local machine's setup.
            "error_kind": str(snap.get("error_kind") or ""),
            "error_kind_label": str(snap.get("error_kind_label") or ""),
            "asset_tag": str(target.get("asset_tag") or ""),
            "location": str(target.get("location") or ""),
            "owner": str(target.get("owner") or ""),
            "warranty_until": str(target.get("warranty_until") or ""),
        }
        cleaned.append({k: merged[k] for k in _SAFE_TARGET_FIELDS if k in merged})
    return cleaned


def _render_login_html(error_msg: str = "") -> str:
    err_block = f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{html.escape(APP_NAME)} · 局域网只读大屏登录</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#070B14; color:#F1F5F9; font-family:"Microsoft YaHei UI","Noto Sans CJK SC",system-ui,sans-serif; }}
  .card {{ width:360px; background:#0F172A; border:1px solid #1E293B; border-radius:14px; padding:28px;
           box-shadow:0 18px 40px rgba(0,0,0,.45); }}
  h1 {{ margin:0 0 6px; font-size:20px; color:#38BDF8; }}
  p {{ margin:0 0 18px; color:#94A3B8; font-size:13px; }}
  input {{ width:100%; padding:10px 12px; border-radius:8px; border:1px solid #334155; background:#0B1120;
           color:#F1F5F9; font-size:14px; margin-bottom:14px; outline:none; }}
  input:focus {{ border-color:#38BDF8; }}
  button {{ width:100%; padding:10px; border:none; border-radius:8px; background:#0284C7; color:#fff;
            font-weight:600; font-size:14px; cursor:pointer; }}
  button:hover {{ background:#0369A1; }}
  .err {{ background:#2A121D; border:1px solid #7F1D3A; color:#FDA4AF; padding:8px 10px; border-radius:8px;
          font-size:12px; margin-bottom:12px; }}
  .foot {{ margin-top:16px; text-align:center; color:#64748B; font-size:11px; }}
</style>
</head>
<body>
  <form class="card" method="POST" action="/login">
    <h1>{html.escape(APP_NAME)} · 局域网只读大屏</h1>
    <p>请输入访问密码 / PIN 进入只读监控视图</p>
    {err_block}
    <input type="password" name="password" placeholder="访问密码 / PIN" autofocus required />
    <button type="submit">进入只读大屏</button>
    <div class="foot">{html.escape(APP_NAME)} v{html.escape(APP_VERSION)} · {html.escape(APP_COPYRIGHT)}</div>
  </form>
</body>
</html>"""


def is_loopback_host(host: str) -> bool:
    """True only for addresses reachable from this machine alone.

    0.0.0.0 / :: (all interfaces), LAN addresses and host names count as
    exposed: a name may resolve to any interface.
    """
    value = str(host or "").strip().strip("[]").lower()
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def exposed_without_password_message(host: str) -> str:
    return (
        f"Web 大屏监听的是非本机地址 {host}，但没有设置访问密码/PIN，已拒绝启动："
        "否则局域网内任何人都能查看全部设备地址、拓扑与故障信息。"
        "请在「系统设置 → 报告与启动」中设置访问密码，或把监听地址改为 127.0.0.1。"
    )


def content_security_policy(script_nonce: str | None = None) -> str:
    """CSP for every response; only the dashboard page gets a script nonce.

    Inline ``style=""`` attributes are used throughout the page and cannot be
    nonce-protected, so styles stay 'unsafe-inline'; scripts only run with the
    per-response nonce, and nothing may load from another origin.
    """
    script_src = f"'nonce-{script_nonce}'" if script_nonce else "'none'"
    return (
        "default-src 'none'; "
        f"script-src {script_src}; "
        "style-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'self'; "
        "base-uri 'none'"
    )


def _render_dashboard_html(*, auth_enabled: bool, script_nonce: str = "") -> str:
    logout_btn = (
        '<form method="POST" action="/logout" style="display:inline">'
        '<button type="submit" class="btn ghost">退出</button></form>'
        if auth_enabled
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{html.escape(APP_NAME)} · 局域网只读监控大屏</title>
<style>
  :root {{ --bg:#070B14; --hdr:#0B1120; --panel:#0F172A; --alt:#162033; --bd:#1E293B;
           --txt:#F1F5F9; --mut:#94A3B8; --dim:#64748B; --ok:#10B981; --bad:#F43F5E;
           --warn:#F59E0B; --imp:#A78BFA; --acc:#38BDF8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--txt);
         font-family:"Microsoft YaHei UI","Noto Sans CJK SC",system-ui,sans-serif; }}
  header {{ display:flex; align-items:center; justify-content:space-between; padding:12px 22px;
            background:var(--hdr); border-bottom:1px solid var(--bd); position:sticky; top:0; z-index:20; }}
  .brand {{ display:flex; align-items:center; gap:12px; }}
  .logo {{ width:36px; height:36px; border-radius:9px; background:#0E2A3F; border:1.5px solid var(--acc);
           display:flex; align-items:center; justify-content:center; color:var(--acc); font-weight:700; font-size:13px; }}
  .title {{ font-size:16px; font-weight:700; }}
  .sub {{ font-size:12px; color:var(--mut); }}
  nav {{ display:flex; gap:8px; }}
  .tab {{ padding:7px 14px; border-radius:8px; border:1px solid var(--bd); background:var(--panel);
          color:var(--mut); cursor:pointer; font-size:13px; font-weight:600; }}
  .tab.active {{ background:#0E2A3F; border-color:var(--acc); color:#fff; }}
  .btn {{ padding:6px 12px; border-radius:7px; border:1px solid #334155; background:var(--alt);
          color:var(--txt); cursor:pointer; font-size:12px; }}
  .btn.ghost {{ background:transparent; color:var(--mut); }}
  main {{ max-width:1440px; margin:0 auto; padding:18px 22px 44px; }}
  .view {{ display:none; }}
  .view.active {{ display:block; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--bd); border-radius:12px; padding:16px 18px; }}
  .kpi .k {{ font-size:12px; color:var(--mut); }}
  .kpi .v {{ font-size:28px; font-weight:700; margin-top:4px; }}
  .grid2 {{ display:grid; grid-template-columns:2fr 1fr; gap:14px; }}
  @media (max-width:960px) {{ .grid2 {{ grid-template-columns:1fr; }} }}
  .panel {{ background:var(--panel); border:1px solid var(--bd); border-radius:12px; padding:16px; }}
  .panel h2 {{ margin:0 0 12px; font-size:14px; display:flex; justify-content:space-between; align-items:center; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(215px,1fr)); gap:10px; }}
  .card {{ background:var(--alt); border:1px solid var(--bd); border-radius:10px; padding:11px 13px; }}
  .card.down {{ border-color:#7F1D3A; background:#2A121D; }}
  .card.up {{ border-left:3px solid var(--ok); }}
  .card.unknown {{ border-left:3px solid var(--dim); }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:99px; font-size:11px; font-weight:600; }}
  .b-up {{ background:#0D2B24; color:var(--ok); }}
  .b-down {{ background:#2A121D; color:var(--bad); }}
  .b-unk {{ background:#1E293B; color:var(--mut); }}
  .toolbar {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:12px; align-items:center; }}
  input.search, select {{ padding:7px 10px; border-radius:7px; border:1px solid #334155;
                          background:var(--hdr); color:var(--txt); font-size:13px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ padding:9px 10px; border-bottom:1px solid var(--bd); text-align:left; }}
  th {{ color:var(--mut); font-weight:600; background:var(--hdr); }}
  #topo-wrap {{ background:#0B1220; border:1px solid var(--bd); border-radius:12px; height:600px; overflow:hidden; position:relative; }}
  #topo-svg {{ width:100%; height:100%; cursor:grab; }}
  #topo-info {{ margin-top:8px; color:var(--mut); font-size:12px; }}
  footer {{ position:fixed; bottom:0; left:0; right:0; padding:7px 22px; background:var(--hdr);
            border-top:1px solid var(--bd); font-size:12px; color:var(--dim);
            display:flex; justify-content:space-between; }}
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">{html.escape(APP_NAME)}</div>
    <div>
      <div class="title">{html.escape(APP_NAME)} · 局域网只读监控大屏</div>
      <div class="sub" id="sync-meta">只读模式 · 每 10 秒自动同步</div>
    </div>
  </div>
  <nav>
    <button class="tab active" data-tab="noc">NOC 大屏</button>
    <button class="tab" data-tab="topo">网络拓扑</button>
    <button class="tab" data-tab="targets">设备列表</button>
    <button class="tab" data-tab="incidents">近期故障</button>
  </nav>
  <div style="display:flex;gap:8px;align-items:center;">
    <button class="btn" id="btn-refresh">立即刷新</button>
    {logout_btn}
  </div>
</header>

<main>
  <section id="view-noc" class="view active">
    <div class="kpis" id="kpi-grid"></div>
    <div class="grid2">
      <div class="panel">
        <h2><span>设备实时状态墙</span><span class="sub" id="wall-sub"></span></h2>
        <div class="cards" id="wall-cards"></div>
      </div>
      <div style="display:flex;flex-direction:column;gap:14px;">
        <div class="panel">
          <h2><span>当前异常告警</span><span class="sub" id="exc-cnt"></span></h2>
          <div id="exc-list" style="font-size:13px;"></div>
        </div>
        <div class="panel">
          <h2><span>今日网页巡检 & 维保提醒</span></h2>
          <div id="insp-box" style="font-size:13px;color:var(--mut);line-height:1.7;"></div>
        </div>
      </div>
    </div>
  </section>

  <section id="view-topo" class="view">
    <div class="toolbar">
      <button class="btn" id="topo-fit">适配画布</button>
      <button class="btn" id="topo-zi">放大</button>
      <button class="btn" id="topo-zo">缩小</button>
      <span class="sub" id="topo-stats"></span>
    </div>
    <div id="topo-wrap"><svg id="topo-svg"></svg></div>
    <div id="topo-info">拖拽空白处平移 · 滚轮缩放 · 点击节点查看摘要（与桌面端共享布局坐标）</div>
  </section>

  <section id="view-targets" class="view">
    <div class="toolbar">
      <input class="search" id="t-search" placeholder="搜索名称 / IP / 分组 / 机柜 / 资产号..." style="width:280px" />
      <select id="t-status">
        <option value="">全部状态</option>
        <option value="up">仅正常</option>
        <option value="down">仅异常</option>
        <option value="unknown">仅未知</option>
      </select>
    </div>
    <div class="panel" style="overflow:auto;">
      <table>
        <thead><tr><th>名称</th><th>分组</th><th>地址</th><th>类型</th><th>状态</th><th>延迟(ms)</th><th>位置/资产</th><th>详情 / 错误</th></tr></thead>
        <tbody id="t-body"></tbody>
      </table>
    </div>
  </section>

  <section id="view-incidents" class="view">
    <div class="panel" style="overflow:auto;">
      <h2><span>近 7 天故障事件归档</span><span class="sub" id="inc-summary"></span></h2>
      <table>
        <thead><tr><th>目标</th><th>开始时间</th><th>恢复时间</th><th>持续时长</th><th>错误信息</th><th>处理结论</th></tr></thead>
        <tbody id="inc-body"></tbody>
      </table>
    </div>
  </section>
</main>

<footer>
  <span>{html.escape(APP_NAME)} v{html.escape(APP_VERSION)} · by {html.escape(APP_AUTHOR)}（100% 离线局域网只读视图）</span>
  <span id="clock"></span>
</footer>

<script nonce="{html.escape(script_nonce)}">
const STATE = {{ overview:null, targets:[], topology:null, incidents:null, topoScale:1, topoX:0, topoY:0, topoFitted:false }};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));

document.querySelectorAll('.tab').forEach(btn => {{
  btn.addEventListener('click', () => {{
    document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById('view-' + btn.dataset.tab).classList.add('active');
    if (btn.dataset.tab === 'topo') renderTopology(true);
  }});
}});

async function fetchJson(url) {{
  const res = await fetch(url, {{ credentials: 'same-origin' }});
  if (res.status === 401) {{ location.href = '/login'; return null; }}
  return await res.json();
}}

async function refreshAll() {{
  const [ov, tg, tp, inc] = await Promise.all([
    fetchJson('/api/overview'), fetchJson('/api/targets'),
    fetchJson('/api/topology'), fetchJson('/api/incidents')
  ]);
  if (!ov) return;
  STATE.overview = ov; STATE.targets = tg || []; STATE.topology = tp; STATE.incidents = inc;
  renderNoc(); renderTargets(); renderIncidents();
  if (document.getElementById('view-topo').classList.contains('active')) renderTopology(!STATE.topoFitted);
  document.getElementById('sync-meta').textContent =
    (ov.monitoring_running ? '● 监控运行中' : '○ 监控未启动') + ' · 最近同步 ' + (ov.generated_at || '-').replace('T', ' ');
}}

function renderNoc() {{
  const ov = STATE.overview; if (!ov) return;
  const c = ov.status_counts || {{}};
  document.getElementById('kpi-grid').innerHTML = [
    ['监控总数', c.total ?? 0, 'var(--txt)'],
    ['在线正常', c.up ?? 0, 'var(--ok)'],
    ['当前异常', c.down ?? 0, (c.down||0) ? 'var(--bad)' : 'var(--ok)'],
    ['未知 / 过期', c.unknown ?? 0, 'var(--mut)'],
    ['全网可用率', ov.availability || '--', 'var(--acc)'],
  ].map(([k,v,col]) => `<div class="kpi"><div class="k">${{k}}</div><div class="v" style="color:${{col}}">${{esc(v)}}</div></div>`).join('');

  const sorted = [...STATE.targets].sort((a,b) => ({{down:0,unknown:1,up:2}}[a.status]??1) - ({{down:0,unknown:1,up:2}}[b.status]??1));
  document.getElementById('wall-sub').textContent = `共 ${{sorted.length}} 台设备`;
  document.getElementById('wall-cards').innerHTML = sorted.map(t => {{
    const cls = t.status === 'down' ? 'down' : (t.status === 'up' ? 'up' : 'unknown');
    const bCls = t.status === 'up' ? 'b-up' : (t.status === 'down' ? 'b-down' : 'b-unk');
    const stTxt = t.status === 'up' ? '正常' : (t.status === 'down' ? '异常' : '未知');
    const lat = t.latency != null ? `${{Number(t.latency).toFixed(1)}} ms` : '-';
    return `<div class="card ${{cls}}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
        <strong style="font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${{esc(t.name)}}</strong>
        <span class="badge ${{bCls}}">${{stTxt}}</span>
      </div>
      <div class="sub" style="margin-top:4px;">${{esc(t.address)}} · ${{esc((t.check_type||'').toUpperCase())}} · ${{lat}}</div>
      <div class="sub" style="margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{esc(t.error_msg || t.detail || t.location || '-')}}</div>
    </div>`;
  }}).join('') || '<div class="sub">暂无监控目标</div>';

  const excs = STATE.targets.filter(t => t.status === 'down');
  document.getElementById('exc-cnt').textContent = `${{excs.length}} 项`;
  document.getElementById('exc-list').innerHTML = excs.length
    ? excs.map(e => `<div style="padding:7px 0;border-bottom:1px solid var(--bd);">
        <strong style="color:var(--bad);">${{esc(e.name)}}</strong> <span class="sub">${{esc(e.address)}}</span>
        <div class="sub">${{esc(e.error_msg || '连接失败')}}</div></div>`).join('')
    : '<div style="color:var(--ok);">✓ 当前全网运行正常，无活跃故障。</div>';

  const insp = ov.today_inspection || {{}};
  const wList = ov.warranty_warnings || [];
  let htmlInsp = `<div>今日网页巡检：<strong>${{esc(insp.status === 'not_started' ? '未开始' : (insp.status === 'running' ? '进行中' : '已完成'))}}</strong>（正常 ${{insp.up||0}} / 异常 ${{insp.down||0}} / 应检 ${{insp.total||0}}）</div>`;
  if (wList.length) {{
    htmlInsp += '<div style="margin-top:8px;color:var(--warn);">⚠ 维保临期/过保设备：</div>' +
      wList.slice(0, 6).map(w => `<div>· ${{esc(w.name)}}：${{esc(w.label)}}</div>`).join('');
  }} else {{
    htmlInsp += '<div style="margin-top:6px;">✓ 暂无维保临期设备</div>';
  }}
  document.getElementById('insp-box').innerHTML = htmlInsp;
}}

function renderTargets() {{
  const q = (document.getElementById('t-search').value || '').trim().toLowerCase();
  const st = document.getElementById('t-status').value;
  const rows = STATE.targets.filter(t => {{
    if (st && t.status !== st) return false;
    if (!q) return true;
    const hay = [t.name, t.group, t.address, t.location, t.asset_tag, t.owner, t.detail, t.error_msg].join(' ').toLowerCase();
    return hay.includes(q);
  }});
  document.getElementById('t-body').innerHTML = rows.map(t => {{
    const bCls = t.status === 'up' ? 'b-up' : (t.status === 'down' ? 'b-down' : 'b-unk');
    const stTxt = t.status === 'up' ? '正常' : (t.status === 'down' ? '异常' : '未知');
    const asset = [t.location, t.asset_tag].filter(Boolean).join(' / ') || '-';
    return `<tr>
      <td><strong>${{esc(t.name)}}</strong></td><td>${{esc(t.group)}}</td><td>${{esc(t.address)}}</td>
      <td>${{esc((t.check_type||'').toUpperCase())}}</td>
      <td><span class="badge ${{bCls}}">${{stTxt}}</span></td>
      <td>${{t.latency != null ? Number(t.latency).toFixed(1) : '-'}}</td>
      <td>${{esc(asset)}}</td>
      <td style="color:var(--mut);">${{esc(t.error_msg || t.detail || '-')}}</td>
    </tr>`;
  }}).join('') || '<tr><td colspan="8" style="text-align:center;color:var(--mut);">无匹配设备</td></tr>';
}}

function renderIncidents() {{
  const inc = STATE.incidents; if (!inc) return;
  document.getElementById('inc-summary').textContent =
    `近 ${{inc.days}} 天累计 ${{inc.total_incidents}} 起故障 · 各设备平均可用率 ${{inc.overall_availability != null ? inc.overall_availability.toFixed(2) + '%' : '--'}}`;
  const rows = inc.incidents || [];
  document.getElementById('inc-body').innerHTML = rows.length
    ? rows.map(i => `<tr>
        <td><strong>${{esc(i.name)}}</strong></td>
        <td>${{esc((i.started_at||'').replace('T',' '))}}</td>
        <td>${{esc((i.recovered_at||'未恢复').replace('T',' '))}}</td>
        <td>${{i.duration_minutes == null ? '进行中' : i.duration_minutes + ' 分钟'}}</td>
        <td style="color:var(--bad);">${{esc(i.error_msg||'-')}}</td>
        <td>${{esc(i.resolution||'-')}}</td>
      </tr>`).join('')
    : '<tr><td colspan="6" style="text-align:center;color:var(--ok);">统计周期内无故障事件记录</td></tr>';
}}

function renderTopology(autoFit) {{
  const g = STATE.topology; const svg = document.getElementById('topo-svg');
  if (!g || !g.nodes || !g.nodes.length) {{ svg.innerHTML = '<text x="50%" y="50%" text-anchor="middle" fill="#94A3B8">暂无拓扑节点</text>'; return; }}
  const c = g.counts || {{}};
  document.getElementById('topo-stats').textContent = `${{c.total||0}} 个节点 · ${{c.edges||0}} 条连线 · 在线 ${{c.up||0}} · 离线 ${{c.down||0}}`;
  if (autoFit) {{
    const rect = svg.getBoundingClientRect();
    const w = Math.max(300, rect.width || 900), h = Math.max(260, rect.height || 580);
    const xs = g.nodes.map(n => n.x), ys = g.nodes.map(n => n.y);
    const minX = Math.min(...xs) - 90, maxX = Math.max(...xs) + 90;
    const minY = Math.min(...ys) - 45, maxY = Math.max(...ys) + 45;
    const sc = Math.min((w - 60) / Math.max(120, maxX - minX), (h - 60) / Math.max(100, maxY - minY), 1.15);
    STATE.topoScale = Math.max(0.35, Math.min(2.0, sc));
    STATE.topoX = w / 2 - ((minX + maxX) / 2) * STATE.topoScale;
    STATE.topoY = h / 2 - ((minY + maxY) / 2) * STATE.topoScale;
    STATE.topoFitted = true;
  }}
  const byName = Object.fromEntries(g.nodes.map(n => [n.name, n]));
  const stColors = {{
    up: ['#0D2B24','#10B981','在线'], slow: ['#2B2110','#F59E0B','慢响应'],
    down: ['#2A121D','#F43F5E','离线'], impacted: ['#22183A','#A78BFA','受上游影响'],
    unknown: ['#162033','#64748B','未知'], disabled: ['#111827','#475569','停用']
  }};
  let out = `<g transform="translate(${{STATE.topoX}},${{STATE.topoY}}) scale(${{STATE.topoScale}})">`;
  for (const e of g.edges || []) {{
    const s = byName[e.source], d = byName[e.target]; if (!s || !d) continue;
    const col = e.state === 'up' ? '#10B981' : (e.state === 'down' ? '#F43F5E' : (e.state === 'impacted' ? '#A78BFA' : '#475569'));
    const dash = (e.state === 'down' || e.state === 'impacted') ? ' stroke-dasharray="6 4"' : '';
    out += `<line x1="${{s.x}}" y1="${{s.y}}" x2="${{d.x}}" y2="${{d.y}}" stroke="${{col}}" stroke-width="2"${{dash}} />`;
    if (e.label) out += `<text x="${{(s.x+d.x)/2}}" y="${{(s.y+d.y)/2 - 6}}" text-anchor="middle" fill="#94A3B8" font-size="10">${{esc(e.label)}}</text>`;
  }}
  for (const n of g.nodes) {{
    const [fill, stroke, lbl] = stColors[n.state] || stColors.unknown;
    const lat = n.latency != null ? ` ${{Number(n.latency).toFixed(0)}}ms` : '';
    out += `<g class="tnode" data-name="${{esc(n.name)}}" style="cursor:pointer;">
      <rect x="${{n.x-78}}" y="${{n.y-30}}" width="156" height="60" rx="9" fill="${{fill}}" stroke="${{stroke}}" stroke-width="1.6" />
      <circle cx="${{n.x-64}}" cy="${{n.y-13}}" r="4.5" fill="${{stroke}}" />
      <text x="${{n.x-54}}" y="${{n.y-9}}" fill="#F1F5F9" font-size="12" font-weight="700">${{esc(n.name.slice(0,13))}}</text>
      <text x="${{n.x-64}}" y="${{n.y+8}}" fill="#94A3B8" font-size="10.5">${{esc((n.address||'').slice(0,17))}}${{lat}}</text>
      <text x="${{n.x-64}}" y="${{n.y+22}}" fill="${{stroke}}" font-size="10">${{esc(n.down_ancestor ? '受 '+n.down_ancestor+' 影响' : lbl)}}</text>
    </g>`;
  }}
  out += '</g>';
  svg.innerHTML = out;
  svg.querySelectorAll('.tnode').forEach(el => {{
    el.addEventListener('click', () => {{
      const n = byName[el.dataset.name]; if (!n) return;
      document.getElementById('topo-info').textContent =
        `${{n.name}} (${{n.address}}) · 状态：${{n.state}} · 上游：${{n.parent || '无'}} · 位置：${{n.location || '-'}} · 资产：${{n.asset_tag || '-'}}`;
    }});
  }});
}}

(function initTopoPanZoom() {{
  const svg = document.getElementById('topo-svg');
  let drag = false, sx = 0, sy = 0, ox = 0, oy = 0;
  svg.addEventListener('mousedown', e => {{ drag = true; sx = e.clientX; sy = e.clientY; ox = STATE.topoX; oy = STATE.topoY; }});
  window.addEventListener('mousemove', e => {{ if (!drag) return; STATE.topoX = ox + (e.clientX - sx); STATE.topoY = oy + (e.clientY - sy); renderTopology(false); }});
  window.addEventListener('mouseup', () => {{ drag = false; }});
  svg.addEventListener('wheel', e => {{ e.preventDefault(); STATE.topoScale = Math.max(0.35, Math.min(2.2, STATE.topoScale * (e.deltaY < 0 ? 1.12 : 0.89))); renderTopology(false); }}, {{ passive:false }});
  document.getElementById('topo-fit').addEventListener('click', () => renderTopology(true));
  document.getElementById('topo-zi').addEventListener('click', () => {{ STATE.topoScale = Math.min(2.2, STATE.topoScale * 1.18); renderTopology(false); }});
  document.getElementById('topo-zo').addEventListener('click', () => {{ STATE.topoScale = Math.max(0.35, STATE.topoScale * 0.84); renderTopology(false); }});
}})();

document.getElementById('t-search').addEventListener('input', renderTargets);
document.getElementById('t-status').addEventListener('change', renderTargets);
document.getElementById('btn-refresh').addEventListener('click', refreshAll);
setInterval(() => {{ document.getElementById('clock').textContent = new Date().toLocaleString('zh-CN'); }}, 1000);
refreshAll();
setInterval(refreshAll, 10000);
</script>
</body>
</html>"""


class WebStateHolder:
    """Thread-safe hand-off of GUI-owned state to the web server threads.

    The Tk main thread publishes copies; HTTP worker threads only read the
    last published value and never touch MainWindow's live lists/dicts.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] | None = None

    def publish(
        self, *, targets: list[dict[str, Any]], settings: dict[str, Any],
        topology_positions: dict[str, dict[str, float]],
    ) -> None:
        state = {
            "targets": [dict(target) for target in targets],
            "settings": dict(settings),
            "topology_positions": {key: dict(value) for key, value in topology_positions.items()},
        }
        with self._lock:
            self._state = state

    def read(self) -> dict[str, Any] | None:
        """Return the last published state (treat as read-only), or None."""
        with self._lock:
            return self._state


class ReadOnlyWebDashboardServer:
    """Embedded stdlib ThreadingHTTPServer serving strictly read-only monitoring views."""

    def __init__(
        self,
        *,
        get_state: Callable[[], dict[str, Any]],
        logger: logging.Logger,
    ) -> None:
        self._get_state = get_state
        self._logger = logger
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._host = "127.0.0.1"
        self._port = 8765
        self._password = ""
        self._sessions: dict[str, float] = {}
        self._login_failures: dict[str, list[float]] = {}
        self._login_locked_until: dict[str, float] = {}
        self._state_lock = threading.Lock()
        self._incidents_lock = threading.Lock()
        self._state_cache: tuple[float, dict[str, Any]] | None = None
        self._incidents_cache: tuple[float, dict[str, Any]] | None = None

    def _reset_runtime_state(self) -> None:
        with self._lock:
            self._sessions.clear()
            self._login_failures.clear()
            self._login_locked_until.clear()
        with self._state_lock:
            self._state_cache = None
        with self._incidents_lock:
            self._incidents_cache = None

    def _cached_state(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._state_lock:
            if self._state_cache is not None and now - self._state_cache[0] < _STATE_CACHE_SECONDS:
                return self._state_cache[1]
            state = self._get_state()
            self._state_cache = (now, state)
            return state

    def _cached_incidents(self, database: Any, targets: list[dict[str, Any]]) -> dict[str, Any]:
        now = time.monotonic()
        with self._incidents_lock:
            if self._incidents_cache is not None and now - self._incidents_cache[0] < _INCIDENTS_CACHE_SECONDS:
                return self._incidents_cache[1]
            if database is not None:
                report = build_ops_report_data(database, targets, days=7)
            else:
                report = {"days": 7, "total_incidents": 0, "overall_availability": None, "incidents": []}
            self._incidents_cache = (now, report)
            return report

    def _reserve_login_attempt(self, client: str) -> float:
        """Atomically check the lockout and pre-charge one failed attempt.

        Returns the seconds left in an active lockout (the attempt is refused),
        or 0.0 when the attempt may proceed. Charging the failure *before* the
        password is verified, in the same critical section as the lockout
        check, stops concurrent requests from all passing the check and
        exceeding the cap. A successful login clears the charge.
        """
        now = time.monotonic()
        with self._lock:
            until = self._login_locked_until.get(client, 0.0)
            if until > now:
                return until - now
            self._login_locked_until.pop(client, None)
            recent = [t for t in self._login_failures.get(client, []) if now - t < _LOGIN_FAILURE_WINDOW_SECONDS]
            recent.append(now)
            if len(recent) >= _LOGIN_MAX_FAILURES:
                self._login_locked_until[client] = now + _LOGIN_LOCKOUT_SECONDS
                self._login_failures.pop(client, None)
            else:
                self._login_failures[client] = recent
            return 0.0

    def _clear_login_failures(self, client: str) -> None:
        with self._lock:
            self._login_failures.pop(client, None)
            self._login_locked_until.pop(client, None)

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def bound_address(self) -> tuple[str, int] | None:
        if self._server is None:
            return None
        addr = self._server.server_address
        return str(addr[0]), int(addr[1])

    @property
    def port(self) -> int | None:
        address = self.bound_address
        return address[1] if address else None

    def _issue_session(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self._sessions = {k: exp for k, exp in self._sessions.items() if exp > now}
            self._sessions[token] = now + _SESSION_TTL_SECONDS
        return token

    def _revoke_session(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def _is_authenticated(self, cookie_header: str) -> bool:
        if not self._password:
            return True
        if not cookie_header:
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:
            return False
        morsel = cookie.get(_SESSION_COOKIE)
        if morsel is None:
            return False
        token = morsel.value
        with self._lock:
            expiry = self._sessions.get(token)
            return expiry is not None and expiry > time.time()

    def _check_password(self, candidate: str) -> bool:
        if not self._password:
            return True
        return hmac.compare_digest(candidate.encode("utf-8"), self._password.encode("utf-8"))

    def start(self, host: str = "127.0.0.1", port: int = 8765, password: str = "") -> tuple[bool, str]:
        self.stop()
        bind_host = str(host or "127.0.0.1").strip() or "127.0.0.1"
        bind_port = int(port)
        self._host = bind_host
        self._port = bind_port
        self._password = str(password or "").strip()
        self._reset_runtime_state()
        if not self._password and not is_loopback_host(bind_host):
            message = exposed_without_password_message(bind_host)
            self._logger.warning(message)
            return False, message

        parent_srv = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                parent_srv._logger.debug("Web大屏: " + format, *args)

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                content_type: str,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "SAMEORIGIN")
                headers = dict(extra_headers or {})
                headers.setdefault("Content-Security-Policy", content_security_policy())
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, payload: Any, status: int = 200) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8")

            def _redirect(self, location: str, extra_headers: dict[str, str] | None = None) -> None:
                headers = {"Location": location}
                if extra_headers:
                    headers.update(extra_headers)
                self._send_bytes(HTTPStatus.SEE_OTHER, b"", "text/plain; charset=utf-8", headers)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/api/health":
                    self._send_json({"status": "ok", "version": APP_VERSION})
                    return
                if path == "/login":
                    if not parent_srv._password or parent_srv._is_authenticated(self.headers.get("Cookie", "")):
                        self._redirect("/")
                        return
                    self._send_bytes(200, _render_login_html().encode("utf-8"), "text/html; charset=utf-8")
                    return

                if not parent_srv._is_authenticated(self.headers.get("Cookie", "")):
                    if path.startswith("/api/"):
                        self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                    else:
                        self._redirect("/login")
                    return

                if path in ("/", "/index.html"):
                    nonce = secrets.token_urlsafe(16)
                    html_doc = _render_dashboard_html(auth_enabled=bool(parent_srv._password), script_nonce=nonce)
                    self._send_bytes(
                        200, html_doc.encode("utf-8"), "text/html; charset=utf-8",
                        {"Content-Security-Policy": content_security_policy(nonce)},
                    )
                    return

                state = parent_srv._cached_state()
                targets = list(state.get("targets") or [])
                settings = dict(state.get("settings") or {})
                snapshot = state.get("snapshot")
                database = state.get("database")
                positions = state.get("topology_positions") or {}
                running = bool(state.get("monitoring_running", False))

                if path == "/api/overview":
                    counts = (snapshot or {}).get("status_counts") or {
                        "total": len(targets), "up": 0, "down": 0, "unknown": len(targets),
                    }
                    known = int(counts.get("up", 0)) + int(counts.get("down", 0))
                    avail = f"{int(counts.get('up', 0)) / known * 100:.1f}%" if known else "--"
                    warn_days = max(0, int(settings.get("warranty_warn_days", 30) or 0))
                    self._send_json({
                        "version": APP_VERSION,
                        "author": APP_AUTHOR,
                        "monitoring_running": running,
                        "generated_at": (snapshot or {}).get("generated_at", ""),
                        "status_counts": counts,
                        "availability": avail,
                        "today_inspection": (snapshot or {}).get("today_inspection") or {},
                        "warranty_warnings": collect_warranty_warnings(targets, warn_days=warn_days),
                    })
                    return

                if path == "/api/targets":
                    self._send_json(sanitize_target_rows(targets, snapshot))
                    return

                if path == "/api/topology":
                    graph = build_topology_graph(
                        targets,
                        snapshot,
                        saved_positions=positions,
                        slow_threshold_ms=int(settings.get("slow_warning_threshold_ms", 0) or 0),
                    )
                    self._send_json(graph)
                    return

                if path == "/api/incidents":
                    self._send_json(parent_srv._cached_incidents(database, targets))
                    return

                self._send_json({"error": "not_found"}, status=HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/login":
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = -1
                    if length < 0 or length > _MAX_LOGIN_BODY_BYTES:
                        # The unread body would otherwise be parsed as the
                        # next request on this keep-alive connection.
                        self.close_connection = True
                        self._send_json({"error": "bad_request"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    raw_body = self.rfile.read(length).decode("utf-8", errors="ignore")
                    client = str(self.client_address[0])
                    remaining = parent_srv._reserve_login_attempt(client)
                    if remaining > 0:
                        page = _render_login_html(f"尝试次数过多，请 {int(remaining // 60) + 1} 分钟后再试。")
                        self._send_bytes(
                            HTTPStatus.TOO_MANY_REQUESTS, page.encode("utf-8"), "text/html; charset=utf-8",
                            {"Retry-After": str(int(remaining) + 1)},
                        )
                        return
                    form = parse_qs(raw_body)
                    pw = (form.get("password") or [""])[0]
                    if parent_srv._check_password(pw):
                        parent_srv._clear_login_failures(client)
                        token = parent_srv._issue_session()
                        cookie_val = f"{_SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/"
                        self._redirect("/", {"Set-Cookie": cookie_val})
                    else:
                        # The failure was already charged by _reserve_login_attempt.
                        parent_srv._logger.warning("Web大屏登录失败：来自 %s", client)
                        page = _render_login_html("密码或 PIN 不正确，请重试。")
                        self._send_bytes(HTTPStatus.UNAUTHORIZED, page.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/logout":
                    cookie = SimpleCookie()
                    try:
                        cookie.load(self.headers.get("Cookie", ""))
                        if _SESSION_COOKIE in cookie:
                            parent_srv._revoke_session(cookie[_SESSION_COOKIE].value)
                    except Exception:
                        pass
                    self._redirect("/login", {"Set-Cookie": f"{_SESSION_COOKIE}=; Max-Age=0; Path=/"})
                    return
                # Strictly read-only: reject every other write request.
                self._send_json({"error": "method_not_allowed"}, status=HTTPStatus.METHOD_NOT_ALLOWED)

            def do_PUT(self) -> None:  # noqa: N802
                self._send_json({"error": "method_not_allowed"}, status=HTTPStatus.METHOD_NOT_ALLOWED)

            def do_DELETE(self) -> None:  # noqa: N802
                self._send_json({"error": "method_not_allowed"}, status=HTTPStatus.METHOD_NOT_ALLOWED)

        try:
            server = ThreadingHTTPServer((bind_host, bind_port), _Handler)
            server.daemon_threads = True
        except OSError as error:
            self._logger.error("启动局域网只读 Web 大屏失败（%s:%s）：%s", bind_host, bind_port, error)
            return False, f"无法监听 {bind_host}:{bind_port}（{error}）"

        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="web-dashboard", daemon=True)
        self._thread.start()
        actual_host, actual_port = server.server_address[0], server.server_address[1]
        self._logger.info("局域网只读 Web 大屏已启动：http://%s:%d", actual_host, actual_port)
        return True, f"http://{actual_host}:{actual_port}"

    def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            self._logger.info("局域网只读 Web 大屏已停止")

    def apply_settings(self, settings: dict[str, Any]) -> tuple[bool, str]:
        """Start, restart, or stop the embedded server to match current settings."""
        enabled = bool(settings.get("web_dashboard_enabled", False))
        if not enabled:
            self.stop()
            return True, "已关闭"
        host = str(settings.get("web_dashboard_host", "127.0.0.1") or "127.0.0.1").strip()
        try:
            port = int(settings.get("web_dashboard_port", 8765))
        except (TypeError, ValueError):
            port = 8765
        password = str(settings.get("web_dashboard_password", "") or "")
        return self.start(host, port, password)
