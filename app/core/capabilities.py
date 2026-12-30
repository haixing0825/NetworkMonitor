"""What this installation can do on this computer, for the page to show or hide (V4.4 P1-5).

``supported`` means: can be tried now. ``reason`` ``not_verified`` means that nobody has tried it on a real computer of
this kind yet; that is said, never hidden. Change it to ``ok`` only together with the record of an acceptance test.
"""
from __future__ import annotations

import ctypes
import importlib.util
import os
import platform
import shutil
import sys
from typing import Any

from app.core.client_launcher import FREERDP, terminal
from app.version import APP_VERSION

CONTRACT_VERSION = 1
REASONS = ("ok", "not_verified", "not_supported", "not_installed", "host_not_available")
LIMITS = {"min_free_memory_mb": 1024, "round_group_batch_limit": 6, "clipboard_clear_seconds": 30, "vault_idle_lock_seconds": 600, "import_max_bytes": 10 * 1024 * 1024,
          "import_max_rows": 5000}  # rows: as in ledger_import.MAX_ROWS

SMALL_MEMORY = 10 * 1024 ** 3
SMALL_TABS, USUAL_TABS = (8, 12), (12, 20)  # from here on the page warns; more there cannot be

# What the built-in browser gives, and what there is without it.
_BROWSER = {"embedded_tabs": ("内嵌网页标签", "external_open"), "isolated_session": ("隔离登录会话", "external_open"),
            "web_autofill": ("网页自动填充", "protected_copy"), "cert_pinning": ("设备证书固定", "external_open")}
_TERMINAL = ("paramiko", "wsproto")
_DOTNET = ("clr", "pythonnet")  # both from pythonnet; there is another package that is called "clr"
# Where the WebView2 runtime leaves its version ("pv"), for all users or for this one.
_WEBVIEW2 = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_WEBVIEW2_KEYS = (("HKEY_LOCAL_MACHINE", rf"SOFTWARE\WOW6432Node\{_WEBVIEW2}"), ("HKEY_LOCAL_MACHINE", rf"SOFTWARE\{_WEBVIEW2}"),
                  ("HKEY_CURRENT_USER", rf"Software\{_WEBVIEW2}"))


def _found(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ImportError:
        return False
    except ValueError:  # loaded, but without a spec: so is "clr" as soon as .NET runs
        return sys.modules.get(module) is not None


def host_installed() -> bool:
    return _found("app.session_host.server")


def browser_component_installed() -> bool:
    """The part of the host that shows pages with WebView2. A build may lack it."""
    return _found("app.session_host.browser_win")


def browser_modules_missing() -> list[str]:
    """What the browser component needs to reach WebView2. Looked up only: loading it would start .NET."""
    return [module for module in _DOTNET if not _found(module)]


def terminal_modules_missing() -> list[str]:
    return [module for module in _TERMINAL if not _found(module)]


def webview2_version() -> str:
    """Of the runtime on this computer; empty: there is none."""
    if sys.platform != "win32":
        return ""
    import winreg

    for root, path in _WEBVIEW2_KEYS:
        try:
            with winreg.OpenKey(getattr(winreg, root), path) as key:
                version = str(winreg.QueryValueEx(key, "pv")[0]).strip()
        except OSError:
            continue
        if version not in ("", "0.0.0.0"):
            return version
    return ""


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), *((name, ctypes.c_ulonglong) for name in (
        "total", "available", "total_page", "available_page", "total_virtual", "available_virtual", "available_extended"))]


def total_memory_bytes() -> int | None:
    """None: the system does not say."""
    try:
        if sys.platform == "win32":
            status = _MemoryStatus()
            status.length = ctypes.sizeof(status)
            return int(status.total) if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return None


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


def _browser(windows: bool, host: bool) -> dict[str, dict[str, Any]]:
    """All of it or nothing: pages, their separate logins, filling in and certificates are one component."""
    if not windows:
        reason, why = "not_supported", "仅在 Windows 上提供；此系统的网页登录使用系统浏览器打开。"
    elif not host:
        reason, why = "host_not_available", "不可用：此安装不包含登录会话组件；网页登录使用系统浏览器打开。"
    elif not browser_component_installed():
        reason, why = "host_not_available", "不可用：此安装不包含内嵌浏览器组件；网页登录使用系统浏览器打开。"
    elif missing := browser_modules_missing():
        reason, why = "not_installed", f"不可用：此安装缺少 pythonnet 组件（{'、'.join(missing)}）；网页登录使用系统浏览器打开。"
    elif not webview2_version():
        reason, why = "not_installed", "不可用：未检测到 Microsoft Edge WebView2 运行时，请安装后重试；网页登录暂用系统浏览器打开。"
    else:
        return {name: _hosted(True, what) for name, (what, _fallback) in _BROWSER.items()}
    return {name: _feature(False, reason, what + why, fallback) for name, (what, fallback) in _BROWSER.items()}


def _terminal(host: bool) -> dict[str, Any]:
    if host and (missing := terminal_modules_missing()):
        return _feature(False, "not_installed", f"内嵌 SSH 终端不可用：此安装缺少 {'、'.join(missing)} 组件，请使用系统 SSH 终端。", "ssh_external")
    return {**_hosted(host, "内嵌 SSH 终端"), "fallback": None if host else "ssh_external"}


def _limits() -> dict[str, int]:
    memory = total_memory_bytes()
    soft, most = USUAL_TABS if memory is not None and memory > SMALL_MEMORY else SMALL_TABS
    return {"session_tabs_soft": soft, "session_tabs_max": most, **LIMITS}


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
    features = {**_browser(windows, host), "ssh_embedded": _terminal(host)}
    features["external_open"] = _program(windows or bool(shutil.which("xdg-open")), "用默认浏览器打开", "未找到默认浏览器，请手动打开设备页面。")
    features["ssh_external"] = _program(windows and bool(shutil.which("ssh")) or not windows and terminal() is not None and bool(shutil.which("ssh")),
                                        "用系统 SSH 终端登录", "未找到系统 SSH 客户端或图形终端。")
    features["rdp"] = _program(windows or any(map(shutil.which, (*FREERDP, "remmina"))), "用系统远程桌面登录", "未找到远程桌面客户端，请安装 FreeRDP 或 Remmina。")
    features["vault"] = _hosted(host, "密码保险箱")
    features["excel_import"] = _hosted(host, "Excel 导入")
    # Windows can keep a copied password out of the clipboard history; for Linux desktops nobody has shown it.
    features["protected_copy"] = _hosted(host, "受保护的复制") if windows or not host else _feature(
        False, "not_verified", "受保护的复制尚未在麒麟/Linux 桌面上验证，暂不提供。")
    return {"contract_version": CONTRACT_VERSION, "app_version": APP_VERSION, "platform": _platform(), "features": features,
            "degraded_reasons": {name: feature["message"] for name, feature in features.items() if not feature["supported"]}, "limits": _limits()}
