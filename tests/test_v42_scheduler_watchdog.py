"""A scheduler that hangs is told outside, once, and so is its return (V4.2 R3.2)."""
from __future__ import annotations

import logging
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.core.monitor import MonitorEngine
from app.core.runtime import MonitorRuntime
from app.core.watchdog import LOOK_EVERY, SchedulerWatchdog
from app.integrations.notifiers import describe_message
from app.utils.config import DEFAULT_SETTINGS
from app.utils.database import MonitorDatabase


class WatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.monitor = SimpleNamespace(heartbeats=1, should_run=True, is_paused=False)
        self.sent: list[tuple[str, str]] = []
        self.works = True
        self.shown: list[str] = []
        self.dog = SchedulerWatchdog(
            self.monitor, self._send, lambda title, _text: self.shown.append(title), logging.getLogger("test"), clock=lambda: self.now)
        self.dog.look()

    def _send(self, content: str) -> bool:
        if self.works:
            self.sent.append(describe_message(content))
        return self.works

    def _pass(self, seconds: float, *, beats: bool = False) -> None:
        for _ in range(int(seconds / LOOK_EVERY)):
            self.now += LOOK_EVERY
            self.monitor.heartbeats += beats
            self.dog.look()

    def test_told_once_and_so_is_the_return(self) -> None:
        self._pass(600, beats=True)
        self._pass(110)
        self.assertEqual(self.sent, [])
        self._pass(3600)
        self.assertEqual(self.sent, [("platform_open", "监控调度已停止响应")])
        self._pass(600, beats=True)
        self.assertEqual(self.sent[1:], [("platform_close", "监控调度已恢复运行")])
        self._pass(130)
        self.assertEqual(len(self.sent), 3)

    def test_quiet_while_paused_or_stopped(self) -> None:
        self.monitor.is_paused = True
        self._pass(600)
        self.monitor.is_paused, self.monitor.should_run = False, False
        self._pass(600)
        self.monitor.should_run = True
        self._pass(110)
        self.assertEqual(self.sent, [])

    def test_quiet_after_sleep(self) -> None:
        """The computer slept: a long time between two looks, but nobody hung."""
        self._pass(60)
        self.now += 8 * 3600
        self.dog.look()
        self._pass(110)
        self.assertEqual(self.sent, [])

    def test_failed_message_is_sent_later(self) -> None:
        self.works = False
        self._pass(600)
        self.works = True
        self._pass(70)
        self.assertEqual([kind for kind, _subject in self.sent], ["platform_open"])

    def test_untold_hang_has_no_recovery_message(self) -> None:
        self.works = False
        self._pass(600)
        self.assertEqual(self.shown, ["监控调度已停止响应"])  # once on this computer, however often the channels fail
        self.works = True
        self._pass(600, beats=True)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.shown[1:], ["监控调度已恢复运行"])

    def test_failed_recovery_message_is_sent_later(self) -> None:
        self._pass(130)
        self.works = False
        self._pass(130, beats=True)
        self.works = True
        self._pass(70, beats=True)
        self.assertEqual([kind for kind, _subject in self.sent], ["platform_open", "platform_close"])


class LiveTests(unittest.TestCase):
    def _runtime(self, monitor: object, notifier: object, database: object = None) -> MonitorRuntime:
        runtime = MonitorRuntime(
            config=mock.Mock(load_topology_layout=lambda: {}), database=database or mock.Mock(), monitor=monitor, alert_engine=mock.Mock(settings={}), notifier=notifier,
            event_queue=queue.Queue(), logger=logging.getLogger("test"), targets=[], settings=dict(DEFAULT_SETTINGS))
        self.addCleanup(runtime.shutdown)
        return runtime

    def _hang(self, tick: object) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch("app.core.watchdog.LOOK_EVERY", 0.05), \
                mock.patch("app.core.watchdog.HUNG_AFTER", 0.4), mock.patch("threading.excepthook"):
            database = MonitorDatabase(Path(folder) / "monitor.db")
            monitor = MonitorEngine([], database, SimpleNamespace(settings=dict(DEFAULT_SETTINGS)), queue.Queue(),  # type: ignore[arg-type]
                                    logging.getLogger("test"), maintenance=mock.Mock(tick=tick))
            sent = threading.Event()
            runtime = self._runtime(monitor, mock.Mock(send_markdown=lambda _content: sent.set() or True), database)
            monitor.start()
            runtime.start_background()
            try:
                self.assertTrue(sent.wait(10))
            finally:
                monitor.shutdown()
                runtime.shutdown()

    def test_real_scheduler_that_hangs(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        self._hang(lambda: release.wait(20))

    def test_real_scheduler_that_dies(self) -> None:
        self._hang(mock.Mock(side_effect=RuntimeError("test")))

    def test_slow_channel_does_not_hold_up_the_runtime(self) -> None:
        release, sending = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def send(_content: str) -> bool:
            sending.set()
            return release.wait(20)

        monitor = SimpleNamespace(heartbeats=1, should_run=True, is_paused=False, is_running=True, paused_at=None)
        with mock.patch("app.core.watchdog.LOOK_EVERY", 0.02), mock.patch("app.core.watchdog.HUNG_AFTER", 0.1):
            runtime = self._runtime(monitor, mock.Mock(send_markdown=send))
            handled = threading.Event()
            runtime._handle_event = lambda _event: handled.set()  # type: ignore[method-assign]
            runtime.start_background()
            self.assertTrue(sending.wait(10))
            runtime.event_queue.put({"event": "result"})
            self.assertTrue(handled.wait(2))
            started = time.monotonic()
            runtime.shutdown()
            self.assertLess(time.monotonic() - started, 3)


if __name__ == "__main__":
    unittest.main()
