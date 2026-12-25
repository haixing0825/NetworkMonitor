"""Settings, notification-channel test, topology layout and local-system routes."""
from __future__ import annotations

import logging
import math
import sys
import threading
from pathlib import Path
from typing import Annotated, Any, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Body, HTTPException, Request

from app.core import client_launcher
from app.core.desktop_alert import as_bool
from app.core.target_schema import LOG_LEVEL_LABELS, STARTUP_VIEW_LABELS, extract_host
from app.core.web_server import exposed_without_password_message, is_loopback_host
from app.integrations.notifiers import parse_custom_headers, render_custom_payload, test_single_channel
from app.utils.autostart import set_autostart
from app.utils.config import DEFAULT_SETTINGS, REDACTED_SETTING_KEYS
from app.utils.database import MonitorDatabase
from app.utils.netutil import is_safe_host_argument
from app.utils.shortcut import create_desktop_shortcut
from app.web.security_shared import SECRET_MASK, mask_settings_secrets, merge_masked_secrets

MASK_PLACEHOLDER = SECRET_MASK
CHANNELS = ("wechat", "dingtalk", "feishu", "custom")
CLIENT_KINDS = ("ssh", "rdp", "browser")
MAX_LAYOUT_NODES = 5000
# Bookkeeping keys the UI must never write.
_INTERNAL_SETTING_KEYS = frozenset({"config_version", "shortcut_offered", "maintenance_windows"})
EDITABLE_SETTING_KEYS = frozenset(DEFAULT_SETTINGS) - _INTERNAL_SETTING_KEYS
# (key, minimum, maximum, label); None means unbounded on that side.
_INT_RULES: tuple[tuple[str, int | None, int | None, str], ...] = (
    ("ping_count", 1, 10, "Ping 包数量"),
    ("ping_timeout_ms", 100, 10000, "Ping 超时（毫秒）"),
    ("history_retention_days", 1, 365, "历史保留天数"),
    ("failure_threshold", 1, None, "连续失败告警阈值"),
    ("cooldown_minutes", 0, None, "告警冷却时间"),
    ("slow_warning_threshold_ms", 0, None, "慢响应阈值"),
    ("slow_warning_consecutive", 1, None, "慢响应连续次数"),
    ("correlation_alert_threshold", 0, None, "关联告警阈值"),
    ("unknown_escalate_cycles", 2, 60, "未知升级连续次数"),
    ("unknown_escalate_percent", 5, 100, "未知升级占比(%)"),
    ("aggregate_min_checks", 2, 50, "共同异常最少检查项"),
    ("disk_warn_mb", 0, 1048576, "磁盘预警剩余空间（MB）"),
    ("disk_warn_percent", 0, 90, "磁盘预警剩余占比（%）"),
    ("disk_protect_mb", 0, 1048576, "磁盘保护剩余空间（MB）"),
    ("maintenance_grace_seconds", 0, 3600, "维护结束后的宽限（秒）"),
    ("snmp_cpu_threshold", 0, 100, "SNMP CPU 阈值"),
    ("snmp_mem_threshold", 0, 100, "SNMP 内存阈值"),
    ("snmp_disk_threshold", 0, 100, "SNMP 磁盘阈值"),
    ("snmp_temp_threshold", 0, 150, "SNMP 温度阈值"),
    ("snmp_port_error_threshold", 0, None, "端口错包阈值"),
    ("tls_expiry_warn_days", 0, None, "证书到期提醒天数"),
    ("warranty_warn_days", 0, None, "维保到期提醒天数"),
    ("web_dashboard_port", 1, 65535, "局域网只读大屏端口"),
)
JsonBody = Annotated[Any, Body()]
OptionalJsonBody = Annotated[Optional[dict[str, Any]], Body()]


def _range_text(low: int | None, high: int | None) -> str:
    if high is None:
        return f"不能小于 {low}"
    return f"必须在 {low}-{high} 范围内"


