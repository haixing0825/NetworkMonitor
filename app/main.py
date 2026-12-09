"""Application entry point for the 网哨 desktop network monitor.

Default: the background daemon with the local web UI in its own window
(``app.desktop_app``).  ``--browser`` opens the UI in a system browser
``--app=`` window instead of pywebview; ``--classic`` runs the legacy Tk
interface (kept for one release); ``--autostart`` starts silently in the tray.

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


def _run_classic(launch_flags: dict[str, bool]) -> None:
    from app.classic_app import run_classic

    run_classic(launch_flags)


def run(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--ui-window" in args:
        return run_ui_window_subprocess(args)
    if "--window-gate" in args:
        from app.window_gate import run_window_gate

        return run_window_gate(browser_mode="--browser" in args)

    launch_flags = parse_launch_args(args)
    guard = SingleInstanceGuard()
    if not guard.acquire():
        if launch_flags["autostart"]:
            return 0  # already running: a login autostart must not pop the window up
        if notify_existing_instance_to_show(default_runtime_dir()):
            return 0
        print("网哨已在运行，但无法唤醒它的窗口；请从系统托盘打开，或结束旧进程后重试。", file=sys.stderr)
        return 1
    try:
        if launch_flags["classic"]:
            _run_classic(launch_flags)
            return 0
        return _run_web_desktop(launch_flags)
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(run())
