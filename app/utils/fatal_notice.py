"""Native notices for things that happen before the UI exists (fatal errors, a long upgrade)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

_WM_CLOSE = 0x0010
_MB_ICONINFORMATION = 0x40


def _write_log(title: str, message: str, log_dir: Path | None) -> None:
    if log_dir is None:
        return
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "startup-error.txt").open("a", encoding="utf-8") as fh:
            fh.write(f"[{datetime.now().isoformat(timespec='seconds')}] {title}\n{message}\n\n")
    except Exception:
        pass


def _show_dialog(title: str, message: str) -> None:
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
        return
    if sys.platform.startswith("linux"):
        if shutil.which("zenity"):
            cmd = ["zenity", "--error", "--title", title, "--text", message]
        elif shutil.which("kdialog"):
            cmd = ["kdialog", "--error", message, "--title", title]
        else:
            return
        subprocess.run(cmd, check=False, timeout=120)


def show_fatal_notice(title: str, message: str, *, log_dir: Path | None) -> None:
    """Write stderr + ``log_dir/startup-error.txt`` and show a native dialog; never raises."""
    try:
        print(f"{title}\n{message}", file=sys.stderr)
    except Exception:
        pass
    _write_log(title, message, log_dir)
    try:
        _show_dialog(title, message)
    except Exception:
        pass


def show_message(title: str, message: str, *, error: bool) -> None:
    """Show a native info/error dialog (for windowed builds with no console); never raises."""
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10 if error else 0x40)
        elif sys.platform.startswith("linux"):
            if shutil.which("zenity"):
                cmd = ["zenity", "--error" if error else "--info", "--title", title, "--text", message]
            elif shutil.which("kdialog"):
                cmd = ["kdialog", "--error" if error else "--msgbox", message, "--title", title]
            else:
                return
            subprocess.run(cmd, check=False, timeout=120)
    except Exception:
        pass


class ProgressNotice:
    """Handle of a non-blocking notice; ``close`` is idempotent and never raises."""

    def __init__(self, close: Callable[[], None] | None = None) -> None:
        self._close = close

    def close(self) -> None:
        close, self._close = self._close, None
        if close is None:
            return
        try:
            close()
        except Exception:
            pass


def _windows_progress_notice(title: str, message: str) -> ProgressNotice:
    import ctypes

    user32 = ctypes.windll.user32
    thread = threading.Thread(
        target=user32.MessageBoxW, args=(None, message, title, _MB_ICONINFORMATION),
        name="upgrade-notice", daemon=True,
    )
    thread.start()

    def close() -> None:
        # The box may not exist yet when the work was quick: keep looking while it can still appear.
        deadline = time.monotonic() + 2.0
        while thread.is_alive() and time.monotonic() < deadline:
            hwnd = user32.FindWindowW("#32770", title)  # standard dialog class
            if hwnd:
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            thread.join(0.05)

    return ProgressNotice(close)


def _linux_progress_notice(title: str, message: str) -> ProgressNotice:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return ProgressNotice()
    if shutil.which("zenity"):
        cmd = ["zenity", "--info", "--title", title, "--text", message]
    elif shutil.which("notify-send"):
        cmd = ["notify-send", title, message]
    else:
        return ProgressNotice()
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def close() -> None:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()

    return ProgressNotice(close)


def show_progress_notice(title: str, message: str) -> ProgressNotice:
    """Show an informational notice without blocking; close it with ``.close()``. Never raises.

    Windows: a message box on a daemon thread, closed with WM_CLOSE. Linux: ``zenity --info``
    (or ``notify-send``) as a child process, terminated on close. Otherwise, or headless: nothing.
    """
    try:
        if sys.platform == "win32":
            return _windows_progress_notice(title, message)
        if sys.platform.startswith("linux"):
            return _linux_progress_notice(title, message)
    except Exception:
        pass
    return ProgressNotice()
