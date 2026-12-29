"""Start local client programs (browser, SSH terminal, RDP) for the web UI.

Every child goes through :func:`app.utils.proc_env.spawn_clean`, so a frozen
Linux build never hands PyInstaller's ``LD_LIBRARY_PATH`` to system programs
(``webbrowser.open`` would).  Hosts must pass ``is_safe_host_argument`` before
they get here: cmd.exe and the ``-e`` terminals re-parse ``ssh <host>``.

A password is never part of a command, a file or a message here, and a message
names the host only: an address may hold a login or a token.
"""
from __future__ import annotations

import os
import secrets
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path

from app.utils.address import AddressError, format_host_port, parse_address, strip_login
from app.utils.netutil import is_safe_host_argument, is_safe_username
from app.utils.proc_env import spawn_clean

# Kylin UKUI ships mate-terminal / ukui-terminal; the rest are fallbacks.
_LINUX_TERMINALS = (
    ("mate-terminal", lambda command: ["--", *command]),
    ("ukui-terminal", lambda command: ["-e", shlex.join(command)]),
    ("gnome-terminal", lambda command: ["--", *command]),
    ("x-terminal-emulator", lambda command: ["-e", shlex.join(command)]),
    ("xterm", lambda command: ["-e", shlex.join(command)]),
)
FREERDP = ("xfreerdp3", "xfreerdp")
SSH_PORT, RDP_PORT = 22, 3389
RDP_FILE_SECONDS = 30  # mstsc has read the file long before


def _spawn(args: list[str]) -> None:
    spawn_clean(args, start_new_session=sys.platform != "win32")


def terminal() -> str | None:
    return next((name for name, _args in _LINUX_TERMINALS if shutil.which(name)), None)


def _in_terminal(command: list[str]) -> bool:
    """The password is asked for in the terminal by the program itself."""
    for name, build_args in _LINUX_TERMINALS:
        if shutil.which(name):
            _spawn([name, *build_args(command)])
            return True
    return False


def open_url(url: str) -> tuple[bool, str]:
    url = strip_login(url)
    try:
        parsed = parse_address(url)
    except AddressError as error:
        return False, str(error)
    if parsed.scheme not in ("http", "https"):
        return False, "只能打开 http/https 地址。"
    where = format_host_port(parsed.host, parsed.port)
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            _spawn(["open", url])
        elif shutil.which("xdg-open"):
            _spawn(["xdg-open", url])
        else:
            return False, f"未找到默认浏览器，请手动打开 {where} 的页面。"
    except OSError as error:
        return False, f"无法打开浏览器：{error.strerror or type(error).__name__}"
    return True, f"已在默认浏览器打开 {where}"


def _checked(host: str, port: int | None, username: str) -> str:
    """What is wrong with the arguments; empty if they are safe for a command line."""
    if not is_safe_host_argument(host):
        return "主机地址不合法。"
    if port is not None and not (type(port) is int and 1 <= port <= 65535):
        return "端口不合法。"
    if username and not is_safe_username(username):
        return "账号中有不能用于命令行的字符。"
    return ""


def ssh_command(host: str, port: int | None = None, username: str = "") -> list[str]:
    return ["ssh", *(["-p", str(port)] if port and port != SSH_PORT else []), *(["-l", username] if username else []), host]


def launch_ssh(host: str, port: int | None = None, username: str = "") -> tuple[bool, str]:
    if wrong := _checked(host, port, username):
        return False, wrong
    command, where = ssh_command(host, port, username), format_host_port(host, port)
    try:
        if sys.platform == "win32":
            spawn_clean(["cmd", "/c", "start", "cmd", "/k", " ".join(command)])
        elif not _in_terminal(command):
            return False, f"未找到图形终端，请手动执行：{' '.join(command)}"
    except OSError as error:
        return False, f"无法启动 SSH 终端：{error.strerror or type(error).__name__}"
    return True, f"已启动 SSH 终端：{where}"


def _rdp_directory() -> Path:
    from app.desktop_shell import default_runtime_dir

    return default_runtime_dir() / "rdp"


def sweep_rdp_files(older_than: float = RDP_FILE_SECONDS) -> None:
    """Those whose timer never came because the program ended."""
    for path in _rdp_directory().glob("*.rdp"):
        try:
            if time.time() - path.stat().st_mtime >= older_than:
                path.unlink()
        except OSError:
            pass


def write_rdp_file(host: str, port: int | None = None, username: str = "") -> Path:
    """Only this user can read it, it holds no password, and it is gone after ``RDP_FILE_SECONDS``."""
    from app.utils.private_files import ensure_private_file_permissions, write_private_file

    sweep_rdp_files()
    lines = [f"full address:s:{format_host_port(host, port or RDP_PORT)}", "prompt for credentials:i:1", "authentication level:i:2"]
    if username:
        lines.append(f"username:s:{username}")
    path = write_private_file(_rdp_directory() / f"nm-{secrets.token_hex(8)}.rdp", "\n".join(lines) + "\n")  # text mode: CRLF on Windows
    if not ensure_private_file_permissions(path):
        path.unlink(missing_ok=True)
        raise OSError(0, "无法限制临时文件的权限")
    timer = threading.Timer(RDP_FILE_SECONDS, path.unlink, kwargs={"missing_ok": True})
    timer.daemon = True
    timer.start()
    return path


def launch_rdp(host: str, port: int | None = None, username: str = "") -> tuple[bool, str]:
    if wrong := _checked(host, port, username):
        return False, wrong
    where = format_host_port(host, port)
    try:
        if sys.platform == "win32":
            spawn_clean(["mstsc", str(write_rdp_file(host, port, username))])
        elif freerdp := next((name for name in FREERDP if shutil.which(name)), None):
            # It asks for the password and about the certificate in its terminal.
            command = [freerdp, f"/v:{where}", *([f"/u:{username}"] if username else [])]
            if not _in_terminal(command):
                _spawn(command)
        elif shutil.which("remmina"):
            _spawn(["remmina", "-c", f"rdp://{username + '@' if username else ''}{where}"])
        else:
            return False, "麒麟/Linux 远程桌面需要安装 FreeRDP 或 Remmina：sudo apt install freerdp2-x11 或 remmina"
    except OSError as error:
        return False, f"无法启动远程桌面：{error.strerror or type(error).__name__}"
    return True, f"已启动远程桌面：{where}"
