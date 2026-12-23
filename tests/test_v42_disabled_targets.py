"""R2.1: a target that is disabled, deleted or replaced is in no notification any more, whether one
was still waiting, being retried, merged, or stored for a restart. The others keep theirs."""
from __future__ import annotations

import re
import threading
import unittest
from typing import Any

from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import _target
from tests.test_v42_platform_lifecycle import COMMON
from tests.test_v42_platform_merge import _single
from tests.test_v42_platform_notices import CLOSE, OPEN, _Notices
from tests.test_v42_platform_tick import WEB, A, B, C

D = _target("D")
OTHERS = [_target(f"P{i}", "ping", f"10.0.0.{i}") for i in range(8)]
OFF = {**A, "enabled": False}
AWAY = {  # what can happen to A
    "disabled": lambda rest: [OFF, *rest],
    "deleted": lambda rest: list(rest),
    "address": lambda rest: [{**A, "address": "https://new.example.com"}, *rest],
    "type": lambda rest: [{**A, "check_type": "tcp"}, *rest],
    "name": lambda rest: [{**A, "name": "N"}, *rest],
}


class _Disabled(_Notices):
    def _fail(self, on: bool = True) -> None:
        self.channel.fail = lambda _content: on

    def _messages(self, what: str) -> list[tuple[str, list[str]]]:
        """Title and names of the messages that arrived."""
        found = []
        for text in self.channel.arrived:
            if text.startswith(what):
                names = re.search(r"受影响检查项\*\*：(.*)", text)
                found.append((text.splitlines()[0].removeprefix(what), names[1].split("、") if names else []))
        return found

    def _names(self, what: str) -> list[list[str]]:
        return [names for _title, names in self._messages(what)]

    def _reload(self, *targets: dict[str, Any]) -> None:
        self.engine.stop_platform_events()
        self.targets = list(targets)  # what the app finds when it starts
        self._start(at=self.clock.now - 1000 + 1)
        self._use(*targets)

    def _later(self, seconds: float = 200) -> None:
        end = self.clock.now - 1000 + seconds
        while self.clock.now - 1000 < end:
            self._at(self.clock.now - 1000 + 10)

    def _down(self, *targets: dict[str, Any], kind: str = "dns_fail", times: int = 1) -> None:
        for _ in range(times):
            self._at(self.clock.now - 1000 + 10, *[(t, kind) for t in targets])

    def _nothing_about(self, name: str) -> None:
        for text in self.channel.arrived:
            self.assertNotIn(name, re.findall(r"\w+", text), text)

    def _single_down(self, *, delivered: bool) -> None:
        self._use(*WEB, *OTHERS)
        self._fail(not delivered)
        self._down(A, times=5)
        self.assertEqual(self._rules(), [_single(A)])

    def _common_down(self, *, delivered: bool, targets: tuple[dict[str, Any], ...] = (A, B, C, D)) -> None:
        self._use(*targets, *OTHERS)
        self._fail(not delivered)
        self._down(*targets)
        self.assertEqual(self._rules(), [COMMON])


