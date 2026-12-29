# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller recipe for Windows and Linux / Kylin OS.

Run from the NetworkMonitor folder with:
    python -m PyInstaller --clean --noconfirm build.spec

Produces the installed edition as a onedir bundle: dist/NetworkMonitor/.
"""
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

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
# Built Vue UI (Task 11+); the daemon serves it from <bundle>/app/web_static.
web_static = root / "app" / "web_static"
web_datas = [(str(web_static), "app/web_static")] if (web_static / "index.html").exists() else []

# uvicorn picks its loop/protocol/lifespan implementations by import string at
# runtime; pywebview picks its GUI backend the same way.
web_hidden = [
    *collect_submodules("uvicorn"),
    *collect_submodules("webview"),
    "multipart",
    "python_multipart",
]

# V4.4: Excel export of the ledger, and the session host with its vault, which runs from the same program
# (--session-host). Its modules are found by file: a build without app/session_host still works.
v44_hidden = [
    "openpyxl",
    "et_xmlfile",
    "cryptography.hazmat.primitives.kdf.argon2",
    *(
        ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        for path in sorted((root / "app" / "session_host").rglob("*.py"))
    ),
]

a = Analysis(
    [str(root / "app" / "main.py")],
    pathex=[str(root)],
    binaries=[],
    datas=[*snmp_datas, *asset_datas, *web_datas],
    hiddenimports=[*tray_hidden, *web_hidden, *v44_hidden, "PIL.Image", "PIL.ImageDraw", "paramiko", "cryptography.fernet"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
# --- outputs --- (build_portable.spec reuses everything above this line)
pyz = PYZ(a.pure)
# onedir: the installed edition starts fast (nothing to unpack per launch) and
# its DLLs/.so files sit in plain sight for antivirus and glibc checks.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="NetworkMonitor",
    icon=exe_icon,
    version=exe_version,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    # UPX-packed DLLs trip antivirus heuristics and can break WebView2/GTK loading.
    upx=False,
    name="NetworkMonitor",
)