def validate_settings(draft: dict[str, Any]) -> dict[str, Any]:
    """Coerce and check a full settings draft; raises ``ValueError`` (Chinese message).

    The rules are the desktop settings dialog's, plus the C1 rule that the LAN
    dashboard may not listen off-loopback without a password.
    """
    value = dict(draft)
    for key, low, high, label in _INT_RULES:
        try:
            number = int(float(str(value.get(key, DEFAULT_SETTINGS[key])).strip()))
        except (TypeError, ValueError):
            raise ValueError(f"{label}必须是有效数字。") from None
        if (low is not None and number < low) or (high is not None and number > high):
            raise ValueError(f"{label}{_range_text(low, high)}。")
        value[key] = number
    if 0 < value["disk_warn_mb"] < value["disk_protect_mb"]:
        raise ValueError("磁盘保护的剩余空间不能大于预警的剩余空间。")
    try:
        value["snmp_ddm_low_rx_dbm"] = float(value.get("snmp_ddm_low_rx_dbm", DEFAULT_SETTINGS["snmp_ddm_low_rx_dbm"]))
    except (TypeError, ValueError):
        raise ValueError("光模块收光下限必须是有效数字。") from None
    if not math.isfinite(value["snmp_ddm_low_rx_dbm"]):
        raise ValueError("光模块收光下限必须是有效数字。")
    for key, default in DEFAULT_SETTINGS.items():
        if isinstance(default, bool):
            value[key] = as_bool(value.get(key, default))
        elif isinstance(default, str):
            value[key] = str(value.get(key) if value.get(key) is not None else default).strip()
    for key, label in (("daily_report_time", "报告时间"), ("config_backup_time", "配置备份时间")):
        parts = value[key].split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts) or not (0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59):
            raise ValueError(f"{label}格式应为 HH:MM。")
    if value["log_level"] not in LOG_LEVEL_LABELS:
        value["log_level"] = "INFO"
    if value["startup_view"] not in STARTUP_VIEW_LABELS:
        value["startup_view"] = "wall"
    if value["custom_webhook_enabled"]:
        parse_custom_headers(value["custom_webhook_headers"])
        if value["custom_webhook_template"]:
            render_custom_payload(
                value["custom_webhook_template"],
                {"title": "t", "content": "c", "level": "info", "target": "x", "timestamp": "2026-01-01T00:00:00"},
            )
    value["web_dashboard_host"] = value["web_dashboard_host"] or "127.0.0.1"
    host = value["web_dashboard_host"]
    if value["web_dashboard_enabled"] and not value["web_dashboard_password"] and not is_loopback_host(host):
        raise ValueError(exposed_without_password_message(host))
    return value


