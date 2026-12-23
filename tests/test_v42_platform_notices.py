"""R2.1: a platform notification is claimed one at a time, right before it is sent, and what the
operator sees last matches what the event really is. Threads meet at events, never by sleeping."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import unittest
from collections.abc import Callable
from typing import Any
from unittest import mock

from app.core.monitor import MonitorEngine
from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import SETTINGS, _res, _target
from tests.test_v42_platform_merge import _Merge, _single
from tests.test_v42_platform_tick import WEB, A, B, C

D = _target("D")
FOUR = [*WEB, D]
OPEN, CLOSE = "【平台事件】", "【平台恢复】"


class _Channel:
    """A notifier whose messages can be held at the door; records them in the order they arrive."""

    def __init__(self) -> None:
        self.arrived: list[str] = []
        self.fail: Callable[[str], bool] = lambda content: False
        self._gates: list[tuple[str, threading.Event, threading.Event]] = []

    def hold(self, part: str) -> tuple[threading.Event, threading.Event]:
        """The next message containing ``part`` sets the first event and waits for the second."""
        gate = (part, threading.Event(), threading.Event())
        self._gates.append(gate)
        return gate[1], gate[2]

    def send_markdown(self, content: str) -> bool:
        gate = next((g for g in self._gates if g[0] in content), None)
        if gate is not None:
            self._gates.remove(gate)
            gate[1].set()
            if not gate[2].wait(20):
                raise TimeoutError("nobody opened the gate")
        if self.fail(content):
            return False
        self.arrived.append(content)
        return True

    def about(self, name: str) -> list[str]:
        """Open/close sequence of the messages whose title names the check."""
        return ["open" if m.startswith(OPEN) else "close" for m in self.arrived if name in m.splitlines()[0]]


class _Notices(_Merge):
    def _start(self, at: float = 0) -> None:
        super()._start(at)
        self.channel = _Channel()
        self.engine.notifier = self.channel  # type: ignore[assignment]

    def _in_thread(self, work: Callable[[], Any]) -> threading.Thread:
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 20)
        return thread

    def _done(self, thread: threading.Thread) -> None:
        thread.join(20)
        self.assertFalse(thread.is_alive())

    def _two_singles(self, *, delivered: bool = False) -> None:
        """Single events of A (dns_fail) and B (permission), their notifications undelivered."""
        self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
        self.channel.fail = lambda _content: not delivered
        for t in range(0, 50, 10):
            self._at(t, (A, "dns_fail"), (B, "permission"))
        self.assertEqual(set(self._rules()), {_single(A), _single(B)})
        self.channel.fail = lambda _content: False

    def _open_rows(self) -> list[str]:
        return [r["rule_key"] for r in self.db.list_platform_events(open_only=True)]


class StaleNoticeTests(_Notices):
    def test_event_that_ends_behind_a_blocked_one_is_not_announced_afterwards(self) -> None:
        self._two_singles()
        self._start(at=50)
        self._use(*WEB)
        self.clock.now += 60
        entered, leave = self.channel.hold("A")
        ticker = self._in_thread(self.engine.tick_platform_events)
        self.assertTrue(entered.wait(5))
        self.engine.process(B, _res("ok"))
        leave.set()
        self._done(ticker)
        self.engine.tick_platform_events()
        self.assertEqual((self.channel.about("A"), self.channel.about("B")), (["open"], ["close"]))
        self.assertEqual(self._open_rows(), [_single(A)])

    def test_event_merged_behind_a_blocked_one_is_not_announced_afterwards(self) -> None:
        self._two_singles()
        self.engine.set_platform_dispatch(lambda: True)  # only the platform worker sends
        self.clock.now += 60
        entered, leave = self.channel.hold("A")
        ticker = self._in_thread(self.engine.tick_platform_events)
        self.assertTrue(entered.wait(5))
        self._use(*WEB, D := _target("D"))
        for target in (B, C, D):
            self.engine.process(target, _res("permission"))
        leave.set()
        self._done(ticker)
        self._run(400)
        self.assertEqual(self.channel.about("B 已连续"), [])
        self.assertEqual(len([m for m in self.channel.arrived if "3 个 HTTP" in m]), 1)
        self.assertEqual(set(self._rules()), {_single(A), "common:permission:http"})

    def test_recovery_waits_for_the_open_notice_under_way(self) -> None:
        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                self._start()
                self._two_singles()
                self.clock.now += 60
                self.channel.fail = lambda content, ok=delivered: not ok and content.startswith(OPEN)
                entered, leave = self.channel.hold("A")
                ticker = self._in_thread(self.engine.tick_platform_events)
                self.assertTrue(entered.wait(5))
                self.engine.process(A, _res("ok"))
                self.assertEqual(self.channel.about("A"), [])  # not ahead of its own opening
                leave.set()
                self._done(ticker)
                self.assertEqual(self.channel.about("A"), ["open", "close"] if delivered else ["close"])
                note = next(m for m in self.channel.arrived if m.startswith(CLOSE))
                self.assertEqual("未能送达" in note, not delivered)
                self.engine.process(B, _res("ok"))
                self.assertEqual(self._open_rows(), [])

    def test_failing_again_while_the_first_notice_is_under_way(self) -> None:
        self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)], unknown_escalate_cycles=2)
        self._at(0, (A, "dns_fail"))
        entered, leave = self.channel.hold("A")
        worker = self._in_thread(lambda: self._at(10, (A, "dns_fail")))
        self.assertTrue(entered.wait(5))
        for kind in ("ok", "dns_fail", "dns_fail"):
            self.engine.process(A, _res(kind))
        self.assertEqual(self.channel.arrived, [])
        leave.set()
        self._done(worker)
        self.engine.tick_platform_events()
        self.assertEqual(self.channel.about("A"), ["open", "close", "open"])
        self.assertEqual([(r["closed_at"] is None, r["open_notified"]) for r in self.db.list_platform_events()],
                         [(True, True), (False, True)])
        self.engine.process(A, _res("ok"))
        self.assertEqual(self.channel.about("A"), ["open", "close", "open", "close"])

    def test_failed_notice_of_an_old_episode_does_not_touch_the_new_one(self) -> None:
        self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)], unknown_escalate_cycles=2)
        self._at(0, (A, "dns_fail"))
        self.channel.fail = lambda content: len(self.channel._gates) == 0 and not leave.is_set()
        entered, leave = self.channel.hold("A")
        worker = self._in_thread(lambda: self._at(10, (A, "dns_fail")))
        self.assertTrue(entered.wait(5))
        for kind in ("ok", "dns_fail", "dns_fail"):
            self.engine.process(A, _res(kind))
        self.channel.fail = lambda content, seen=[]: not seen and not seen.append(1)  # noqa: B006
        leave.set()
        self._done(worker)
        self.engine.tick_platform_events()
        self.assertEqual(self.channel.about("A"), ["open"])  # nobody heard of the first one
        self.assertEqual([(r["closed_at"] is None, r["open_notified"]) for r in self.db.list_platform_events()],
                         [(True, True), (False, False)])

    def test_merged_while_its_notice_is_under_way(self) -> None:
        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                self._start()
                self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
                for t in range(0, 40, 10):
                    self._at(t, (A, "dns_fail"))
                entered, leave = self.channel.hold("A")
                self.channel.fail = lambda content, ok=delivered: not ok and "A 已连续" in content
                worker = self._in_thread(lambda: self._at(40, (A, "dns_fail")))
                self.assertTrue(entered.wait(5))
                self.engine.process(B, _res("dns_fail"))
                self.engine.process(C, _res("dns_fail"))
                for target in WEB:
                    self.engine.process(target, _res("ok"))  # over before the first notice is through
                self.assertEqual(self.channel.arrived, [])
                leave.set()
                self._done(worker)
                self.engine.tick_platform_events()
                kinds = [m[:6] for m in self.channel.arrived]
                self.assertEqual(kinds, [OPEN, CLOSE] if delivered else [CLOSE])
                self.assertEqual(self._open_rows(), [])


class RecoveryDeliveryTests(_Notices):
    def _opened_then_closed_unheard(self) -> None:
        for target in WEB:
            self.engine.process(target, _res("dns_fail"))
        self.channel.fail = lambda content: True
        for target in WEB:
            self.engine.process(target, _res("ok"))
        self.assertEqual(self.channel.arrived[0][:6], OPEN)
        self.assertEqual(len(self.channel.arrived), 1)
        self.channel.fail = lambda content: False

    def test_undelivered_recovery_is_retried(self) -> None:
        self._opened_then_closed_unheard()
        self._run(300)
        self.assertEqual([m[:6] for m in self.channel.arrived], [OPEN, CLOSE])

    def test_undelivered_recovery_survives_a_restart_once(self) -> None:
        self._opened_then_closed_unheard()
        self._start(at=20)
        self._run(300, {30: [(x, "ok") for x in WEB]})
        self.assertEqual([m[:6] for m in self.channel.arrived], [CLOSE])
        self._start(at=300)
        self._run(600)
        self.assertEqual(self.channel.arrived, [])

    def test_old_recovery_is_dropped_when_the_fault_is_back(self) -> None:
        self._opened_then_closed_unheard()
        for target in WEB:
            self.engine.process(target, _res("dns_fail"))
        self._run(300)
        self.assertEqual([m[:6] for m in self.channel.arrived], [OPEN, OPEN])

    def test_recovery_of_an_event_nobody_heard_of_is_not_repeated(self) -> None:
        tried = []
        self.channel.fail = lambda content: tried.append(content) is None
        for kind in ("dns_fail", "ok"):
            for target in WEB:
                self.engine.process(target, _res(kind))
        self._run(600)
        self.assertEqual(len(tried), 2)


class CompetitionTests(_Notices):
    def test_many_workers_send_one_notice_once(self) -> None:
        self._two_singles()
        self.clock.now += 60
        barrier = threading.Barrier(8)
        entered, leave = self.channel.hold("A")

        def work(index: int) -> None:
            barrier.wait(10)
            if index % 2:
                self.engine.tick_platform_events()
            else:
                self.engine.process(C, _res("ok"))

        threads = [self._in_thread(lambda i=i: work(i)) for i in range(8)]
        self.assertTrue(entered.wait(10))
        leave.set()
        for thread in threads:
            self._done(thread)
        self.engine.tick_platform_events()
        self.assertEqual((self.channel.about("A"), self.channel.about("B")), (["open"], ["open"]))

    def test_timed_check_and_result_close_the_same_event_once(self) -> None:
        for _ in range(20):
            self._start()
            for target in WEB:
                self.engine.process(target, _res("dns_fail"))
            barrier = threading.Barrier(4)

            def work(target: dict[str, Any] | None, gate: threading.Barrier = barrier) -> None:
                gate.wait(10)
                self.engine.process(target, _res("ok")) if target else self.engine.tick_platform_events()

            threads = [self._in_thread(lambda x=x: work(x)) for x in (*WEB, None)]
            for thread in threads:
                self._done(thread)
            self.assertEqual([m[:6] for m in self.channel.arrived], [OPEN, CLOSE])

    def test_channel_that_raises_or_times_out_is_a_failed_attempt(self) -> None:
        with mock.patch.object(self.channel, "send_markdown", side_effect=TimeoutError("slow")) as send:
            for target in WEB:
                self.engine.process(target, _res("dns_fail"))
            self._run(125)
            self.assertEqual(send.call_count, 3)  # at once, then a minute apart
        self._run(200)
        self.assertEqual([m[:6] for m in self.channel.arrived], [OPEN])

    def test_delivered_but_not_yet_written_when_the_process_dies(self) -> None:
        with mock.patch.object(self.db, "mark_platform_event_notified", side_effect=OSError("killed")):
            for target in WEB:
                self.engine.process(target, _res("dns_fail"))
        self._start(at=10)
        self._run(200)
        self.assertEqual([m[:6] for m in self.channel.arrived], [OPEN])  # told again rather than never


class DispatchTests(_Notices):
    """With a running scheduler the platform worker sends; the check workers never wait for it."""

    def _monitor(self) -> MonitorEngine:
        monitor = MonitorEngine([], self.db, self.engine, self.events, mock.Mock())
        self.addCleanup(monitor.shutdown)
        with mock.patch.object(monitor, "_init_daily_report_state"), \
                mock.patch.object(monitor, "_check_daily_report_due"):
            self.assertTrue(monitor.start())
        self.engine.update_targets_topology(self.targets)
        return monitor

    def test_blocked_platform_channel_holds_up_neither_results_nor_device_alerts(self) -> None:
        self.engine.settings = {**SETTINGS, "failure_threshold": 1}
        device = _target("Core", "ping", "10.0.0.1")
        self.targets = [*WEB, device]
        self._monitor()
        entered, leave = self.channel.hold(OPEN)
        self.addCleanup(leave.set)
        worker = self._in_thread(lambda: [self.engine.process(t, _res("dns_fail")) for t in WEB])
        self.assertTrue(entered.wait(10))
        self._done(worker)
        self.assertEqual(self.engine.process(device, _res("timeout")), "alert")
        self.assertIn("Core", self.channel.arrived[0])
        for target in WEB:
            self.engine.process(target, _res("ok"))
        leave.set()
        self._until(lambda: len(self.channel.arrived) == 3)
        self.assertEqual([m[:6] for m in self.channel.arrived[1:]], [OPEN, CLOSE])

    def _until(self, condition: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            threading.Event().wait(0.02)

    def test_shutdown_sends_nothing_more_and_keeps_what_was_due(self) -> None:
        self._two_singles()
        self.clock.now += 60
        entered, leave = self.channel.hold("A")
        ticker = self._in_thread(self.engine.tick_platform_events)
        self.assertTrue(entered.wait(5))
        MonitorEngine(self.targets, self.db, self.engine, self.events, mock.Mock()).shutdown()
        leave.set()
        self._done(ticker)
        self.assertEqual(len(self.channel.arrived), 1)  # what was under way, nothing after it
        self._start(at=200)
        self._use(*WEB)
        self._run(300)
        self.assertEqual((self.channel.about("A"), self.channel.about("B")), ([], ["open"]))


class OwedRecoveryTests(_Notices):
    """The operator was told that A is broken and must learn that it is not, whatever happens to
    the events and the channel in between."""

    def setUp(self) -> None:
        super().setUp()
        self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
        self._many("dns_fail", 5, A)
        self.assertEqual(self.channel.about("A 已连续"), ["open"])

    def _many(self, kind: str, count: int, *targets: dict[str, Any]) -> None:
        for _ in range(count):
            for target in targets:
                self.engine.process(target, _res(kind))

    def _channel(self, works: bool) -> None:
        self.channel.fail = lambda _content: not works

    def _pending(self) -> int:
        return len(self.db.undelivered_platform_recoveries("2000-01-01"))

    def test_fault_that_returns_while_the_channel_is_down(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self._channel(False)
                self._many("ok", 1, A)
                self._run(10)
                self._many("dns_fail", 5, A)
                self._run(20)
                if restart:
                    self._start(at=20)
                    self._use(*self.targets)
                    self._channel(False)
                self._many("ok", 1, A)
                self._run(30)
                self._channel(True)
                self._run(900)
                self.assertEqual((self._rules(), self.channel.arrived[-1][:6]), ([], CLOSE))
                self.assertEqual(len([m for m in self.channel.arrived if m.startswith(CLOSE)]), 1)
                self.assertEqual(self._pending(), 0)

    def test_fault_taken_over_by_a_common_event_nobody_hears_of(self) -> None:
        for recovered_before in (True, False):
            with self.subTest(recovered_before=recovered_before):
                self.setUp()
                if recovered_before:
                    self._channel(False)
                    self._many("ok", 1, A)
                    self._run(20)
                else:  # still open, but B and C fail so much later that it is another fault
                    self._run(300, {t: [(B, "ok"), (C, "ok"), (A, "dns_fail")] for t in range(10, 300, 10)})
                    self._channel(False)
                self._many("dns_fail", 1, *WEB)
                self.assertEqual(self._rules(), ["common:dns_fail:http"])
                self._run(320)
                self._many("ok", 1, *WEB)
                self._run(330)
                self._channel(True)
                self._run(1200)
                self.assertEqual((self._rules(), self.channel.arrived[-1][:6]), ([], CLOSE))
                self.assertEqual(self._pending(), 0)

    def test_delivery_that_ends_after_the_event_was_taken_over(self) -> None:
        self._many("ok", 1, A)
        self._channel(False)
        self._many("dns_fail", 5, A)
        self._run(300, {t: [(B, "ok"), (C, "ok"), (A, "dns_fail")] for t in range(10, 300, 10)})
        self._channel(True)
        entered, leave = self.channel.hold("A 已连续")
        ticker = self._in_thread(lambda: self._run(400))
        self.assertTrue(entered.wait(10))
        self.engine.set_platform_dispatch(lambda: True)
        self._many("dns_fail", 1, *WEB)
        self._many("ok", 1, *WEB)
        self.channel.fail = lambda content: content.startswith(CLOSE)  # the recovery fails at first
        leave.set()
        self._done(ticker)
        self.assertEqual(self.channel.arrived[-1][:6], OPEN)
        self._channel(True)
        self._run(1000)
        self.assertEqual(self.channel.arrived[-1][:6], CLOSE)

    def test_global_opening_that_arrives_after_common_events_took_over(self) -> None:
        web = [_target(f"W{i}") for i in range(6)]
        dns, denied = web[:3], web[3:]
        self._many("ok", 1, A)
        self._use(*web, unknown_escalate_percent=60)
        entered, leave = self.channel.hold("的检查项无法采集")

        def fail() -> None:
            for _ in range(2):
                self._many("dns_fail", 1, *dns[:2])
                self._many("permission", 1, *denied[:2])
                self._many("ok", 1, dns[2], denied[2])
            self._run(200)

        opening = self._in_thread(fail)
        self.assertTrue(entered.wait(10))
        self.engine.set_platform_dispatch(lambda: True)
        self._many("dns_fail", 1, *dns)
        self._many("permission", 1, *denied)
        self.assertEqual(set(self._rules()), {"common:dns_fail:http", "common:permission:http"})
        self._many("ok", 1, *web)
        self.channel.fail = lambda content: "的检查项无法采集" not in content
        leave.set()
        self._done(opening)
        self._run(300)
        self._channel(True)
        self._run(1500)
        said = "".join(m for m in self.channel.arrived if m.startswith(CLOSE))
        for name in ("W0", "W1", "W3", "W4"):
            self.assertIn(name, said)

    def test_member_working_before_the_event_was_renewed_is_reported(self) -> None:
        others = [_target(name) for name in ("E", "F", "G")]
        self._many("ok", 1, A)
        self._use(*WEB, *others)
        self._run(10, {0: [(x, "dns_fail") for x in WEB] + [(x, "ok") for x in others]})
        self._run(700, {t: [(A, "ok"), (B, "dns_fail"), (C, "dns_fail"), *[(x, "ok") for x in others]]
                        for t in range(60, 700, 60)})
        self._run(800, {t: [(A, "ok"), *[(x, "dns_fail") for x in (B, C, *others)]] for t in range(720, 800, 60)})
        self._run(900, {840: [(x, "ok") for x in (*WEB, *others)]})
        self.assertEqual(self._rules(), [])
        said = "".join(m for m in self.channel.arrived if m.startswith(CLOSE))
        for target in (*WEB, *others):
            self.assertIn(target["name"], said)

    def test_queued_recovery_then_a_flap_then_a_restart(self) -> None:
        self.engine.set_platform_dispatch(lambda: True)  # the worker does not get to it
        self._many("ok", 1, A)
        self._many("dns_fail", 5, A)
        self._many("ok", 1, A)
        self._start(at=10)
        self._use(*self.targets)
        self._run(100, {20: [(A, "ok")]})
        self.assertEqual([m[:6] for m in self.channel.arrived], [CLOSE])

    def test_stored_recovery_waits_for_news_after_a_restart(self) -> None:
        self._channel(False)
        self._many("ok", 1, A)
        self._start(at=10)
        self._use(*self.targets)
        self._run(300, {t: [(A, "dns_fail")] for t in (20, 80)})
        self.assertEqual(self.channel.arrived, [])  # failing again, not enough for an event yet
        self._run(400, {310: [(A, "ok")]})
        self.assertEqual([m[:6] for m in self.channel.arrived], [CLOSE])
        self.setUp()
        self._channel(False)
        self._many("ok", 1, A)
        self._start(at=10)
        self._use(*self.targets)
        self._run(300)
        self.assertEqual(self.channel.arrived, [])
        self._run(700)  # no news at all: it did recover then, and the message says when
        self.assertEqual([m[:6] for m in self.channel.arrived], [CLOSE])

    def test_cancelled_recovery_does_not_come_back(self) -> None:
        self._channel(False)
        self._many("ok", 1, A)
        self._run(10)
        self._channel(True)
        self._many("dns_fail", 1, *WEB)
        self._run(200)
        self._many("ok", 1, *WEB)
        self._run(210)
        self.assertEqual(self._pending(), 0)
        self.assertEqual([m[:6] for m in self.channel.arrived], [OPEN, OPEN, CLOSE])

    def test_recoveries_are_bounded_in_number_and_time(self) -> None:
        self._many("permission", 5, B)
        self.assertEqual(self.channel.about("B 已连续"), ["open"])
        with mock.patch("app.core.platform_notices.RECOVERY_LIMIT", 1):
            self._channel(False)
            self._many("ok", 1, A, B)
            self.assertEqual(len(self.engine.platform_events._notices._recoveries), 1)
        self.engine.tick_platform_events()
        self.clock.now += 25 * 3600
        self._channel(True)
        self.engine.tick_platform_events()
        self.assertEqual([m for m in self.channel.arrived if m.startswith(CLOSE)], [])

    def test_failing_channel_is_left_alone_until_the_timed_check(self) -> None:
        tried: list[str] = []
        self.channel.fail = lambda content: tried.append(content) is None
        self._use(*WEB, *[_target(f"X{i}", "ping", f"10.0.1.{i}") for i in range(20)],
                  aggregate_min_checks=50, unknown_escalate_cycles=2, unknown_escalate_percent=100)
        self.engine.set_platform_dispatch(lambda: True)
        pings = self.targets[3:11]
        self._many("permission", 2, *pings)
        self.engine.tick_platform_events()
        self.assertEqual(len(tried), 3)
        wanted: list[int] = []
        self.engine.set_platform_dispatch(lambda: wanted.append(1) is None)
        for _ in range(4):
            self.engine.tick_platform_events()
        self.clock.now += 60
        self.engine.tick_platform_events()
        wanted.clear()
        self._many("permission", 1, *pings)
        self.assertEqual(wanted, [])

    def test_everyone_the_operator_was_told_about_is_reported_working(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self._many("ok", 1, A)
                self._many("dns_fail", 1, *WEB)
                self._channel(False)
                self._many("ok", 1, *WEB)
                self._run(10)
                self._many("dns_fail", 5, A)
                self._run(20)
                if restart:
                    self._start(at=30)
                    self._use(*self.targets)
                self._channel(True)
                self._run(200, {100: [(x, "ok") for x in WEB]})
                self._run(300)
                self._run(1200)
                self.assertEqual(self.channel.arrived[-1][:6], CLOSE)
                said = "".join(m for m in self.channel.arrived if m.startswith(CLOSE))
                for target in WEB:
                    self.assertIn(target["name"], said)

    def test_global_event_split_between_two_common_ones(self) -> None:
        web = [_target(f"W{i}") for i in range(6)]
        dns, denied = web[:3], web[3:]
        self._many("ok", 1, A)
        self._use(*web, unknown_escalate_percent=60)
        for _ in range(2):
            self._many("dns_fail", 1, *dns[:2])
            self._many("permission", 1, *denied[:2])
            self._many("ok", 1, dns[2], denied[2])
        self._run(200)
        self.assertEqual(self._rules(), ["unknown:global"])
        self.assertIn("W0、W1、W3、W4", self.channel.arrived[-1])
        self._channel(False)
        self._many("dns_fail", 1, *dns)
        self._many("permission", 1, *denied)
        self.assertEqual(set(self._rules()), {"common:dns_fail:http", "common:permission:http"})
        self._start(at=400)
        self._use(*web, unknown_escalate_percent=60)
        self._channel(False)
        self._many("ok", 1, *web)
        self._run(500)
        self._channel(True)
        self._run(1500)
        said = "".join(m for m in self.channel.arrived if m.startswith(CLOSE))
        for name in ("W0", "W1", "W3", "W4"):
            self.assertIn(name, said)


class ToldTests(_Notices):
    """One list says what the operator believes to be broken; each case starts with A, B, C, D
    reported as failing together, all working again, and that recovery undelivered."""

    def setUp(self) -> None:
        super().setUp()
        self._use(*FOUR, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)], aggregate_min_checks=4)
        self._do("dns_fail", *FOUR)
        self.assertEqual(len(self.channel.arrived), 1)
        self._down(True)
        self._do("ok", *FOUR)
        self._run(10)
        for _ in range(5):
            self._do("dns_fail", A)
        self._run(20)
        self.assertEqual(self._rules(), [f"unknown:{MonitorDatabase.target_key(A)}"])

    def _without(self, gone: dict[str, Any]) -> None:
        self._use(*[{**target, "enabled": target["name"] != gone["name"]} for target in self.targets])

    def _do(self, kind: str, *targets: dict[str, Any]) -> None:
        for target in targets:
            self.engine.process(target, _res(kind))

    def _down(self, down: bool) -> None:
        self.channel.fail = lambda _content: down

    def _told(self) -> list[str]:
        return sorted(json.loads(self.db.load_app_state()["platform_told"]).values())

    def _recovered(self) -> list[list[str]]:
        """The checks each delivered recovery calls working."""
        out = []
        for text in self.channel.arrived:
            if text.startswith(CLOSE):
                lines = {line.split("**")[1]: line.split("：", 1)[1] for line in text.splitlines() if line.startswith("> **")}
                still = lines.get("仍无法采集", "").split("、")
                out.append([name for name in lines["受影响检查项"].split("、") if name not in still])
        return out

    def test_others_are_reported_while_one_still_fails(self) -> None:
        self._down(False)
        self._run(200)
        self.assertEqual(self._recovered(), [["B", "C", "D"]])
        self.assertEqual(self._told(), ["A"])
        self._do("ok", A)
        self._run(300)
        self.assertEqual((self._recovered(), self._told()), ([["B", "C", "D"], ["A"]], []))

    def test_disabling_the_failing_one_loses_nothing(self) -> None:
        self._without(A)
        self._down(False)
        self._run(200)
        self.assertEqual((self._recovered(), self._told()), ([["B", "C", "D"]], []))

    def test_only_working_checks_are_called_recovered(self) -> None:
        for case in ("failing", "disabled", "restart"):
            with self.subTest(case=case):
                self.setUp()
                self._do("dns_fail", B)
                if case == "disabled":
                    self._without(B)
                if case == "restart":
                    self._start(at=30)
                    self._use(*self.targets)
                self._down(False)
                self._do("ok", A, C, D)
                self._run(900)
                self.assertNotIn("B", [name for names in self._recovered() for name in names])
                self.assertEqual({name for names in self._recovered() for name in names}, {"A", "C", "D"})
                if case != "disabled":
                    self._do("ok", B)
                    self._run(1000)
                    self.assertEqual(self._recovered()[-1], ["B"])
                self.assertEqual(self._told(), [])

    def test_check_failing_once_as_the_event_ends_is_reported_later(self) -> None:
        self._down(False)
        self._do("internal", B)
        self._do("ok", A)
        self._run(200)
        self.assertEqual(self._told(), ["B"])
        self._do("ok", B)
        self._run(300)
        self.assertEqual((self._recovered()[-1], self._told()), (["B"], []))

    def test_report_that_arrives_while_the_recovery_is_sent_is_kept(self) -> None:
        self._down(False)
        entered, leave = self.channel.hold("此前报告的")
        ticker = self._in_thread(lambda: self._run(200))
        self.assertTrue(entered.wait(10))
        for _ in range(5):
            self._do("internal", B)
        leave.set()
        self._done(ticker)
        self.assertEqual(self._told(), ["A", "B"])

    def test_rows_from_before_the_list_was_kept(self) -> None:
        _Notices.setUp(self)
        self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
        self._do("dns_fail", *WEB)
        self._down(True)
        self._do("ok", *WEB)
        con = sqlite3.connect(self.db.db_path)
        self.assertEqual(con.execute("DELETE FROM app_state WHERE key = 'platform_told'").rowcount, 1)
        con.commit()
        con.close()
        self._start(at=10)
        self._use(*self.targets)
        self._down(True)
        self._do("ok", B, C)
        for _ in range(5):
            self._do("dns_fail", A)
        self._down(False)
        self._run(200)
        self.assertEqual(self._recovered(), [["B", "C"]])

    def test_retried_recovery_of_checks_that_fail_for_another_reason(self) -> None:
        for some_work in (False, True):
            with self.subTest(some_work=some_work):
                _Notices.setUp(self)
                self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
                self._do("dns_fail", *WEB)
                self._down(True)
                self._do("ok", *WEB)
                self._run(10)
                failing = [A, B] if some_work else WEB
                self._down(False)
                self._do("internal", *failing)
                self._run(300)
                self.assertEqual(self._recovered(), [["C"]] if some_work else [])
                self.assertEqual(self._told(), [x["name"] for x in failing])
                self._do("ok", *failing)
                self._run(600)
                self.assertEqual(sorted(name for names in self._recovered() for name in names), ["A", "B", "C"])
                self.assertEqual(self._told(), [])

    def test_check_called_still_failing_is_reported_when_it_works(self) -> None:
        for worked_before_the_retry in (False, True):
            with self.subTest(worked_before_the_retry=worked_before_the_retry):
                _Notices.setUp(self)
                self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
                for _ in range(5):
                    self._do("dns_fail", A)
                self._do("dns_fail", B, C)  # they join a fault reported for A alone
                self.assertEqual((self._rules(), self._told()), (["common:dns_fail:http"], ["A"]))
                self._down(True)
                self._do("ok", *WEB)
                self._run(10)
                self._do("internal", B)
                if worked_before_the_retry:
                    self._do("ok", B)
                self._down(False)
                self._run(200)
                self.assertEqual(self._recovered(), [["A", "B", "C"] if worked_before_the_retry else ["A", "C"]])
                self.assertEqual(self._told(), [] if worked_before_the_retry else ["B"])
                self._do("ok", B)
                self._run(300)
                self.assertEqual((self._recovered()[-1], self._told()), (
                    ["A", "B", "C"] if worked_before_the_retry else ["B"], []))

    def test_retry_does_not_repeat_an_outdated_still_failing(self) -> None:
        _Notices.setUp(self)
        self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)])
        self._do("dns_fail", *WEB)
        self._run(110, {t: [(A, "ok"), (B, "ok"), (C, "permission")] for t in range(20, 110, 20)})
        self.assertIn("common:dns_fail:http", self._rules())
        self._down(True)
        self._run(200, {t: [(A, "ok"), (B, "ok"), (C, "permission")] for t in range(120, 200, 20)})
        self.assertNotIn("common:dns_fail:http", self._rules())
        self._do("ok", C)
        self._down(False)
        self._run(400)
        self.assertIn(["A", "B", "C"], self._recovered())

    def test_check_that_has_not_reported_since_the_restart_is_not_called_recovered(self) -> None:
        # C has an event of its own, or only fails for another reason (told of, or merged in silently).
        for reported, told in ((True, True), (False, True), (False, False)):
            with self.subTest(reported=reported, told=told):
                _Notices.setUp(self)
                self._use(*WEB, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)],
                          unknown_escalate_cycles=5 if reported else 60)
                self._do("dns_fail", *WEB)
                if not told:
                    self.db.save_app_state("platform_told", json.dumps({MonitorDatabase.target_key(A): "A"}))
                self._run(200, {t: [(A, "dns_fail"), (B, "dns_fail"), (C, "permission")] for t in range(20, 200, 20)})
                self.assertEqual(f"unknown:{MonitorDatabase.target_key(C)}" in self._rules(), reported)
                self._start(at=210)
                self._use(*self.targets, unknown_escalate_cycles=5 if reported else 60)
                self._do("ok", A, B)
                self._run(230)
                self.assertEqual(len(self.channel.arrived), int(reported))  # else it waits for C, for a while
                self._run(900)
                text, = self.channel.arrived
                self.assertIn(f"> **{'仍无法采集' if reported else '重启后尚无检测结果'}**：C\n", text)
                self.assertEqual(self._told(), ["C"])
                self._do("ok", C)
                self._run(1000)
                self.assertEqual((self._recovered()[-1], self._told()), (["C"], []))

    def test_unreported_check_that_had_left_an_open_event_is_not_called_failing(self) -> None:
        _Notices.setUp(self)
        self._use(*FOUR, *[_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)], unknown_escalate_cycles=60)
        self._do("dns_fail", A, B, C)
        self._run(400, {t: [(A, "dns_fail"), (B, "ok"), (C, "ok"), (D, "ok")] for t in range(20, 400, 20)})
        self._do("internal", B, C, D)
        self._run(600, {t: [(A, "dns_fail"), (B, "ok"), (C, "internal"), (D, "internal")]
                        for t in range(420, 600, 20)})
        self.assertEqual(set(self._rules()), {"common:dns_fail:http", "common:internal:http"})
        self._start(at=610)
        self._use(*self.targets, unknown_escalate_cycles=60)
        self._do("dns_fail", A)
        self._do("ok", C, D)
        self._run(630)
        self.assertEqual(self.channel.arrived, [])  # it waits for B
        self._do("ok", B)
        self._run(700)
        self.assertEqual(self._recovered(), [["B", "C", "D"]])

    def test_baseline_that_cannot_be_collected_as_the_others_return(self) -> None:
        _Notices.setUp(self)
        points = [{**_target(name, "ping", f"10.0.1.{i}"), "baseline": True} for i, name in enumerate(("G1", "G2"))]
        self._use(*points)
        for point in points:
            self.engine.process(point, {"status": "down"})
        self.assertEqual((self._rules(), self._told_in_memory()), (["baseline:all"], []))
        self._do("permission", points[0])
        self._do("ok", points[1])
        self._run(60)
        self.assertEqual((self._recovered(), self._told()), ([["G2"]], ["G1"]))
        self._do("ok", points[0])
        self._run(120)
        self.assertEqual((self._recovered(), self._told()), ([["G2"], ["G1"]], []))

    def _told_in_memory(self) -> list[str]:
        return sorted(entry.name for entry in self.engine.platform_events._told.entries.values())

    def test_flapping_check_is_not_called_recovered_while_a_common_event_is_open(self) -> None:
        for flaps in (True, False):
            with self.subTest(flaps=flaps):
                super().setUp()
                others = [_target(name) for name in ("E", "F", "G")]
                self._use(*WEB, *others)
                self._run(610, {t: [(x, "dns_fail") for x in WEB] + [(x, "ok") for x in others]
                                for t in range(0, 610, 60)})
                self._run(670, {620: [(B, "ok"), *[(x, "dns_fail") for x in (A, C, *others)]]})
                self.assertEqual(len(self.channel.arrived), 2)  # the event was renewed without B
                self._run(890, {t: [(x, "dns_fail") for x in (A, C, *others)] for t in range(680, 890, 60)})
                self.assertEqual(self._recovered(), [])  # B, checked less often, has worked once
                kind = "dns_fail" if flaps else "ok"
                self._run(1300, {t: [(B, kind), *[(x, "dns_fail") for x in (A, C, *others)]]
                                 for t in range(900, 1300, 60)})
                self.assertEqual(self._recovered(), [] if flaps else [["B"]])


if __name__ == "__main__":
    unittest.main()
