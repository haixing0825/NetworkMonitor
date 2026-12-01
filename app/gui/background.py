"""Run blocking dialog work off the Tk thread without leaving the dialog stuck."""
from __future__ import annotations

import logging
import threading
import tkinter as tk
from typing import Any, Callable

_logger = logging.getLogger("network_monitor")


def run_in_background(
    widget: tk.Misc,
    work: Callable[[], Any],
    on_done: Callable[[Any], None],
    *,
    on_error: Callable[[Exception], None],
    name: str,
) -> threading.Thread:
    """Run ``work`` on a daemon thread and hand its outcome back to the Tk thread.

    Exactly one of ``on_done(result)`` / ``on_error(exception)`` is scheduled
    with ``widget.after`` so the dialog always leaves its "in progress" state,
    even when the work raises. Nothing is scheduled if the widget was closed
    meanwhile.
    """

    def runner() -> None:
        try:
            result = work()
        except Exception as error:
            _logger.exception("后台任务 %s 执行失败", name)
            callback: Callable[[], None] = lambda exc=error: on_error(exc)  # noqa: E731  (except-name is deleted after the block)
        else:
            callback = lambda: on_done(result)  # noqa: E731
        try:
            widget.after(0, callback)
        except (tk.TclError, RuntimeError):
            pass  # dialog (or the Tk interpreter) is gone; nothing to update

    thread = threading.Thread(target=runner, name=name, daemon=True)
    thread.start()
    return thread
