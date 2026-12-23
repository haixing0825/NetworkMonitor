"""Tell someone outside when the scheduler hangs: then nothing is checked, and nobody is told (V4.2 R3.2).

A thread of its own, which takes no lock of the monitor and does not mind a slow channel. It looks
whether the scheduler moved, not at clocks, so that sleep and a changed clock do not count.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

LOOK_EVERY = 10.0
HUNG_AFTER = 120.0
RETRY_EVERY = 60.0
HUNG = ("监控调度已停止响应", "已有 2 分钟没有安排任何检测，期间设备故障不会告警。请重新启动网哨；如反复出现，请查看运行日志。")
BACK = ("监控调度已恢复运行", "设备检测和告警已继续。")


class SchedulerWatchdog:
    def __init__(
        self, monitor: Any, send: Callable[[str], bool], show: Callable[[str, str], None], logger: logging.Logger,
        *, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._monitor = monitor  # heartbeats, should_run, is_paused
        self._send = send  # to the channels: True once it is delivered
        self._show = show  # on this computer: title, text
        self._logger = logger
        self._clock = clock
        self._beats: int | None = None
        self._looked = clock()
        self._still = 0.0  # seconds without a heartbeat, as far as somebody looked
        self._hung = False
        self._told = False  # outside; a hang that nobody heard of has no end to tell either
        self._next_send = float("-inf")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="monitor-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Does not wait for a message that is on its way."""
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(LOOK_EVERY):
            try:
                self.look()
            except Exception:
                self._logger.exception("检查监控调度是否正常运行时出错")

    def look(self) -> None:
        now, beats = self._clock(), self._monitor.heartbeats
        passed, self._looked = now - self._looked, now
        if beats != self._beats:
            self._beats, self._still = beats, 0.0
            if self._hung:
                self._hung, self._next_send = False, float("-inf")
                self._show(*BACK)
            if self._told and self._deliver(now, "【平台恢复】{}\n> {}".format(*BACK)):
                self._told = False
            return
        if not self._monitor.should_run or self._monitor.is_paused or passed > 3 * LOOK_EVERY:
            self._still = 0.0  # nothing to expect, or the computer slept, or a message took long
            return
        self._still += passed
        if self._still < HUNG_AFTER:
            return
        if not self._hung:
            self._hung, self._next_send = True, float("-inf")
            self._show(*HUNG)
        if not self._told:
            self._told = self._deliver(now, "【平台事件】{}\n> {}".format(*HUNG))

    def _deliver(self, now: float, content: str) -> bool:
        """At once, and after a failure again every minute."""
        if now < self._next_send:
            return False
        delivered = bool(self._send(content))
        self._next_send = float("-inf") if delivered else now + RETRY_EVERY
        return delivered
