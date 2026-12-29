"""Hearing from the desktop that the screen is locked or the computer goes to sleep. Where nobody tells (a desktop
without these signals), the ten minutes without use and the check for a sleep in ``SessionHost.tick`` remain."""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable

from app.utils.proc_env import spawn_clean

logger = logging.getLogger("network_monitor.session_host")
# Ends the program when our end of its input closes, which also happens when this process is killed.
_WHILE_WE_LIVE = ("sh", "-c", '"$@" & cat >/dev/null; kill $! 2>/dev/null', "sh")
_SYSTEM = ("type='signal',interface='org.freedesktop.login1.Manager',member='PrepareForSleep'", "type='signal',interface='org.freedesktop.login1.Session',member='Lock'")
_DESKTOP = tuple(f"type='signal',interface='{name}',member='ActiveChanged'" for name in (
    "org.freedesktop.ScreenSaver", "org.gnome.ScreenSaver", "org.mate.ScreenSaver", "org.ukui.ScreenSaver", "org.cinnamon.ScreenSaver"))


def follow_dbus(lines: Iterable[str], on_lock: Callable[[], None]) -> None:
    """What ``dbus-monitor`` prints: a line for each signal, then its values."""
    waiting = False
    for line in lines:
        if line.startswith("signal"):
            waiting = "member=ActiveChanged" in line or "member=PrepareForSleep" in line
            if line.rstrip().endswith("member=Lock"):
                on_lock()
        elif waiting:
            waiting = False
            if line.strip() == "boolean true":  # false: it is over
                on_lock()


class SystemWatch:
    def __init__(self, on_lock: Callable[[], None]) -> None:
        self._on_lock = on_lock
        self._children: list[subprocess.Popen] = []

    def start(self) -> None:
        if sys.platform == "win32":
            threading.Thread(target=self._windows, name="nm-host-session-events", daemon=True).start()
            return
        if (program := shutil.which("dbus-monitor")) is None:
            logger.info("当前系统没有 dbus-monitor，锁屏时不会立即锁定保险箱，仍按闲置时间锁定")
            return
        for bus, rules in (("--system", _SYSTEM), ("--session", _DESKTOP)):
            try:
                child = spawn_clean([*_WHILE_WE_LIVE, program, bus, *rules], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
            except OSError:
                continue
            self._children.append(child)
            threading.Thread(target=follow_dbus, args=(child.stdout, self._on_lock), name="nm-host-session-events", daemon=True).start()

    def stop(self) -> None:
        for child in self._children:
            if child.stdin is not None:
                child.stdin.close()
        for child in self._children:
            try:
                child.wait(2)
            except subprocess.TimeoutExpired:
                child.kill()

    def _windows(self) -> None:
        try:
            _windows_messages(self._on_lock)
        except Exception as error:
            logger.warning("无法接收 Windows 锁屏通知（%s），仍按闲置时间锁定保险箱", type(error).__name__)


def _windows_messages(on_lock: Callable[[], None]) -> None:
    """A window that is never shown, for WM_WTSSESSION_CHANGE (lock) and WM_POWERBROADCAST (sleep)."""
    import ctypes
    from ctypes import wintypes

    session_change, power, locked, suspend = 0x02B1, 0x0218, 0x7, 0x4
    user = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    sessions = ctypes.WinDLL("wtsapi32", use_last_error=True)  # type: ignore[attr-defined]
    procedure = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)  # type: ignore[attr-defined]
    user.DefWindowProcW.restype, user.DefWindowProcW.argtypes = ctypes.c_ssize_t, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user.CreateWindowExW.restype = wintypes.HWND
    user.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4, wintypes.HWND, wintypes.HANDLE,
                                     wintypes.HANDLE, ctypes.c_void_p]
    sessions.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]

    class WindowClass(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("proc", procedure), ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int), ("instance", wintypes.HANDLE),
                    ("icon", wintypes.HANDLE), ("cursor", wintypes.HANDLE), ("brush", wintypes.HANDLE), ("menu", wintypes.LPCWSTR), ("name", wintypes.LPCWSTR)]

    @procedure
    def on_message(window: int, message: int, first: int, second: int) -> int:
        if (message, first) in ((session_change, locked), (power, suspend)):
            threading.Thread(target=on_lock, daemon=True).start()  # Windows waits for this answer
        return user.DefWindowProcW(window, message, first, second)

    kind = WindowClass(proc=on_message, name="NetworkMonitorSessionHost")
    if not user.RegisterClassW(ctypes.byref(kind)):
        raise OSError("RegisterClassW")
    # Not one for messages only: those get no broadcasts, and sleep is told by one.
    window = user.CreateWindowExW(0, kind.name, None, 0, 0, 0, 0, 0, None, None, None, None)
    if not window or not sessions.WTSRegisterSessionNotification(window, 0):
        raise OSError("WTSRegisterSessionNotification")
    message = wintypes.MSG()
    while user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        user.DispatchMessageW(ctypes.byref(message))
