"""R2.2: one strategy for single, global and common events - one open notification per fault.

A narrower event whose fault turns out to be a common cause is merged into it: the
common event takes over its first occurrence and its delivery. "The same fault" means the
same error kind and protocol, and that the checks that joined were not seen working (or
failing differently) more than 120 s after the fault began.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from datetime import datetime, timedelta
from typing import Any

from app.core.platform_events import WINDOW_SECONDS
from app.utils.database import MonitorDatabase
from tests.test_v42_platform_events import SETTINGS, _res, _target
from tests.test_v42_platform_tick import WEB, A, B, C, _Timeline

D = _target("D")
P1, P2 = (_target(f"P{i}", "ping", f"10.0.0.{i}") for i in (1, 2))
COMMON = "common:dns_fail:http"


def _single(target: dict[str, Any]) -> str:
    return f"unknown:{MonitorDatabase.target_key(target)}"


class _Merge(_Timeline):
    def _use(self, *targets: dict[str, Any], **settings: int) -> None:
        self.targets = list(targets)
        self.engine.settings = {**SETTINGS, **settings}
        self.engine.update_targets_topology(self.targets)

    def _at(self, at: float, *results: tuple[dict[str, Any], str]) -> None:
        self.clock.now = 1000.0 + at
        for target, kind in results:
            self.engine.process(target, _res(kind))
        self.engine.tick_platform_events()

    def _single_first(self) -> None:
        for t in (0, 10, 20, 30, 40):
            self._at(t, (A, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))


class SingleThenCommonTests(_Merge):
    def test_common_takes_over_the_single_and_its_notification(self) -> None:
        self._single_first()
        opened_at = "2026-12-01T00:00:00"  # not the second in which the test runs
        self.engine.platform_events._open[_single(A)].opened_at = opened_at
        self._at(45, (B, "dns_fail"))
        self._at(46, (C, "dns_fail"))
        self.assertEqual(self._rules(), [COMMON])
        self._run(1000, {t: [(x, "dns_fail") for x in WEB] for t in range(60, 1000, 30)})
        self.assertEqual((len(self._opens()), self._closes(), self.notifier.attempts), (1, [], 1))
        common, single = self.db.list_platform_events()
        self.assertEqual((common["rule_key"], common["affected"], common["open_notified"], common["opened_at"]),
                         (COMMON, ["A", "B", "C"], True, opened_at))
        self.assertEqual((common["closed_at"], common["merged_from"]), (None, [_single(A)]))
        self.assertIn(COMMON, single["note"])
        self.assertIsNotNone(single["closed_at"])
        self._at(1010, *[(x, "ok") for x in WEB])
        self.assertEqual((self._rules(), len(self._closes()), len(self._opens())), ([], 1, 1))
        self.assertIn("A、B、C", self._closes()[0])
        self.assertNotIn("未能送达", self._closes()[0])
        self.assertEqual(self.db.list_platform_events()[0]["merged_from"], [_single(A)])

    def test_check_outside_the_window_is_merged_as_well(self) -> None:
        self._use(*WEB, D)
        self._single_first()  # A does not report again until the others have formed the event
        self._at(200, (B, "dns_fail"), (C, "dns_fail"), (D, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))
        self.assertEqual(self.engine.platform_events.open_events()[0].affected, ("A", "B", "C", "D"))

    def test_window_boundary(self) -> None:
        # B and C were last seen working ``gap`` seconds after A began to fail.
        for gap, opens in ((WINDOW_SECONDS - 1, 1), (WINDOW_SECONDS, 1), (WINDOW_SECONDS + 1, 2)):
            with self.subTest(gap=gap):
                self._start()
                self._single_first()
                self._at(gap, (B, "ok"), (C, "ok"), (A, "dns_fail"))
                self._at(gap + 5, (B, "dns_fail"), (C, "dns_fail"))
                self.assertEqual((self._rules(), len(self._opens())), ([COMMON], opens))
                self.assertEqual(self._closes(), [])
                self._at(gap + 10, *[(x, "ok") for x in WEB])
                self.assertEqual(self._rules(), [])

    def test_a_new_outage_is_not_hidden_behind_an_old_single_failure(self) -> None:
        self._use(*WEB, P1, P2)
        working = [(B, "ok"), (C, "ok"), (P1, "ok"), (P2, "ok")]
        for t in range(0, 7200, 60):  # only A's own name is broken, for two hours
            self._at(t, (A, "dns_fail"), *working)
        self.assertEqual(len(self._opens()), 1)
        self._at(7200, (A, "dns_fail"), (B, "dns_fail"), (C, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 2))
        self.assertIn("3 个 HTTP 检查项受影响", self._opens()[1])

    def test_mixed_fast_and_slow_intervals(self) -> None:
        # A every 10 s, B and C every 300 s; the resolver breaks right after they reported.
        self._at(0, (A, "ok"), (B, "ok"), (C, "ok"))
        results: dict[float, list] = {t: [(A, "dns_fail")] for t in range(10, 1200, 10)}
        for t in (300, 600, 900):
            results[t] = [(A, "dns_fail"), (B, "dns_fail"), (C, "dns_fail")]
        self._run(1000, results)
        self.assertEqual((self._rules(), len(self._opens()), self._closes()), ([COMMON], 1, []))
        self._at(1200, *[(x, "ok") for x in WEB])
        self.assertEqual(len(self._closes()), 1)

    def test_second_single_of_the_same_fault_waits_for_the_common_cause(self) -> None:
        for t in range(0, 50, 10):
            self._at(t, (A, "dns_fail"))
        for t in range(50, 100, 10):
            self._at(t, (A, "dns_fail"), (B, "dns_fail"))
        self.assertEqual(len(self._opens()), 1)  # B's fifth failure: C may still turn up
        self._at(105, (C, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))

    def test_that_wait_is_bounded(self) -> None:
        for t in range(0, 50, 10):
            self._at(t, (A, "dns_fail"))
        self._run(400, {t: [(A, "dns_fail"), (B, "dns_fail")] for t in range(50, 400, 10)})
        self.assertEqual(self._rules(), [_single(A), _single(B)])
        self.assertLessEqual(self.sent_at[1], 90 + WINDOW_SECONDS)


class GlobalTests(_Merge):
    def _global_first(self) -> None:
        self._use(*WEB, P1, P2, unknown_escalate_cycles=60)
        self._at(0, (A, "dns_fail"), (P1, "ok"), (P2, "ok"))
        self._run(130, {t: [(A, "dns_fail")] for t in range(10, 130, 10)})
        self.assertEqual((self._rules(), len(self._opens())), (["unknown:global"], 1))

    def test_common_takes_over_the_global(self) -> None:
        self._global_first()
        self._at(150, (B, "dns_fail"))
        self._at(151, (C, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens()), self._closes()), ([COMMON], 1, []))
        self.assertEqual(self.db.list_platform_events()[0]["merged_from"], ["unknown:global"])
        self._at(200, *[(x, "ok") for x in WEB])
        self.assertEqual((self._rules(), len(self._closes()), len(self._opens())), ([], 1, 1))

    def test_single_is_not_repeated_by_the_global_nor_the_global_by_a_single(self) -> None:
        self._run(600, {t: [(A, "dns_fail")] for t in range(5, 600, 10)})  # A alone is 33 %
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))
        self._at(605, (A, "ok"))
        self._start()
        self._use(*WEB, P1, P2, unknown_escalate_cycles=20)
        self._run(600, {t: [(A, "dns_fail"), (P1, "ok"), (P2, "ok")] for t in range(5, 600, 10)})
        self.assertEqual((self._rules(), len(self._opens())), (["unknown:global"], 1))

    def test_independent_failure_next_to_a_global_is_still_reported(self) -> None:
        self._global_first()
        self._run(1200, {t: [(A, "dns_fail"), (P1, "permission")] for t in range(140, 1200, 10)})
        self.assertIn(_single(P1), self._rules())
        self.assertEqual(len(self._opens()), 2)

    def test_global_with_other_causes_stays_open(self) -> None:
        self._use(*WEB, P1, P2, unknown_escalate_cycles=60, unknown_escalate_percent=40)
        for t in (0, 10):
            self._at(t, (A, "dns_fail"), (B, "ok"), (C, "ok"), (P1, "permission"), (P2, "ok"))
        self.assertEqual(self._rules(), ["unknown:global"])
        self._at(20, (A, "dns_fail"), (B, "dns_fail"), (C, "dns_fail"), (P1, "permission"))
        self.assertEqual(self._rules(), ["unknown:global", COMMON])  # P1 is not a DNS problem
        self.assertEqual(self._closes(), [])
        self._at(30, *[(x, "ok") for x in WEB], (P1, "permission"))
        self.assertEqual(len([m for m in self._closes() if "域名解析失败" in m]), 1)

    def test_recovery_message_names_what_is_still_unknown(self) -> None:
        self._use(*WEB, P1, P2, unknown_escalate_percent=40)
        for t in (0, 10):
            self._at(t, (A, "permission"), (P1, "permission"), (B, "ok"), (C, "ok"), (P2, "ok"))
        self._at(20, (A, "ok"), (P1, "permission"))
        self.assertEqual(self._rules(), [])
        self.assertIn("仍无法采集**：P1", self._closes()[0])


class CommonFirstTests(_Merge):
    def _common(self, at: float = 0) -> None:
        self._at(at, *[(x, "dns_fail") for x in WEB])
        self.assertEqual(self._rules(), [COMMON])

    def test_nothing_else_opens_while_it_lasts(self) -> None:
        self._use(*WEB, D, P1)
        self._common()
        self._run(900, {t: [(x, "dns_fail") for x in (*WEB, D)] + [(P1, "ok")] for t in range(10, 900, 10)})
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))

    def test_partial_recovery_and_relapse_then_full_recovery(self) -> None:
        self._common()
        self._at(30, (A, "ok"), (B, "dns_fail"), (C, "dns_fail"))
        self._run(300, {t: [(x, "dns_fail") for x in WEB] for t in range(60, 300, 10)})
        self.assertEqual((self._rules(), len(self._opens()), self._closes()), ([COMMON], 1, []))
        self._at(310, *[(x, "ok") for x in WEB])
        self.assertEqual((self._rules(), len(self._closes())), ([], 1))

    def test_two_independent_outages_are_two_events(self) -> None:
        self._common()
        self._at(60, *[(x, "ok") for x in WEB])
        self._common(at=90)
        self._at(120, *[(x, "ok") for x in WEB])
        self.assertEqual((len(self._opens()), len(self._closes())), (2, 2))

    def test_leaving_for_another_error_is_judged_afresh(self) -> None:
        self._use(*WEB, P1, P2, _target("P3", "ping", "10.0.0.3"))  # one of six is below 20 %
        self._common()
        self._run(100, {t: [(x, "dns_fail") for x in WEB] for t in range(10, 100, 10)})
        self._at(110, (A, "permission"), (B, "dns_fail"), (C, "dns_fail"))
        self.assertEqual(self._rules(), [COMMON])  # one odd result is not five in a row
        for t in range(120, 160, 10):
            self._at(t, (A, "permission"), (B, "dns_fail"), (C, "dns_fail"))
        self.assertEqual(self._rules(), [COMMON, _single(A)])  # but it is no DNS failure either
        self.assertEqual(len(self._opens()), 2)

    def test_protocols_and_kinds_stay_apart(self) -> None:
        tcp = [_target(f"T{i}", "tcp", f"t{i}.example.com:22") for i in range(3)]
        self._use(*WEB, *tcp)
        for t in (0, 10, 20, 30, 40):
            self._at(t, (A, "permission"))
        self._at(50, *[(x, "dns_fail") for x in (*WEB, *tcp)])
        self.assertEqual(self._rules(), [_single(A), COMMON, "common:dns_fail:tcp"])
        self.assertEqual(len(self._opens()), 3)  # A's permission problem is not the DNS outage

    def test_device_fault_during_the_outage_alerts(self) -> None:
        self._use(*WEB, P1)
        self._single_first()
        self._at(45, (B, "dns_fail"), (C, "dns_fail"))
        self.assertEqual([self.engine.process(P1, _res("timeout")) for _ in range(3)], [None, None, "alert"])
        self.assertEqual(self._rules(), [COMMON])


class LingeringEventTests(_Merge):
    """One check keeps an old common event open; what happens later must not hide behind it."""

    P3 = _target("P3", "ping", "10.0.0.3")  # one of six is below the global rule's 20 %

    def _linger(self, *others: dict[str, Any]) -> list[dict[str, Any]]:
        self._use(*WEB, *others, P1, P2, self.P3)
        self._at(0, *[(x, "dns_fail") for x in WEB], *[(x, "ok") for x in others])
        self._run(7200, {t: [(A, "dns_fail"), *[(x, "ok") for x in (B, C, *others)]] for t in range(300, 7200, 60)},
                  step=60)
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))
        return [*WEB, *others]

    def test_a_wider_outage_later_is_notified_once(self) -> None:
        checks = self._linger(*[_target(f"E{i}") for i in range(9)])
        self._run(12000, {t: [(x, "dns_fail") for x in checks] for t in range(7260, 12000, 60)}, step=60)
        self.assertEqual((self._rules(), len(self._opens()), self._closes()), ([COMMON], 2, []))
        self.assertEqual(len(self.engine.platform_events.open_events()[0].affected), 12)
        self.assertEqual(len(self.db.list_platform_events(open_only=True)), 1)
        self._start(at=12000)
        self._use(*checks)
        self._run(12600, {t: [(x, "dns_fail") for x in checks] for t in range(12060, 12600, 60)}, step=60)
        self.assertEqual(self.notifier.messages, [])
        self._at(12700, *[(x, "ok") for x in checks])
        self.assertEqual((self._rules(), len(self._closes())), ([], 1))

    def test_former_members_failing_again_much_later_count_as_new(self) -> None:
        self._linger()
        self._at(7300, (B, "dns_fail"))
        self._run(7700, {t: [(A, "dns_fail"), (B, "dns_fail"), (C, "ok")] for t in range(7360, 7700, 60)}, step=60)
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON, _single(B)], 2))

    def test_restart_does_not_forget_who_had_left(self) -> None:
        self._linger()
        self._at(7300, (B, "dns_fail"))
        self._start(at=7310)
        self._use(*WEB, P1, P2, self.P3)
        self._run(7800, {t: [(A, "dns_fail"), (B, "dns_fail"), (C, "ok")] for t in range(7360, 7800, 60)}, step=60)
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON, _single(B)], 1))

    def test_flapping_members_are_not_announced_again(self) -> None:
        self._at(0, *[(x, "dns_fail") for x in WEB])
        self._run(7200, {t: [(x, "ok" if (t // 60 + i) % 4 == 0 else "dns_fail") for i, x in enumerate(WEB)]
                         for t in range(60, 7200, 60)}, step=60)
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))

    def test_an_abandoned_wait_does_not_shorten_the_next_one(self) -> None:
        for t in range(0, 50, 10):
            self._at(t, (A, "dns_fail"))
        for t in range(50, 100, 10):
            self._at(t, (A, "dns_fail"), (B, "dns_fail"))
        self.assertIn(_single(B), self.engine.platform_events._waiting)
        self._at(100, (B, "ok"))
        self.assertNotIn(_single(B), self.engine.platform_events._waiting)

    def test_disabling_the_check_is_not_a_recovery(self) -> None:
        self._use(*WEB, P1, P2, self.P3)
        for t in range(0, 60, 10):
            self._at(t, (A, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([_single(A)], 1))
        self._use(B, C, P1, P2, self.P3)
        self._run(120)
        self.assertEqual((self._rules(), self._closes()), ([], []))
        self.assertIn("已停用或移除", self.db.list_platform_events()[0]["note"])

    def test_title_follows_a_change_of_the_error(self) -> None:
        self._use(*WEB, P1, P2, self.P3)
        for t in range(0, 60, 10):
            self._at(t, (A, "dns_fail"))
        self._at(60, (A, "permission"))
        title = self.db.list_platform_events(open_only=True)[0]["title"]
        self.assertNotIn("域名解析失败", title)
        self.assertIn(self.engine.platform_events.open_events()[0].title, title)
        self.assertEqual(len(self._opens()), 1)


class DeliveryTests(_Merge):
    def test_undelivered_single_becomes_one_delivered_common(self) -> None:
        self.notifier.fail = True
        for t in (0, 10, 20, 30, 40):
            self._at(t, (A, "dns_fail"))
        self.notifier.fail = False
        self._at(45, (B, "dns_fail"), (C, "dns_fail"))
        self._run(400)
        self.assertEqual(self.sent_at, [45])
        self.assertIn("3 个 HTTP 检查项受影响", self._opens()[0])
        self.assertTrue(self.db.list_platform_events()[0]["open_notified"])

    def _merge_while_sending(self, succeeds: bool) -> None:
        entered, leave, attempts = threading.Event(), threading.Event(), []
        send = self.notifier.send_markdown

        def slow(content: str) -> bool:
            attempts.append(content)
            if len(attempts) > 1:
                return send(content)
            entered.set()
            leave.wait(10)
            return send(content) if succeeds else False

        self.notifier.send_markdown = slow
        worker = threading.Thread(target=lambda: [self.engine.process(A, _res("dns_fail")) for _ in range(5)])
        worker.start()
        self.assertTrue(entered.wait(5))
        self._at(5, (B, "dns_fail"), (C, "dns_fail"))
        self.assertEqual((self._rules(), len(attempts)), ([COMMON], 1))
        leave.set()
        worker.join(5)

    def test_merge_while_the_single_is_being_sent(self) -> None:
        self._merge_while_sending(succeeds=True)
        self._run(300)
        self.assertEqual(len(self._opens()), 1)
        self.assertEqual([r["open_notified"] for r in self.db.list_platform_events()], [True, True])

    def test_merge_while_a_failing_send_is_under_way(self) -> None:
        self._merge_while_sending(succeeds=False)
        self._run(300)
        self.assertEqual(len(self._opens()), 1)
        self.assertIn("3 个 HTTP 检查项受影响", self._opens()[0])

    def test_restart_between_the_single_and_the_common(self) -> None:
        self._single_first()
        self._start(at=42)
        self._at(45, (A, "dns_fail"), (B, "dns_fail"))
        self._at(46, (C, "dns_fail"))
        self._run(300)
        self.assertEqual((self._rules(), self.notifier.messages), ([COMMON], []))
        self.assertEqual(self.db.list_platform_events()[0]["merged_from"], [_single(A)])

    def test_restart_long_after_the_single_opened(self) -> None:
        self._single_first()
        con = sqlite3.connect(self.db.db_path)
        long_ago = (datetime.now() - timedelta(hours=10)).isoformat(timespec="seconds")
        detail = json.loads(con.execute("SELECT detail_json FROM platform_events").fetchone()[0])
        con.execute("UPDATE platform_events SET opened_at = ?, detail_json = ?",
                    (long_ago, json.dumps({**detail, "since": long_ago})))
        con.commit()
        con.close()
        self._start(at=42)
        self._at(45, (A, "dns_fail"), (B, "dns_fail"), (C, "dns_fail"))
        self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))  # not known to be the same fault

    def test_restart_after_the_merge(self) -> None:
        self._single_first()
        self._at(45, (B, "dns_fail"), (C, "dns_fail"))
        self._start(at=60)
        self._run(400, {t: [(x, "dns_fail") for x in WEB] for t in range(70, 400, 30)})
        self.assertEqual((self._rules(), self.notifier.messages), ([COMMON], []))
        self._at(410, *[(x, "ok") for x in WEB])
        self.assertEqual((self._rules(), len(self._closes()), self._opens()), ([], 1, []))
        self.assertTrue(all(r["closed_at"] for r in self.db.list_platform_events()))

    def test_merge_is_one_transaction(self) -> None:
        for step in ("UPDATE OF closed_at", "INSERT"):
            with self.subTest(step=step):
                self._start()
                self._single_first()
                con = sqlite3.connect(self.db.db_path)
                con.execute(f"CREATE TRIGGER cut BEFORE {step} ON platform_events "
                            "BEGIN SELECT RAISE(ABORT, 'cut'); END")
                con.commit()
                self._at(45, (B, "dns_fail"), (C, "dns_fail"))
                self.assertEqual([r["rule_key"] for r in self.db.list_platform_events(open_only=True)], [_single(A)])
                con.execute("DROP TRIGGER cut")
                con.commit()
                con.close()
                self.engine.tick_platform_events()
                rows = self.db.list_platform_events(open_only=True)
                self.assertEqual([(r["rule_key"], r["open_notified"]) for r in rows], [(COMMON, True)])
                self.assertEqual(len(self._opens()), 1)
                self._at(60, *[(x, "ok") for x in WEB])
                self.assertEqual(self.db.list_platform_events(open_only=True), [])

    def test_a_check_that_joins_is_stored(self) -> None:
        self._use(*WEB, D)
        self._at(0, *[(x, "dns_fail") for x in WEB])
        self._at(20, (D, "dns_fail"))
        row = self.db.list_platform_events(open_only=True)[0]
        self.assertEqual((row["rule_key"], sorted(row["affected"])), (COMMON, ["A", "B", "C", "D"]))

    def test_single_joins_an_open_common_event_silently(self) -> None:
        self._use(*WEB, D, P1, P2)
        self._single_first()
        self._at(42, (A, "permission"))  # not part of the common cause when that forms
        self._at(45, *[(x, "dns_fail") for x in (B, C, D)])
        self.assertEqual(set(self._rules()), {COMMON, _single(A)})
        self._at(50, (A, "dns_fail"))
        self.assertEqual((self._rules(), self._closes()), ([COMMON], []))
        row = self.db.list_platform_events(open_only=True)[0]
        self.assertEqual((row["merged_from"], sorted(row["affected"])), ([_single(A)], ["A", "B", "C", "D"]))

    def test_many_threads_never_send_twice(self) -> None:
        for _ in range(10):
            self._start()
            for row in self.db.list_platform_events(open_only=True):
                self.fail(row)
            barrier = threading.Barrier(4)

            def work(target: dict[str, Any] | None, gate: threading.Barrier = barrier) -> None:
                gate.wait()
                for _ in range(8):
                    if target is None:
                        self.engine.tick_platform_events()
                    else:
                        self.engine.process(target, _res("dns_fail"))

            threads = [threading.Thread(target=work, args=(t,)) for t in (*WEB, None)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertEqual((self._rules(), len(self._opens())), ([COMMON], 1))
            opened = self.db.list_platform_events(open_only=True)
            self.assertEqual([(r["rule_key"], r["open_notified"]) for r in opened], [(COMMON, True)])
            for target in WEB:
                self.engine.process(target, _res("ok"))


if __name__ == "__main__":
    unittest.main()
