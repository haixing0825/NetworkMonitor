"""What this installation can do on this computer, for the page to show or hide (V4.4 P1-5).

``supported`` means: can be tried now. ``reason`` ``not_verified`` means that nobody has tried it on a real computer of
this kind yet; that is said, never hidden. Change it to ``ok`` only together with the record of an acceptance test.
"""
from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import sys
from typing import Any

from app.core.client_launcher import FREERDP, terminal
from app.version import APP_VERSION

CONTRACT_VERSION = 1
REASONS = ("ok", "not_verified", "phase_not_released", "not_installed", "host_not_available")
LIMITS = {"session_tabs_max": 8, "clipboard_clear_seconds": 30, "vault_idle_lock_seconds": 600, "import_max_bytes": 10 * 1024 * 1024,
          "import_max_rows": 5000}  # rows: as in ledger_import.MAX_ROWS

_PHASE_2 = {
    "embedded_tabs": ("内嵌网页标签将在后续版本提供。", "external_open"),
    "isolated_session": ("隔离登录会话将在后续版本提供。", "external_open"),
    "web_autofill": ("网页自动填充将在后续版本提供。", "protected_copy"),
    "cert_pinning": ("设备证书固定将在后续版本提供。", "external_open"),
    "ssh_embedded": ("内嵌 SSH 终端将在后续版本提供。", "ssh_external"),
}


def host_installed() -> bool:
    try:
        return importlib.util.find_spec("app.session_host.server") is not None
    except (ImportError, ValueError):
        return False


def _feature(supported: bool, reason: str, message: str, fallback: str | None = None) -> dict[str, Any]:
    return {"supported": supported, "reason": reason, "message": message, "fallback": fallback}


def _program(there: bool, what: str, missing: str, fallback: str | None = None) -> dict[str, Any]:
    if not there:
        return _feature(False, "not_installed", missing, fallback)
    return _feature(True, "not_verified", f"{what}可以使用，但尚未在此类系统上完成实机验收。", fallback)


def _hosted(there: bool, what: str) -> dict[str, Any]:
    if not there:
        return _feature(False, "host_not_available", f"此安装不包含登录会话组件，{what}不可用；监控不受影响。")
    return _feature(True, "not_verified", f"{what}可以使用，但尚未在此类系统上完成实机验收。")


def _platform() -> dict[str, str]:
    distro = ""
    if sys.platform.startswith("linux"):
        try:
            release = platform.freedesktop_os_release()
            distro = f"{release.get('ID', '')} {release.get('VERSION_ID', '')}".strip()
        except OSError:
            pass
    elif sys.platform == "win32":
        distro = platform.release()
    return {"os": {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux"), "distro": distro or "unknown",
            "arch": platform.machine().lower() or "unknown", "session": os.environ.get("XDG_SESSION_TYPE", "") or "unknown",
            "shell": "browser" if "--browser" in sys.argv or importlib.util.find_spec("webview") is None else "pywebview"}


def report() -> dict[str, Any]:
    windows, host = sys.platform == "win32", host_installed()
    features = {name: _feature(False, "phase_not_released", message, fallback) for name, (message, fallback) in _PHASE_2.items()}
    features["external_open"] = _program(windows or bool(shutil.which("xdg-open")), "用默认浏览器打开", "未找到默认浏览器，请手动打开设备页面。")
    features["ssh_external"] = _program(windows and bool(shutil.which("ssh")) or not windows and terminal() is not None and bool(shutil.which("ssh")),
                                        "用系统 SSH 终端登录", "未找到系统 SSH 客户端或图形终端。")
    features["rdp"] = _program(windows or any(map(shutil.which, (*FREERDP, "remmina"))), "用系统远程桌面登录", "未找到远程桌面客户端，请安装 FreeRDP 或 Remmina。")
    features["vault"] = _hosted(host, "密码保险箱")
    features["excel_import"] = _hosted(host, "Excel 导入")
    # Windows can keep a copied password out of the clipboard history; for Linux desktops nobody has shown it.
    features["protected_copy"] = _hosted(host, "受保护的复制") if windows or not host else _feature(
        False, "not_verified", "受保护的复制尚未在麒麟/Linux 桌面上验证，暂不提供。")
    return {"contract_version": CONTRACT_VERSION, "app_version": APP_VERSION, "platform": _platform(), "features": features, "limits": dict(LIMITS)}
