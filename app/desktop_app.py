"""The default front end: background daemon + local web UI + on-demand window (spec §5.2).

The daemon owns monitoring, the tray, the local management service (127.0.0.1,
ephemeral port) and the optional LAN read-only service.  The window is a
separate ``--ui-window`` process (or a browser ``--app=`` window) that can be
closed at any time without stopping monitoring.
"""
from __future__ import annotations

import shutil
import signal
import sqlite3
import threading
from pathlib import Path
from typing import Any

from app.core.assembly import build_monitor_core
from app.core.tray import TrayIcon
from app.desktop_shell import WindowSupervisor, remove_runtime_discovery, write_runtime_discovery
from app.session_host.supervisor import SessionHostSupervisor
from app.utils.config import application_root
from app.utils.fatal_notice import show_fatal_notice
from app.utils.upgrade_guard import UpgradeBlocked
from app.web.servers import DualWebServerManager

WEB_STATIC_DIR = Path(__file__).resolve().parent / "web_static"

HOST_READY_SECONDS = 4.0  # the window opens without the session host if it takes longer
START_NEEDS = 5 * 1024 * 1024  # with less, the database cannot even be opened


def _free_space() -> int:
    try:
        return shutil.disk_usage(application_root()).free
    except OSError:
        return START_NEEDS


def run_web_desktop(launch_flags: dict[str, bool], *, runtime_dir: Path) -> int:
    """Run the daemon until the tray's 退出 or SIGTERM/SIGINT; returns the exit code."""
    try:
        core = build_monitor_core()
    except UpgradeBlocked as e:
        show_fatal_notice("网哨无法启动", f"{e.reason}\n\n{e.hint}", log_dir=application_root() / "logs")
        return 3
    except (OSError, sqlite3.Error) as e:
        if _free_space() >= START_NEEDS:
            raise
        show_fatal_notice("网哨无法启动", "磁盘已满，监控没有运行。\n\n请先清理磁盘，再重新启动网哨。已有的数据没有改动。\n"
                          f"（{e}）", log_dir=application_root() / "logs")
        return 3
    runtime, monitor, logger, queue_ = core.runtime, core.monitor, core.logger, core.event_queue
    if not (WEB_STATIC_DIR / "index.html").is_file():
        logger.error("界面资源缺失（%s），窗口将显示错误提示，请重新安装或先构建前端。", WEB_STATIC_DIR)

    stop = threading.Event()
    supervisor_box: list[WindowSupervisor] = []

    def show_window() -> None:
        if supervisor_box:
            supervisor_box[0].open_or_focus()

    manager = DualWebServerManager(runtime, on_show_window=show_window, logger=logger, static_dir=WEB_STATIC_DIR)
    tray = TrayIcon(
        show_window=lambda: queue_.put({"event": "tray_show"}),
        quit_app=lambda: queue_.put({"event": "tray_exit"}),
        logger=logger,
        toggle_pause=lambda: queue_.put({"event": "tray_toggle_pause"}),
    )
    runtime.tray = tray
    runtime.on_show_window = show_window
    runtime.on_exit = stop.set

    def apply_lan(settings: dict[str, Any]) -> None:
        ok, message = manager.apply_lan_settings(settings)
        (logger.info if ok else logger.warning)("局域网只读大屏：%s", message)

    runtime.on_settings_saved = apply_lan
    session_host = SessionHostSupervisor(runtime_dir, application_root() / "data", logger)
    previous_handlers = _install_stop_signals(stop)
    try:
        port = manager.start_local()
        auth, local_app = manager.auth, manager.local_app
        assert auth is not None and local_app is not None
        supervisor_box.append(WindowSupervisor(
            runtime_dir,
            lambda: auth.issue_bootstrap_file(runtime_dir),
            lambda: local_app.state.window_events.broadcast("focus_window"),
            logger,
            browser_mode=launch_flags.get("browser_mode", False),
            supersede_browser_windows=lambda: runtime.broadcast({"type": "window_superseded"}),
        ))
        write_runtime_discovery(runtime_dir, port, auth.wakeup_token)
        try:
            session_host.start()
        except Exception:  # noqa: BLE001  the vault is an extra: the monitoring runs without it
            logger.exception("登录会话组件无法启动，监控不受影响")
        apply_lan(runtime.get_state_snapshot()["settings"])
        tray.start()
        runtime.start_background()
        monitor.start()
        if launch_flags.get("autostart"):
            logger.info("开机自启动模式：后台运行，窗口可从托盘或再次启动程序打开")
        else:
            # The page may reach the host only if the host was there when the page was loaded.
            session_host.wait_ready(HOST_READY_SECONDS)
            show_window()
        while not stop.wait(0.5):
            pass
        logger.info("正在退出网哨…")
        return 0
    finally:
        runtime.broadcast({"type": "exit"})  # open windows switch to "后台已退出"
        runtime.stop_inspections()
        monitor.shutdown()  # also cancels queued checks, so the process exits promptly
        manager.stop_all()  # also tells the window process to close
        for supervisor in supervisor_box:
            supervisor.shutdown()
        session_host.stop()
        tray.stop()
        runtime.shutdown()
        remove_runtime_discovery(runtime_dir)
        _restore_signals(previous_handlers)


def _install_stop_signals(stop: threading.Event) -> dict[int, Any]:
    previous: dict[int, Any] = {}
    if threading.current_thread() is not threading.main_thread():
        return previous
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            previous[signum] = signal.signal(signum, lambda *_args: stop.set())
        except (OSError, ValueError):
            pass
    return previous


def _restore_signals(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        try:
            signal.signal(signum, handler)
        except (OSError, ValueError, TypeError):
            pass
