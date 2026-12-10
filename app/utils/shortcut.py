"""Cross-platform desktop shortcut creation (Windows .lnk / Linux & Kylin .desktop)."""
from __future__ import annotations

import base64
import stat
import subprocess
import sys
from pathlib import Path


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

