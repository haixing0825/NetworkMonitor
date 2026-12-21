"""Native fatal-error notice for failures that happen before the UI exists."""
from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path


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
