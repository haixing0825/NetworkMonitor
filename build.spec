# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller recipe for Windows and Linux / Kylin OS.

Run from the NetworkMonitor folder with:
    python -m PyInstaller --clean --noconfirm build.spec
"""
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH)

# pysnmp loads its bundled MIB modules from disk at runtime (its own MibBuilder,
# not a Python import), so PyInstaller's static analysis can't see them.
snmp_datas = collect_data_files("pysnmp")

if sys.platform == "win32":
    tray_hidden = ["pystray._win32"]
    exe_icon = str(root / "assets" / "app_icon.ico") if (root / "assets" / "app_icon.ico").exists() else None
    exe_version = str(root / "installer" / "version_info.txt") if (root / "installer" / "version_info.txt").exists() else None
else:
    tray_hidden = ["pystray._appindicator", "pystray._gtk", "pystray._xorg"]
    exe_icon = None
    exe_version = None

asset_datas = [(str(root / "assets"), "assets")] if (root / "assets").exists() else []

a = Analysis(
    [str(root / "app" / "main.py")],
    pathex=[str(root)],
    binaries=[],
    datas=[*snmp_datas, *asset_datas],
    hiddenimports=[*tray_hidden, "PIL.Image", "PIL.ImageDraw", "paramiko", "cryptography.fernet"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="NetworkMonitor",
    icon=exe_icon,
    version=exe_version,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
)
