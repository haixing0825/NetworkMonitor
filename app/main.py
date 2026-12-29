"""Application entry point for the 网哨 desktop network monitor.

Starts the background daemon with the local web UI in its own window
(``app.desktop_app``).  ``--browser`` opens the UI in a system browser
``--app=`` window instead of pywebview; ``--autostart`` starts silently in the
tray.  ``--classic`` (the removed Tk interface) is accepted and ignored so old
shortcuts keep working.

This module stays light on purpose: the window subprocess (``--ui-window``)
and a second launch that only wakes the running instance must not import Tk,
FastAPI or the monitor core (spec §5.2).
"""
from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.desktop_shell import default_runtime_dir, notify_existing_instance_to_show, run_ui_window_subprocess
from app.utils.autostart import SingleInstanceGuard, parse_launch_args


def _run_web_desktop(launch_flags: dict[str, bool]) -> int:
    from app.desktop_app import run_web_desktop

    return run_web_desktop(launch_flags, runtime_dir=default_runtime_dir())


def _run_restore(args: list[str]) -> int:
    from app.utils.config import application_root
    from app.utils.upgrade_guard import report_restore, run_restore_command

    index = args.index("--restore-pre-upgrade")
    directory = args[index + 1] if index + 1 < len(args) and not args[index + 1].startswith("--") else None
    guard = SingleInstanceGuard()
    if not guard.acquire():
        report_restore("网哨正在运行，请先退出网哨（包括系统托盘中的图标）后再执行恢复。", error=True)
        return 1
    try:
        return run_restore_command(application_root(), directory)
    finally:
        guard.release()


def _upgrade_in_progress() -> bool:
    """The running instance is still upgrading data (its window cannot be woken yet)."""
    try:
        from app.utils.config import application_root
        from app.utils.upgrade_guard import upgrade_marker_path

        return upgrade_marker_path(application_root()).is_file()
    except Exception:
        return False


def _run_session_host(args: list[str]) -> int:
    """The process that holds the vault and the login sessions; it never loads the monitoring core."""
    try:
        from app.session_host.server import run_session_host
    except ImportError as error:
        if not (error.name or "").startswith("app.session_host"):
            raise
        print("此安装不包含登录会话组件（app.session_host），监控功能不受影响。", file=sys.stderr)
        return 1
    return run_session_host(args)


def run(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--ui-window" in args:
        return run_ui_window_subprocess(args)
    if "--session-host" in args:
        return _run_session_host(args)
    if "--window-gate" in args:
        from app.window_gate import run_window_gate

        return run_window_gate(browser_mode="--browser" in args)

    if "--restore-pre-upgrade" in args:
        return _run_restore(args)

    launch_flags = parse_launch_args(args)
    guard = SingleInstanceGuard()
    if not guard.acquire():
        if launch_flags["autostart"]:
            return 0  # already running: a login autostart must not pop the window up
        if notify_existing_instance_to_show(default_runtime_dir()):
            return 0
        if _upgrade_in_progress():
            from app.utils.fatal_notice import show_message

            show_message("网哨", "正在升级数据，请稍候完成后再打开。", error=False)
            return 0
        print("网哨已在运行，但无法唤醒它的窗口；请从系统托盘打开，或结束旧进程后重试。", file=sys.stderr)
        return 1
    try:
        return _run_web_desktop(launch_flags)
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(run())
