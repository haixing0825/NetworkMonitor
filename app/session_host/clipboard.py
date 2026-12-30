"""Putting a password on the clipboard so that it goes away again. The page never gets it."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from app.utils.proc_env import clean_subprocess_env

CLEAR_AFTER_SECONDS = 30
RETRY_SECONDS = 5


class ClipboardError(Exception):
    """The text can be shown."""


class ClipboardUnavailable(ClipboardError):
    """There is no clipboard that we can use, nor will there be one in a few seconds."""


class Backend:
    warning: str | None = None  # what the user should know about this clipboard

    def write(self, text: str) -> None:
        raise ClipboardUnavailable("当前系统不支持由网哨写入剪贴板，请使用“查看密码”后手动输入。")

    def clear_if(self, ours: Callable[[str], bool]) -> bool:
        """Empties the clipboard if it holds what ``ours`` accepts."""
        return False


class LinuxClipboard(Backend):
    """wl-clipboard, xclip or xsel. They get the text through a pipe: arguments can be read by everybody."""

    warning = "当前桌面的剪贴板历史工具可能会保留这条密码；如启用了此类工具，请手动清除历史记录。"
    _PROGRAMS = (("wl-copy", ("wl-copy",), ("wl-paste", "--no-newline"), ("wl-copy", "--clear")),
                 ("xclip", ("xclip", "-selection", "clipboard", "-i"), ("xclip", "-selection", "clipboard", "-o"), None),
                 ("xsel", ("xsel", "-b", "-i"), ("xsel", "-b", "-o"), ("xsel", "-b", "-c")))

    def _program(self) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...] | None]:
        for name, write, read, clear in self._PROGRAMS:
            if os.environ.get("WAYLAND_DISPLAY" if name == "wl-copy" else "DISPLAY") and shutil.which(name):
                return write, read, clear
        raise ClipboardUnavailable("当前系统缺少剪贴板工具（xclip、xsel 或 wl-clipboard），无法复制；请使用“查看密码”。")

    @staticmethod
    def _run(command: tuple[str, ...], text: str = "", *, read: bool = False) -> str:
        try:
            # What was written is served by a child that stays: it must not hold a pipe of ours open.
            done = subprocess.run(command, input=text.encode(), stdout=subprocess.PIPE if read else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=2, env=clean_subprocess_env(), check=not read)
        except (OSError, subprocess.SubprocessError):
            raise ClipboardError("剪贴板工具没有响应，请重试或使用“查看密码”。") from None
        return done.stdout.decode(errors="replace") if read else ""

    def write(self, text: str) -> None:
        self._run(self._program()[0], text)

    def clear_if(self, ours: Callable[[str], bool]) -> bool:
        write, read, clear = self._program()
        if not ours(self._run(read, read=True)):
            return False
        self._run(clear or write)
        return True


class WindowsClipboard(Backend):
    """With the marks that keep a text out of the clipboard history and the cloud."""

    _TEXT, _MOVEABLE = 13, 0x2
    _MARKS = ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        user, kernel = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        handle, pointer = wintypes.HANDLE, ctypes.c_void_p
        for function, result, arguments in (
                (user.CreateWindowExW, wintypes.HWND, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4,
                                                       wintypes.HWND, handle, handle, pointer]),
                (user.DestroyWindow, wintypes.BOOL, [wintypes.HWND]), (user.OpenClipboard, wintypes.BOOL, [wintypes.HWND]),
                (user.CloseClipboard, wintypes.BOOL, []), (user.EmptyClipboard, wintypes.BOOL, []), (user.GetClipboardData, handle, [wintypes.UINT]),
                (user.SetClipboardData, handle, [wintypes.UINT, handle]), (user.RegisterClipboardFormatW, wintypes.UINT, [wintypes.LPCWSTR]),
                (kernel.GlobalAlloc, handle, [wintypes.UINT, ctypes.c_size_t]), (kernel.GlobalLock, pointer, [handle]),
                (kernel.GlobalUnlock, wintypes.BOOL, [handle]), (kernel.GlobalFree, handle, [handle])):
            function.restype, function.argtypes = result, arguments
        self._user, self._kernel = user, kernel

    def _with_clipboard(self, action: Callable[[], Any]) -> Any:
        # Without a window of our own, SetClipboardData fails after EmptyClipboard. -3: a window for messages only.
        window = self._user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
        try:
            for _ in range(20):  # another program may have it open for a moment
                if self._user.OpenClipboard(window):
                    break
                time.sleep(0.025)
            else:
                raise ClipboardError("剪贴板正被其他程序占用，请重试。")
            try:
                return action()
            finally:
                self._user.CloseClipboard()
        finally:
            self._user.DestroyWindow(window)

    def _set(self, kind: int, data: bytes) -> None:
        memory = self._kernel.GlobalAlloc(self._MOVEABLE, len(data))
        place = self._kernel.GlobalLock(memory) if memory else None
        if not place:
            raise ClipboardError("无法写入剪贴板，请重试。")
        self._ctypes.memmove(place, data, len(data))
        self._kernel.GlobalUnlock(memory)
        if not self._user.SetClipboardData(kind, memory):
            self._kernel.GlobalFree(memory)
            raise ClipboardError("无法写入剪贴板，请重试。")

    def write(self, text: str) -> None:
        def action() -> None:
            self._user.EmptyClipboard()
            try:
                for mark in self._MARKS:  # before the text, so that it is never there without them
                    self._set(self._user.RegisterClipboardFormatW(mark), bytes(4))
                self._set(self._TEXT, text.encode("utf-16-le") + b"\0\0")
            except ClipboardError:
                self._user.EmptyClipboard()
                raise

        self._with_clipboard(action)

    def clear_if(self, ours: Callable[[str], bool]) -> bool:
        def action() -> bool:
            memory = self._user.GetClipboardData(self._TEXT)
            place = self._kernel.GlobalLock(memory) if memory else None
            if not place:
                return False
            try:
                text = self._ctypes.wstring_at(place)
            finally:
                self._kernel.GlobalUnlock(memory)
            if not ours(text):
                return False
            self._user.EmptyClipboard()
            return True

        return self._with_clipboard(action)


def system_clipboard() -> Backend:
    if sys.platform == "win32":
        return WindowsClipboard()
    return LinuxClipboard() if sys.platform.startswith("linux") else Backend()


class ClipboardGuard:
    """Remembers what it wrote only as a hash, and clears nothing else."""

    def __init__(self, backend: Backend) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._salt = secrets.token_bytes(32)
        self._ours: list[bytes] = []
        self._timer: threading.Timer | None = None
        self._turn = 0

    def _hash(self, text: str) -> bytes:
        return hmac.new(self._salt, text.encode("utf-8", "surrogatepass"), hashlib.sha256).digest()

    def copy(self, text: str) -> str | None:
        """Raises ``ClipboardError``. Returns a warning."""
        with self._lock:
            self._stop_timer()
            # If the writing fails, either of the two may be there; both are cleared.
            self._ours.append(self._hash(text))
            try:
                self._backend.write(text)
                del self._ours[:-1]
            except ClipboardUnavailable:
                self._ours = []
                raise
            finally:
                if self._ours:
                    self._start_timer(CLEAR_AFTER_SECONDS)
            return self._backend.warning

    def _start_timer(self, seconds: float) -> None:
        self._turn += 1  # a timer that was too late to be stopped must not clear what came after it
        self._timer = threading.Timer(seconds, self._expired, args=(self._turn,))
        self._timer.daemon = True
        self._timer.start()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expired(self, turn: int) -> None:
        with self._lock:
            if turn != self._turn:
                return
            try:
                self._clear()
            except ClipboardUnavailable:
                pass
            except ClipboardError:  # another program has it open: the password must not stay for that
                self._start_timer(RETRY_SECONDS)

    def clear(self) -> None:
        """Raises ``ClipboardError``."""
        with self._lock:
            self._stop_timer()
            try:
                self._clear()
            except ClipboardUnavailable:
                raise
            except ClipboardError:
                self._start_timer(RETRY_SECONDS)
                raise

    def _clear(self) -> None:
        if not self._ours:
            return
        try:
            self._backend.clear_if(lambda text: any(hmac.compare_digest(self._hash(text), mark) for mark in self._ours))
        except ClipboardUnavailable:
            self._ours = []
            raise
        self._ours = []
