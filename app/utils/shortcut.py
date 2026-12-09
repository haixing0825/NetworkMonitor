"""Cross-platform desktop shortcut creation (Windows .lnk / Linux & Kylin .desktop)."""
from __future__ import annotations

import base64
import logging
import stat
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # tkinter is only needed by the legacy offer_shortcut dialog
    import tkinter as tk


def _create_lnk(exe_path: Path, name: str) -> bool:
    """Create a .lnk on the Windows user's desktop via PowerShell COM."""
    ps_code = (
        "$ws = New-Object -ComObject WScript.Shell\n"
        "$desktop = $ws.SpecialFolders('Desktop')\n"
        f"$lnk = $ws.CreateShortcut($desktop + '\\{name}.lnk')\n"
        "$lnk.TargetPath = @'\n"
        f"{exe_path}\n"
        "'@.Trim()\n"
        "$lnk.WorkingDirectory = @'\n"
        f"{exe_path.parent}\n"
        "'@.Trim()\n"
        "$lnk.Save()\n"
    )
    encoded = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0
    except Exception:
        return False


def _linux_desktop_dir() -> Path:
    """Locate the user's desktop folder on Kylin/Ubuntu (supports '桌面' and 'Desktop')."""
    for candidate in (Path.home() / "桌面", Path.home() / "Desktop"):
        if candidate.exists():
            return candidate
    return Path.home() / "Desktop"


def _create_linux_desktop_shortcut(exe_path: Path, name: str) -> bool:
    """Create an executable .desktop shortcut on Kylin/Linux desktop."""
    try:
        desktop = _linux_desktop_dir()
        desktop.mkdir(parents=True, exist_ok=True)
        target = desktop / "NetworkMonitor.desktop"
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Version=1.0\n"
            f"Name={name}\n"
            "Comment=本地网络监控与运维工作台\n"
            f'Exec="{exe_path}"\n'
            f"Path={exe_path.parent}\n"
            "Terminal=false\n"
            "Categories=Network;Monitor;System;\n"
        )
        target.write_text(content, encoding="utf-8")
        mode = target.stat().st_mode
        target.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return True
    except OSError:
        return False


def create_desktop_shortcut(exe_path: Path, name: str = "网哨") -> bool:
    """Create a desktop shortcut on Windows or Linux/Kylin."""
    if sys.platform == "win32":
        return _create_lnk(exe_path, name)
    if sys.platform.startswith("linux"):
        return _create_linux_desktop_shortcut(exe_path, name)
    return False


def offer_shortcut(
    root: "tk.Tk",
    settings: dict,
    save_fn: object,
    logger: logging.Logger,
) -> None:
    """Show a one-time dialog offering to create a desktop shortcut for the packaged app."""
    from tkinter import messagebox

    if settings.get("shortcut_offered"):
        return
    if not getattr(sys, "frozen", False):
        settings["shortcut_offered"] = True
        if callable(save_fn):
            save_fn(settings)
        return

    settings["shortcut_offered"] = True
    if callable(save_fn):
        save_fn(settings)

    if not messagebox.askyesno(
        "创建桌面快捷方式",
        "是否在桌面创建「网哨」快捷方式，方便下次直接打开？",
        parent=root,
    ):
        return

    exe_path = Path(sys.executable)
    if create_desktop_shortcut(exe_path, "网哨"):
        messagebox.showinfo("完成", "桌面快捷方式已创建。", parent=root)
        logger.info("已在桌面创建快捷方式")
    else:
        messagebox.showwarning(
            "提示",
            "快捷方式创建失败，请手动为程序创建桌面快捷方式。",
            parent=root,
        )
        logger.warning("桌面快捷方式创建失败")