class WaitingNoticeTests(_Disabled):
    def test_undelivered_opening_of_a_single_check(self) -> None:
        for name, change in AWAY.items():
            for restart in (False, True):
                with self.subTest(change=name, restart=restart):
                    self.setUp()
                    self._single_down(delivered=False)
                    if restart:  # changed while the app was not running
                        self._reload(*change([B, C, *OTHERS]))
                    else:
                        self._use(*change([B, C, *OTHERS]))
                    self._fail(False)
                    self._later()
                    self.assertEqual((self.channel.arrived, self._rules(), self._open_rows()), ([], [], []))
                    self.assertIn("已停用或移除", self.db.list_platform_events()[0]["note"])
                    self.assertEqual(self.db.list_platform_events()[0]["affected"], ["A"])

    def test_undelivered_recovery_of_a_single_check(self) -> None:
        for name, change in AWAY.items():
            for restart in (False, True):
                with self.subTest(change=name, restart=restart):
                    self.setUp()
                    self._single_down(delivered=True)
                    self._fail()
                    self._at(100, (A, "ok"))
                    sent = len(self.channel.arrived)
                    if restart:
                        self._reload(*change([B, C, *OTHERS]))
                    else:
                        self._use(*change([B, C, *OTHERS]))
                    self._fail(False)
                    self._later()
                    self.assertEqual(self.channel.arrived[sent:], [])
                    self.assertEqual(self.db.undelivered_platform_recoveries("2000"), [])

    def test_nothing_is_claimed_right_after_the_change(self) -> None:
        self._single_down(delivered=False)
        self.clock.now += 100
        self.assertTrue(self.engine.platform_events.notice_due())
        self._use(OFF, B, C, *OTHERS)
        self.assertFalse(self.engine.platform_events.notice_due())
        self.assertIsNone(self.engine.platform_events.claim_notice())

    def test_shared_events_go_on_without_the_check(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self._common_down(delivered=False)
                self._use(OFF, B, C, D, *OTHERS)
                if restart:
                    self._reload(A, B, C, D, *OTHERS)  # on again: the stored event has forgotten it all the same
                self._fail(False)
                self._later()
                self.assertEqual(self._messages(OPEN), [("域名解析失败：3 个 HTTP 检查项受影响", ["B", "C", "D"])])
                self._at(400, *[(t, "ok") for t in (B, C, D)])
                self._later(1000)
                self.assertEqual(self._names(CLOSE), [["B", "C", "D"]])
                self._nothing_about("A")

    def test_delivered_shared_event_recovers_without_the_check(self) -> None:
        for when in ("open", "recovery waiting", "recovery stored"):
            with self.subTest(when=when):
                self.setUp()
                self._common_down(delivered=True)
                if when != "open":
                    self._fail()
                    self._at(100, *[(t, "ok") for t in (A, B, C, D)])
                self._use(OFF, B, C, D, *OTHERS)
                if when == "recovery stored":
                    self._reload(A, B, C, D, *OTHERS)
                self._fail(False)
                for _ in range(3):
                    self._at(self.clock.now - 1000 + 10, *[(t, "ok") for t in (B, C, D)])
                self._later(900)
                self.assertEqual(self._messages(CLOSE), [("域名解析失败：3 个 HTTP 检查项受影响", ["B", "C", "D"])])

    def test_all_members_gone_cancels_a_shared_event(self) -> None:
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                self.setUp()
                self._common_down(delivered=delivered)
                sent = len(self.channel.arrived)
                self._use(*OTHERS)
                self._fail(False)
                self._later()
                self.assertEqual((self.channel.arrived[sent:], self._rules(), self._open_rows()), ([], [], []))

    def test_global_event(self) -> None:
        kinds = ("dns_fail", "permission", "internal", "dns_fail")
        targets = (A, B, C, D)
        self._use(*targets, *OTHERS[:6], unknown_escalate_percent=33)
        self._fail()
        for _ in range(4):
            self._at(self.clock.now - 1000 + 60, *zip(targets, kinds, strict=True))
        self.assertEqual(self._rules(), ["unknown:global"])
        self._use(OFF, B, C, D, *OTHERS[:6], unknown_escalate_percent=33)
        self._fail(False)
        self._later(70)
        self.assertEqual(self._messages(OPEN), [("33% 的检查项无法采集", ["B", "C", "D"])])

    def test_merged_event_is_about_the_others(self) -> None:
        self._single_down(delivered=False)
        self._down(A, B, C)
        self.assertEqual(self._rules(), [COMMON])
        self._use(OFF, B, C, *OTHERS)
        self._fail(False)
        self._later()
        self.assertEqual(self._names(OPEN), [["B", "C"]])

    def test_checks_that_joined_silently_are_reported_when_the_reported_one_goes(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self._single_down(delivered=True)
                self._down(A, B, C)  # the same fault: no second message
                self.assertEqual((self._rules(), self._names(OPEN)), ([COMMON], [["A"]]))
                self._fail(restart)
                self._use(OFF, B, C, *OTHERS)
                if restart:
                    self._later(20)
                    self._reload(OFF, B, C, *OTHERS)
                    self._fail(False)
                self._later()
                self.assertEqual(self._names(OPEN), [["A"], ["B", "C"]] if not restart else [["B", "C"]])
                self._reload(OFF, B, C, *OTHERS)
                self._later()
                self.assertEqual(self.channel.arrived, [])  # and only once

    def test_checks_that_work_again_are_not_reported_as_broken(self) -> None:
        for paused in (False, True):
            for delivered in (False, True):
                with self.subTest(paused=paused, delivered=delivered):
                    self.setUp()
                    self._single_down(delivered=delivered)
                    self._down(A, B, C)
                    self.assertEqual(self._rules(), [COMMON])
                    self._at(100, (B, "ok"), (C, "ok"))
                    self._fail(False)
                    self.clock.now += 70
                    sent = len(self.channel.arrived)
                    if paused:
                        self.engine.restart_platform_wait()
                    self._use(OFF, B, C, *OTHERS)
                    self.assertIsNone(self.engine.platform_events.claim_notice())
                    for _ in range(30):
                        self.clock.now += 10
                        self.engine.tick_platform_events(evaluate=not paused)
                    self.assertFalse([m for m in self.channel.arrived[sent:] if m.startswith(OPEN)])

    def test_checks_that_worked_only_for_a_moment_are_reported(self) -> None:
        """They work while the reported one is disabled, and fail again before anything is judged."""
        for paused in (False, True):
            with self.subTest(paused=paused):
                self.setUp()
                self._single_down(delivered=True)
                self._down(A, B, C)
                self._at(100, (B, "ok"), (C, "ok"))
                sent = len(self.channel.arrived)
                if paused:
                    self.engine.restart_platform_wait()
                self._use(OFF, B, C, *OTHERS)
                if paused:
                    for _ in range(3):
                        self.clock.now += 10
                        self.engine.tick_platform_events(evaluate=False)
                    self.engine.restart_platform_wait()
                self._down(B, C)
                self._later()
                opened = [m for m in self.channel.arrived[sent:] if m.startswith(OPEN)]
                self.assertEqual(len(opened), 1, self.channel.arrived[sent:])
                self.assertIn("B、C", opened[0])

    def test_paused_tick_records_the_change(self) -> None:
        self._single_down(delivered=False)
        self.engine.set_platform_dispatch(lambda: True)
        self._use(OFF, B, C, *OTHERS)
        self.engine.tick_platform_events(evaluate=False)
        self.assertEqual((self._rules(), self._open_rows()), ([], []))

    def test_the_reported_checks_are_not_called_recovered(self) -> None:
        self._common_down(delivered=True)
        self._use(OFF, B, C, D, *OTHERS)
        self._use(A, B, C, D, *OTHERS)
        self._at(100, *[(t, "ok") for t in (A, B, C, D)])
        self._later(900)
        self.assertEqual(self._names(CLOSE), [["B", "C", "D"]])


class BaselineTests(_Disabled):
    def _points(self, count: int) -> list[dict[str, Any]]:
        return [{**_target(f"G{i}", "ping", f"192.168.1.{i}"), "baseline": True} for i in range(count)]

    def test_baseline_event(self) -> None:
        for change in ({"enabled": False}, {"baseline": False}, None):
            for count in (2, 3):
                with self.subTest(change=change, count=count):
                    self.setUp()
                    first, *rest = points = self._points(count)
                    self._use(*points, A)
                    self._fail()
                    self._down(*points, kind="timeout")
                    self.assertEqual(self._rules(), ["baseline:all"])
                    self._use(*([{**first, **change}] if change else []), *rest, A)
                    self._fail(False)
                    self._later()
                    self.assertEqual(self._messages(OPEN), [] if count == 2 else [
                        ("全部内网基准点异常：2 个基准点无响应", ["G1", "G2"])])
                    self.assertEqual(self._rules(), [] if count == 2 else ["baseline:all"])


    def test_recovery_of_a_delivered_baseline_event(self) -> None:
        points = self._points(3)
        self._use(*points, A)
        self._down(*points, kind="timeout")
        self._use({**points[0], "enabled": False}, *points[1:], A)
        self._at(100, *[(t, "ok") for t in points[1:]])
        self._later(30)
        self.assertEqual(self._messages(CLOSE), [("全部内网基准点异常：2 个基准点无响应", ["G1", "G2"])])


class ComingBackTests(_Disabled):
    def test_off_and_on_again_right_before_the_app_exits(self) -> None:
        self._single_down(delivered=False)
        self.engine.set_platform_dispatch(lambda: True)  # the worker does not get round to it
        self._use(OFF, B, C, *OTHERS)
        self._use(*WEB, *OTHERS)
        events, now = self.engine.platform_events, self.clock.now
        self.clock.now += 100
        self.assertIsNone(events.claim_notice())
        events._latest[MonitorDatabase.target_key(A)] = "dns_fail"
        self.assertFalse(events._covered(MonitorDatabase.target_key(A)))
        del events._latest[MonitorDatabase.target_key(A)]
        self.clock.now = now
        self._reload(*WEB, *OTHERS)
        self._fail(False)
        self._later()
        self.assertEqual((self.channel.arrived, self._open_rows()), ([], []))

    def test_cancelled_shared_event_covers_nobody(self) -> None:
        self._common_down(delivered=True)
        self.engine.set_platform_dispatch(lambda: True)
        self._use(*OTHERS)
        self._use(A, B, C, D, *OTHERS)
        self.engine.platform_events._latest[MonitorDatabase.target_key(A)] = "dns_fail"
        self.assertFalse(self.engine.platform_events._covered(MonitorDatabase.target_key(A)))

    def test_enabled_again_starts_anew(self) -> None:
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                self.setUp()
                self._single_down(delivered=delivered)
                sent = len(self.channel.arrived)
                self._use(OFF, B, C, *OTHERS)
                self._use(*WEB, *OTHERS)
                self._fail(False)
                self._later()
                self._at(400, (A, "ok"))
                self._later()
                self.assertEqual(self.channel.arrived[sent:], [])
                self._down(A, times=4)
                self.assertEqual(self.channel.arrived[sent:], [])
                self._down(A)
                self.assertEqual(self.channel.about("A 已连续")[-1:], ["open"])
                self.assertEqual(len(self.channel.arrived), sent + 1)

    def _while_sending(self, what: str, act: Any, *, arrives: bool) -> None:
        entered, leave = self.channel.hold(what)
        ticker = self._in_thread(self.engine.tick_platform_events)
        self.assertTrue(entered.wait(5))
        act()
        self._fail(not arrives)
        leave.set()
        self._done(ticker)
        self._fail(False)

    def _off_and_on(self) -> None:
        self._use(OFF, B, C, *OTHERS)
        self._use(*WEB, *OTHERS)

    def test_result_of_a_notice_under_way_does_not_reach_the_new_episode(self) -> None:
        """The message itself can no longer be called back; that is as far as it goes."""
        for arrives in (True, False):
            for away in (self._off_and_on, lambda: self._use(OFF, B, C, *OTHERS)):
                with self.subTest(arrives=arrives):
                    self.setUp()
                    self._single_down(delivered=False)
                    self._fail(False)
                    self.clock.now += 100
                    self._while_sending("A", away, arrives=arrives)
                    self._use(*WEB, *OTHERS)
                    self._at(300, (A, "ok"))
                    self._later()
                    self.assertEqual(self._names(CLOSE), [])
                    self._down(A, times=5)
                    self.assertEqual(self._names(OPEN), [["A"]] * (1 + arrives))
                    self.assertEqual(self._open_rows(), [_single(A)])

    def test_recovery_under_way(self) -> None:
        for arrives in (True, False):
            with self.subTest(arrives=arrives):
                self.setUp()
                self._common_down(delivered=True)
                self._fail()
                self._at(100, *[(t, "ok") for t in (A, B, C, D)])
                self._fail(False)
                self.clock.now += 100
                self._while_sending(CLOSE, lambda: self._use(OFF, B, C, D, *OTHERS), arrives=arrives)
                self._later()
                self.assertEqual(self._names(CLOSE), [["A", "B", "C", "D"] if arrives else ["B", "C", "D"]])
                self.assertEqual(self.db.undelivered_platform_recoveries("2000"), [])

    def test_joined_while_the_notice_about_the_disabled_one_was_sent(self) -> None:
        self._single_down(delivered=False)
        self._fail(False)
        self.clock.now += 60

        def act() -> None:
            self.engine.set_platform_dispatch(lambda: True)
            for target in (A, B, C):
                self.engine.process(target, {"status": "unknown", "error_kind": "dns_fail", "check_time": "x"})
            self.assertFalse(self.engine.platform_events.notice_due())  # that notice would do for them
            self._use(OFF, B, C, *OTHERS)
            self.assertTrue(self.engine.platform_events.notice_due())

        self._while_sending("A", act, arrives=True)
        self._later()
        self.assertEqual(self._names(OPEN), [["A"], ["B", "C"]])

    def test_joined_an_event_whose_notice_named_only_disabled_ones(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self._common_down(delivered=False, targets=(A, B, C))
                self._use(A, B, C, D, *OTHERS)
                self._fail(False)
                self.clock.now += 65

                def act() -> None:
                    self.engine.process(D, {"status": "unknown", "error_kind": "dns_fail", "check_time": "x"})
                    self._use(D, *OTHERS)
                    self.engine.set_platform_dispatch(lambda: True)
                    self._after = self.engine.platform_events.claim_notice
                    self.engine.platform_events.claim_notice = lambda **_k: None  # the app ends before the next one

                self._while_sending("A", act, arrives=True)
                self.engine.platform_events.claim_notice = self._after
                if restart:
                    self._reload(D, *OTHERS)
                self._down(D)
                self._later()
                self.assertEqual(self._names(OPEN)[-1:], [["D"]])
                self.assertEqual(self._open_rows(), [COMMON])

    def test_changes_and_notices_at_once(self) -> None:
        self._common_down(delivered=False)
        self._fail(False)
        stop = threading.Event()

        def toggle() -> None:
            while not stop.is_set():
                self._use(OFF, B, C, D, *OTHERS)
                self._use(A, B, C, D, *OTHERS)

        toggler = self._in_thread(toggle)
        for n in range(150):
            for target in (A, B, C, D):
                self.engine.process(target, {"status": "up" if n % 7 > 3 else "unknown", "check_time": "x",
                                             "error_kind": None if n % 7 > 3 else "dns_fail"})
            self.engine.tick_platform_events()
            self.clock.now += 40
        stop.set()
        self._done(toggler)
        self._use(OFF, B, C, D, *OTHERS)
        sent = len(self.channel.arrived)
        for _ in range(5):
            self._at(self.clock.now - 1000 + 60, *[(t, "ok") for t in (B, C, D)])
        self._later(300)
        for text in self.channel.arrived[sent:]:
            self.assertNotIn("A", re.findall(r"\w+", text))
        self.assertEqual((self._rules(), self._open_rows()), ([], []))
        self.assertNotIn(MonitorDatabase.target_key(A), self.engine.platform_events._told.entries)


if __name__ == "__main__":
    unittest.main()
