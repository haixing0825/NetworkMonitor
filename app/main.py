"""Application entry point for the Windows desktop network monitor."""
from __future__ import annotations

import ctypes
import logging
import queue
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.alert import AlertEngine
from app.core.config_backup import backup_targets_batch, summarize_backup_results
from app.core.monitor import MonitorEngine
from app.core.snmp_profiles import load_custom_profiles, set_custom_profiles
from app.core.ssh_credentials import load_ssh_credentials
from app.core.web_server import ReadOnlyWebDashboardServer, WebStateHolder
from app.gui.main_window import MainWindow
from app.integrations.notifiers import MultiChannelNotifier
from app.utils.autostart import SingleInstanceGuard, parse_launch_args
from app.utils.config import ConfigManager
from app.utils.database import MonitorDatabase
from app.utils.logger import setup_logging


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


def run(argv: list[str] | None = None) -> None:
    """Create runtime data, construct the UI, and enter Tk's main loop."""
    _enable_high_dpi()
    launch_flags = parse_launch_args(argv)
    guard = SingleInstanceGuard()
    if not guard.acquire():
        temp_root = tk.Tk()
        temp_root.withdraw()
        messagebox.showinfo("网哨已在运行", "网哨已经在后台运行，请在系统托盘图标中打开窗口。", parent=temp_root)
        temp_root.destroy()
        return

    try:
        config = ConfigManager()
        config.ensure_files()
        set_custom_profiles(load_custom_profiles(config.custom_oid_profiles_path))
        settings = config.load_settings()
        logger = setup_logging(config.root / "logs", str(settings.get("log_level", "INFO")))
        database = MonitorDatabase(config.root / "data" / "monitor.db")
        removed = database.cleanup_history(int(settings.get("history_retention_days", 30)))
        if removed:
            logger.info("已清理 %d 条过期检测历史", removed)

        targets = config.load_targets()
        event_queue: queue.Queue[dict] = queue.Queue()
        notifier = MultiChannelNotifier(settings, logger)
        alert_engine = AlertEngine(settings, notifier, logger, state_store=database)

        def run_scheduled_config_backup() -> None:
            creds = {c["id"]: c for c in load_ssh_credentials(config.ssh_credentials_path)}
            if not creds:
                return
            results = backup_targets_batch(
                monitor.targets, creds, config.config_dir, config.config_backups_dir,
            )
            summary = summarize_backup_results(results)
            if results:
                logger.info(
                    "定时交换机配置备份完成：共 %d 台，成功 %d 台，有变更 %d 台",
                    summary["total"], summary["ok"], summary["changed"],
                )
            for item in summary["new_host_keys"]:
                logger.warning(
                    "定时备份首次信任 %s (%s) 的 SSH 主机密钥 %s，请与设备核对",
                    item.get("name"), item.get("address"), item.get("new_host_key"),
                )
            for item in summary["host_key_changed"]:
                logger.error("定时备份拒绝连接 %s (%s)：SSH 主机密钥已变化", item.get("name"), item.get("address"))
            if summary["alert_markdown"] and not notifier.send_markdown(summary["alert_markdown"]):
                logger.error("SSH 主机密钥变化告警发送失败（未配置或渠道不可用）")

        monitor = MonitorEngine(
            targets, database, alert_engine, event_queue, logger, config_backup_callback=run_scheduled_config_backup,
        )

        window_holder: list[MainWindow] = []
        web_state = WebStateHolder()

        def publish_web_state() -> None:
            """Main thread only: hand a copy of GUI-owned state to the web server."""
            if window_holder:
                win = window_holder[0]
                web_state.publish(
                    targets=win.targets, settings=win.settings, topology_positions=win._topology_positions,
                )

        def web_state_provider() -> dict:
            # Runs on HTTP worker threads: read only the published copy.
            published = web_state.read()
            if published is not None:
                cur_targets = published["targets"]
                cur_settings = published["settings"]
                cur_positions = published["topology_positions"]
            else:
                cur_targets = list(monitor.targets)
                cur_settings = dict(alert_engine.settings)
                cur_positions = config.load_topology_layout()
            snap = database.get_dashboard_snapshot(cur_targets)
            return {
                "targets": cur_targets,
                "settings": cur_settings,
                "snapshot": snap,
                "database": database,
                "topology_positions": cur_positions,
                "monitoring_running": monitor.is_running,
            }

        web_server = ReadOnlyWebDashboardServer(get_state=web_state_provider, logger=logger)

        def save_config(new_targets: list[dict], new_settings: dict) -> None:
            config.save_targets(new_targets)
            config.save_settings(new_settings)
            monitor.update_targets(new_targets)
            alert_engine.settings = new_settings
            notifier.update_settings(new_settings)
            web_server.apply_settings(new_settings)
            level_name = str(new_settings.get("log_level", "INFO")).upper()
            # setLevel raises ValueError on an unknown name, which would abort
            # the save after targets/settings were already written.
            logger.setLevel(getattr(logging, level_name, logging.INFO))
            publish_web_state()
            logger.info("配置已更新")

        root = tk.Tk()
        window = MainWindow(
            root, targets, settings, database, monitor, event_queue, save_config, logger,
            config_manager=config, web_server=web_server,
        )
        window_holder.append(window)
        publish_web_state()

        def publish_web_state_periodically() -> None:
            # Picks up GUI-only changes (e.g. dragged topology nodes); cheap
            # copies, and skipped entirely while the web dashboard is off.
            if web_server.is_running:
                publish_web_state()
            root.after(2000, publish_web_state_periodically)

        root.after(2000, publish_web_state_periodically)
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
        root.mainloop()
    finally:
        guard.release()


if __name__ == "__main__":
    run()
