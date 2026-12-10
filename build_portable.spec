# -*- mode: python ; coding: utf-8 -*-
"""Portable single-file edition (spec §9), built next to the onedir install edition.

Run from the NetworkMonitor folder with:
    python -m PyInstaller --clean --noconfirm build_portable.spec

Produces dist/NetworkMonitor-portable(.exe): one file that unpacks itself to a
temporary folder on every start (slower to launch than the installed edition).
The window subprocess it spawns shares that unpacked folder, which lives exactly
as long as the daemon that owns the window.
"""
from pathlib import Path

# Same analysis (sources, data files, hidden imports) as the installed edition.
_shared = (Path(SPECPATH) / "build.spec").read_text(encoding="utf-8").split("# --- outputs ---")[0]
exec(compile(_shared, str(Path(SPECPATH) / "build.spec"), "exec"))

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="NetworkMonitor-portable",
    icon=exe_icon,
    version=exe_version,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
)