def build_settings_system_router(runtime: Any, edit_lock: threading.Lock | None = None) -> APIRouter:
    router = APIRouter()
    edit_lock = edit_lock or threading.Lock()
    logger = logging.getLogger("network_monitor.web")

    def current_settings() -> dict[str, Any]:
        return runtime.get_state_snapshot()["settings"]

    def unmasked(draft: dict[str, Any]) -> dict[str, Any]:
        return merge_masked_secrets(current_settings(), draft, REDACTED_SETTING_KEYS)

    @router.get("/settings")
    def get_settings() -> dict[str, Any]:
        return mask_settings_secrets(current_settings())

    @router.put("/settings")
    def put_settings(request: Request, body: JsonBody) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="设置格式无效。")
        with edit_lock:  # a maintenance window added meanwhile must not get lost
            existing = current_settings()
            draft = {**existing, **{k: v for k, v in body.items() if k in EDITABLE_SETTING_KEYS}}
            try:
                new_settings = validate_settings(unmasked(draft))
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from None
            warnings: list[str] = []
            if new_settings["autostart_enabled"] != as_bool(existing.get("autostart_enabled", False)):
                ok, message = set_autostart(new_settings["autostart_enabled"])
                if not ok:
                    warnings.append(message)
            runtime.update_settings(new_settings)
        lan_status = getattr(request.app.state, "lan_status", None)
        lan = lan_status() if callable(lan_status) else None
        if lan and lan.get("error"):
            warnings.append(str(lan["error"]))
        return {"settings": mask_settings_secrets(new_settings), "warnings": warnings, "lan_dashboard": lan}

    @router.post("/settings/test-channel")
    def test_channel(body: JsonBody) -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("channel") not in CHANNELS:
            raise HTTPException(status_code=400, detail="未知通知渠道。")
        draft = body.get("settings") if isinstance(body.get("settings"), dict) else {}
        ok, message = test_single_channel(body["channel"], unmasked(draft), logger)
        return {"ok": bool(ok), "message": message}

    @router.put("/topology/layout")
    def save_layout(body: JsonBody) -> dict[str, Any]:
        if not isinstance(body, dict) or len(body) > MAX_LAYOUT_NODES:
            raise HTTPException(status_code=400, detail="拓扑坐标格式无效。")
        positions: dict[str, dict[str, float]] = {}
        for name, pos in body.items():
            try:
                x, y = float(pos["x"]), float(pos["y"])
            except (TypeError, KeyError, ValueError):
                raise HTTPException(status_code=400, detail=f"节点「{name}」的坐标无效。") from None
            if not (math.isfinite(x) and math.isfinite(y)):
                raise HTTPException(status_code=400, detail=f"节点「{name}」的坐标无效。")
            positions[str(name)] = {"x": x, "y": y}
        runtime.save_topology_positions(positions)
        return {"saved": len(positions)}

    @router.post("/system/quit")
    def quit_daemon() -> dict[str, Any]:
        # Same path as the tray's 退出, so the UI can still quit when no tray is available.
        runtime.event_queue.put({"event": "tray_exit"})
        return {"ok": True, "message": "网哨正在退出，后台监控将停止。"}

    @router.post("/system/create-shortcut")
    def create_shortcut() -> dict[str, Any]:
        if not getattr(sys, "frozen", False):
            raise HTTPException(status_code=409, detail="仅安装后的程序可以创建桌面快捷方式。")
        if not create_desktop_shortcut(Path(sys.executable)):
            raise HTTPException(status_code=500, detail="创建桌面快捷方式失败。")
        return {"ok": True, "message": "桌面快捷方式已创建。"}

    @router.post("/system/open-lan-dashboard")
    def open_lan_dashboard() -> dict[str, Any]:
        settings = current_settings()
        if not as_bool(settings.get("web_dashboard_enabled", False)):
            raise HTTPException(status_code=409, detail="局域网只读大屏未启用，请先在系统设置中开启。")
        host = str(settings.get("web_dashboard_host") or "127.0.0.1").strip()
        open_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        if ":" in open_host:
            open_host = f"[{open_host}]"
        port = int(settings.get("web_dashboard_port", 8765) or 8765)
        ok, message = client_launcher.open_url(f"http://{open_host}:{port}/")
        if not ok:
            raise HTTPException(status_code=500, detail=message)
        return {"ok": True, "message": message}

    @router.post("/system/launch-client")
    def launch_client(body: OptionalJsonBody = None) -> dict[str, Any]:
        body = body or {}
        kind = body.get("kind")
        if kind not in CLIENT_KINDS:
            raise HTTPException(status_code=400, detail="不支持的客户端类型。")
        address = str(body.get("address") or "").strip()
        key = str(body.get("target_key") or "")
        if key:
            target = next((t for t in runtime.get_state_snapshot()["targets"] if MonitorDatabase.target_key(t) == key), None)
            if target is None:
                raise HTTPException(status_code=404, detail="监控目标不存在或已被删除。")
            address = str(target.get("address") or "").strip()
        if not address:
            raise HTTPException(status_code=400, detail="缺少目标地址。")
        if kind == "browser":
            url = address if "://" in address else f"http://{extract_host(address)}"
            if urlparse(url).scheme not in ("http", "https"):
                raise HTTPException(status_code=400, detail="只能打开 http/https 地址。")
            ok, message = client_launcher.open_url(url)
        else:
            host = extract_host(address)
            if not is_safe_host_argument(host):
                raise HTTPException(status_code=400, detail="主机地址不合法。")
            ok, message = (client_launcher.launch_ssh if kind == "ssh" else client_launcher.launch_rdp)(host)
        if not ok:
            raise HTTPException(status_code=400, detail=message)
        return {"ok": True, "message": message}

    return router
