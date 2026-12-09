"""Cross-platform autostart helper (Windows Registry / Linux XDG) and single-instance guard."""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Sequence

RUN_REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "NetworkMonitor"
MUTEX_NAME = "Global\\NetworkMonitor_SingleInstance_Mutex_v1"
ERROR_ALREADY_EXISTS = 183
LINUX_DESKTOP_FILENAME = "network-monitor.desktop"


def parse_launch_args(argv: Sequence[str] | None = None) -> dict[str, bool]:
    """Parse supported startup CLI flags without failing on unknown flags."""
    args = list(sys.argv[1:] if argv is None else argv)
    return {
        "autostart": "--autostart" in args,
        "ui_window": "--ui-window" in args,  # internal: the window subprocess
        "browser_mode": "--browser" in args,  # system browser --app= instead of pywebview
        "classic": "--classic" in args,  # legacy Tk interface for one release
    }


def build_autostart_command(executable: str | Path, *, frozen: bool = True) -> str:
    """Build the startup command string for silent tray startup."""
    exe = str(Path(executable))
    if frozen:
        return f'"{exe}" --autostart'
    return f'"{exe}" -m app.main --autostart'


def build_xdg_autostart_entry(exec_cmd: str, workdir: str | Path) -> str:
    """Build a FreeDesktop XDG .desktop entry compatible with Kylin UKUI / Ubuntu."""
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=网哨 (NetworkMonitor)\n"
        "Comment=Windows/Linux 桌面网络监控系统\n"
        f"Exec={exec_cmd}\n"
        f"Path={workdir}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        "X-UKUI-Autostart-enabled=true\n"
    )


def _linux_autostart_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return config_home / "autostart" / LINUX_DESKTOP_FILENAME


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """Enable or disable autostart on Windows (HKCU Run) or Linux/Kylin (XDG autostart)."""
    if sys.platform == "win32":
        if not getattr(sys, "frozen", False):
            return False, "源码运行模式不会写入开机自启，请打包为 NetworkMonitor.exe 后再启用。"
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REGISTRY_PATH, 0, winreg.KEY_SET_VALUE) as key:
                if enabled:
                    cmd = build_autostart_command(sys.executable, frozen=True)
                    winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                    return True, "已开启开机自启动（静默启动到系统托盘）。"
                try:
                    winreg.DeleteValue(key, RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
                return True, "已关闭开机自启动。"
        except OSError as error:
            return False, f"写入开机自启注册表失败：{error}"

    if sys.platform.startswith("linux"):
        desktop_file = _linux_autostart_path()
        try:
            if enabled:
                desktop_file.parent.mkdir(parents=True, exist_ok=True)
                frozen = bool(getattr(sys, "frozen", False))
                cmd = build_autostart_command(sys.executable, frozen=frozen)
                workdir = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parents[2]
                desktop_file.write_text(build_xdg_autostart_entry(cmd, workdir), encoding="utf-8")
                return True, f"已开启麒麟/Linux 开机自启动：{desktop_file}"
            desktop_file.unlink(missing_ok=True)
            return True, "已关闭开机自启动。"
        except OSError as error:
            return False, f"写入 Linux 自启动配置失败：{error}"

    return False, "当前操作系统暂不支持自动配置开机自启。"


_logger = logging.getLogger("network_monitor")


def default_lock_path() -> Path:
    """Per-user lock location: $XDG_RUNTIME_DIR (private, 0700) when usable.

    The shared /tmp fallback can be pre-created by another user; that case is
    detected and logged by SingleInstanceGuard instead of silently ignored.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_dir and os.path.isdir(runtime_dir) and os.access(runtime_dir, os.W_OK):
        return Path(runtime_dir) / "network-monitor.lock"
    return Path(tempfile.gettempdir()) / f"network-monitor-{os.getuid()}.lock"


class SingleInstanceGuard:
    """Prevent running two instances of NetworkMonitor simultaneously on Windows or Linux."""

    def __init__(self, mutex_name: str = MUTEX_NAME, lock_path: Path | None = None) -> None:
        self._mutex_name = mutex_name
        self._handle: int | None = None
        self._lock_path = lock_path
        self._lock_file: object | None = None

    def acquire(self) -> bool:
        """Return True if this process owns the singleton lock, False if another exists."""
        if sys.platform == "win32":
            try:
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.CreateMutexW(None, False, self._mutex_name)
                if not handle:
                    return True
                last_error = kernel32.GetLastError()
                if last_error == ERROR_ALREADY_EXISTS:
                    kernel32.CloseHandle(handle)
                    return False
                self._handle = int(handle)
                return True
            except Exception:
                return True

        if sys.platform.startswith("linux"):
            import fcntl

            path = self._lock_path or default_lock_path()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                # O_NOFOLLOW: never follow a symlink planted at the lock path.
                fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except OSError as error:
                _logger.warning("无法创建单实例锁 %s（%s），本次启动未启用防多开保护", path, error)
                return True
            fh = os.fdopen(fd, "r+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                return False
            except OSError as error:
                fh.close()
                _logger.warning("单实例锁 %s 加锁失败（%s），本次启动未启用防多开保护", path, error)
                return True
            # Truncate only once we own the lock, so a second launch never
            # wipes the running instance's PID.
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
            self._lock_file = fh
            return True

        return True

    def release(self) -> None:
        if self._handle is not None and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        if self._lock_file is not None:
            try:
                self._lock_file.close()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._lock_file = None
