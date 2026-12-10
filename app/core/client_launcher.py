"""Start local client programs (browser, SSH terminal, RDP) for the web UI.

Every child goes through :func:`app.utils.proc_env.spawn_clean`, so a frozen
Linux build never hands PyInstaller's ``LD_LIBRARY_PATH`` to system programs
(``webbrowser.open`` would).  Hosts must pass ``is_safe_host_argument`` before
they get here: cmd.exe and the ``-e`` terminals re-parse ``ssh <host>``.
"""
from __future__ import annotations

import os
import shutil
import sys
from urllib.parse import urlparse

from app.utils.netutil import is_safe_host_argument
from app.utils.proc_env import spawn_clean

# Kylin UKUI ships mate-terminal / ukui-terminal; the rest are fallbacks.
_LINUX_TERMINALS = (
    ("mate-terminal", lambda host: ["--", "ssh", host]),
    ("ukui-terminal", lambda host: ["-e", f"ssh {host}"]),
    ("gnome-terminal", lambda host: ["--", "ssh", host]),
    ("x-terminal-emulator", lambda host: ["-e", f"ssh {host}"]),
    ("xterm", lambda host: ["-e", f"ssh {host}"]),
)


def _spawn(args: list[str]) -> None:
    spawn_clean(args, start_new_session=sys.platform != "win32")


def open_url(url: str) -> tuple[bool, str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "只能打开 http/https 地址。"
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            _spawn(["open", url])
        elif shutil.which("xdg-open"):
            _spawn(["xdg-open", url])
        else:
            return False, f"未找到默认浏览器，请手动打开：{url}"
    except OSError as error:
        return False, f"无法打开浏览器：{error}"
    return True, f"已在默认浏览器打开 {url}"


def launch_ssh(host: str) -> tuple[bool, str]:
    if not is_safe_host_argument(host):
        return False, "主机地址不合法。"
    try:
        if sys.platform == "win32":
            spawn_clean(["cmd", "/c", "start", "cmd", "/k", f"ssh {host}"])
            return True, f"已启动 SSH 终端：{host}"
        for terminal, build_args in _LINUX_TERMINALS:
            if shutil.which(terminal):
                _spawn([terminal, *build_args(host)])
                return True, f"已启动 SSH 终端：{host}"
    except OSError as error:
        return False, f"无法启动 SSH 终端：{error}"
    return False, f"未找到图形终端，请手动执行：ssh {host}"


def launch_rdp(host: str) -> tuple[bool, str]:
    if not is_safe_host_argument(host):
        return False, "主机地址不合法。"
    try:
        if sys.platform == "win32":
            spawn_clean(["mstsc", f"/v:{host}"])
        elif shutil.which("remmina"):
            _spawn(["remmina", "-c", f"rdp://{host}"])
        elif shutil.which("xfreerdp"):
            _spawn(["xfreerdp", f"/v:{host}"])
        else:
            return False, "麒麟/Linux 远程桌面需要安装 Remmina 或 FreeRDP：sudo apt install remmina"
    except OSError as error:
        return False, f"无法启动远程桌面：{error}"
    return True, f"已启动远程桌面：{host}"
