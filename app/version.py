"""Single source of truth for application version, author attribution, and branding."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "网哨"
APP_EN_NAME = "NetworkMonitor"
APP_VERSION = "3.2.0"
APP_AUTHOR = "海星 (Haixing)"
APP_AUTHOR_SHORT = "海星"
APP_COPYRIGHT = f"Copyright (c) 2026 {APP_AUTHOR}"
APP_REPO_URL = "https://github.com/mhx2604696547/NetworkMonitor"
APP_LICENSE = "Apache-2.0"


def resource_path(relative_path: str) -> Path:
    """Resolve bundled static asset paths in both source and PyInstaller frozen modes."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return base / relative_path


def build_about_message(*, extra_contact: str | None = None) -> str:
    """Build the About dialog text without embedding private personal info in public source."""
    contact = (extra_contact if extra_contact is not None else os.environ.get("NETMON_CONTACT", "")).strip()
    lines = [
        f"{APP_NAME} ({APP_EN_NAME}) v{APP_VERSION}",
        "轻量免服务器的跨平台本地网络监控与运维工作台",
        "",
        "支持：Ping / TCP / HTTP(S) / SNMP 深度监测、深色监控大屏、",
        "交换机端口与资源采集、网段发现、排障工具箱与运维报告",
        "",
        f"作者：{APP_AUTHOR}",
        f"项目主页：{APP_REPO_URL}",
        f"开源协议：{APP_LICENSE}",
        APP_COPYRIGHT,
    ]
    if contact:
        lines.insert(7, f"联系维护：{contact}")
    return "\n".join(lines)
