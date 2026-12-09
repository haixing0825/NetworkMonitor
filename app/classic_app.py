"""Legacy Tkinter interface (``--classic``), kept for one release (spec §8 stage 5/6)."""
from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from tkinter import messagebox

from app.core.assembly import build_monitor_core
from app.core.web_server import ReadOnlyWebDashboardServer
from app.gui.main_window import MainWindow


def _enable_high_dpi() -> None:
    """Declare Windows DPI awareness so Tkinter and Canvas render sharply on 125%/150% displays."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def run_classic(launch_flags: dict[str, bool]) -> None:
    """Construct the Tk main window over the shared runtime and enter Tk's main loop."""
    _enable_high_dpi()
    core = build_monitor_core()
    runtime, monitor, settings, logger = core.runtime, core.monitor, core.settings, core.logger
    # The stdlib LAN dashboard reads straight from the runtime: it hands out
    # isolated copies, so HTTP worker threads never touch GUI-owned state.
    web_server = ReadOnlyWebDashboardServer(get_state=runtime.build_legacy_web_state, logger=logger)
    runtime.on_settings_saved = web_server.apply_settings

    def save_config(new_targets: list[dict], new_settings: dict) -> None:
        runtime.save_targets_and_settings(new_targets, new_settings)

    root = tk.Tk()
    window = MainWindow(
        root, core.targets, settings, core.database, monitor, core.event_queue, save_config, logger,
        config_manager=core.config, web_server=web_server, runtime=runtime,
    )
    runtime.start_background()
    web_ok, web_message = web_server.apply_settings(settings)
    if not web_ok and not launch_flags["autostart"]:
        # e.g. an upgraded install exposed on 0.0.0.0 without a password:
        # explain why the dashboard is off instead of failing silently.
        root.after(800, lambda: messagebox.showwarning("Web 大屏未启动", web_message, parent=root))
    monitor.start()
    window.sync_monitor_state()
    if launch_flags["autostart"]:
        window.minimize_to_tray()
        logger.info("开机自启动模式：已静默最小化到系统托盘")
    try:
        root.mainloop()
    finally:
        runtime.shutdown()
