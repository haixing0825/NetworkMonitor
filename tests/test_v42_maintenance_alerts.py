"""The webhook and the local alarm follow one decision about maintenance (V4.2 R3.1, R3.2).

Real scheduler check path, alert engine, runtime and database; only the checker, the channel and the
clock of the windows are controlled."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from app.core.desktop_alert import DesktopAlertPolicy
from app.core.maintenance import is_target_muted, target_ref, to_utc_text
from app.core.maintenance_keeper import MaintenanceKeeper
from tests.test_v42_platform_events import _res
from tests.test_v42_stale_results import ALERT, RECOVERY, A, B, _Live

T0 = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
FOLLOW_UP = "维护已结束，设备仍未恢复"
KEY_A, KEY_B = target_ref(A), target_ref(B)


class MaintenanceLive(_Live):
    """Minutes count from T0. A cycle and the grace period are both 90 seconds or less."""

    def setUp(self) -> None:
        super().setUp()
        self.now = T0
        self.keeper = MaintenanceKeeper(self.db, logging.getLogger("test"), now=lambda: self.now)
        self.engine.maintenance = self.runtime.maintenance = self.keeper
        self._windows()

    def _windows(self, *spans: tuple[float, float], **more: Any) -> None:
        windows = [{"id": f"w{n}", "scope": "global", "ref": "", "repeat": "once",
                    "start_utc": to_utc_text(T0 + timedelta(minutes=start)), "end_utc": to_utc_text(T0 + timedelta(minutes=end)),
                    **more} for n, (start, end) in enumerate(spans)]
        self.runtime.update_settings({**self.runtime.get_state_snapshot()["settings"], "maintenance_windows": windows})

    def _set(self, **settings: Any) -> None:
        self.runtime.update_settings({**self.runtime.get_state_snapshot()["settings"], **settings})

    def _to(self, minute: float) -> None:
        self.now = T0 + timedelta(minutes=minute)
        self.keeper.tick()

    def _at(self, minute: float, kind: str, target: dict[str, Any] = A) -> None:
        self._to(minute)
        self._check(kind, target)

    def _counts(self) -> tuple[int, int, int]:
        """webhook messages, local alarms, tray messages"""
        return len(self.channel.sent), self.beep.call_count, self.tray.notify.call_count


class MaintenanceAlertTests(MaintenanceLive):
    def test_nothing_is_sent_in_maintenance(self) -> None:
        self._windows((0, 60))
        for minute in range(0, 60, 5):
            self._at(minute, "timeout")
            self._at(minute, "timeout", B)
        self.assertEqual(self._counts(), (0, 0, 0))
        self.assertEqual(self._rows(), 12)  # checked and stored all the same

    def test_no_warning_and_no_correlation(self) -> None:
        self._set(slow_warning_threshold_ms=1, slow_warning_consecutive=1, correlation_alert_threshold=2)
        self._windows((0, 60))
        slow = {**_res("ok"), "latency": 500.0}
        self._to(5)
        self.assertIsNone(self.engine.process(A, slow))
        for _ in range(5):
            for target in (A, B):
                self.engine.process(target, _res("timeout"))
        self.assertEqual(self.channel.sent, [])
        self._to(70)
        self.assertEqual(self.engine.process(A, slow), "warning")

    def test_recovered_in_grace_sends_nothing(self) -> None:
        self._windows((0, 60))
        for minute, kind in ((1, "timeout"), (30, "timeout"), (60, "timeout"), (61, "timeout"), (61.4, "ok"), (62, "ok"), (70, "ok")):
            self._at(minute, kind)
        self.assertEqual(self._counts(), (0, 0, 0))
        self._to(80)
        self._assert_live()

    def test_still_down_sends_exactly_one(self) -> None:
        self._set(cooldown_minutes=60)
        self._windows((0, 60))
        for minute in (1, 60, 61, 61.5, 62, 63, 64, 65):
            self._at(minute, "timeout")
        self.assertEqual((self._told(FOLLOW_UP), len(self.channel.sent), self.beep.call_count), (1, 1, 1))
        self.assertIn(KEY_A, self.runtime.get_state_snapshot()["active_alerts"])
        self._at(66, "ok")
        self.assertEqual((self._told(RECOVERY), self.runtime.get_state_snapshot()["active_alerts"]), (1, {}))
        self.assertEqual(self.db.load_maintenance_follow_ups(), {KEY_B: mock.ANY})  # B was not checked at all

    def test_an_old_failure_is_not_enough(self) -> None:
        self._windows((0, 60))
        self._at(59, "timeout")
        self._to(60)
        self._to(75)  # nothing new has been collected
        self.assertEqual(self._counts(), (0, 0, 0))

    def test_failed_delivery_is_tried_again(self) -> None:
        self._windows((0, 60))
        self._at(1, "timeout")
        self._to(60)
        with mock.patch.object(self.channel, "send_markdown", return_value=False):
            self._at(62, "timeout")
            self._at(63, "timeout")
        self.assertEqual(self.beep.call_count, 1)  # the local alarm does not wait for the network
        self.assertIn(KEY_A, self.db.load_maintenance_follow_ups())
        self._at(64, "timeout")
        self._to(64.1)
        self.assertEqual((self._told(FOLLOW_UP), self.beep.call_count), (1, 1))
        self.assertNotIn(KEY_A, self.db.load_maintenance_follow_ups())

    def test_reported_before_the_window_recovers_after_it(self) -> None:
        self._to(0)
        self._windows((10, 60))
        self._down(3)
        self.assertEqual((self._told(ALERT), self.beep.call_count), (1, 1))
        self._at(20, "timeout")
        self._at(30, "ok")
        self.assertEqual(len(self.channel.sent), 1)
        self.assertEqual(self.runtime.get_state_snapshot()["active_alerts"], {})  # quietly
        self.assertEqual(self.tray.notify.call_count, 1)
        self._at(60, "ok")
        self._at(62, "ok")
        self.assertEqual((self._told(RECOVERY), len(self.channel.sent)), (1, 2))

    def test_follow_up_waits_while_the_parent_is_down(self) -> None:
        child = {**B, "parent": "A"}
        self.runtime.update_targets([dict(A), child])
        self._windows((0, 60))
        for target in (A, child):
            self._at(30, "timeout", target)
        self._to(60)
        for minute in (62, 63, 64):
            for target in (A, child):
                self._at(minute, "timeout", target)
        self.assertEqual(["：A\n" in text for text in self.channel.sent if FOLLOW_UP in text], [True])
        self._at(65, "ok")
        self._at(65, "timeout", child)
        self.assertEqual(["：B\n" in text for text in self.channel.sent if FOLLOW_UP in text], [False, True])

    def test_unknown_keeps_waiting(self) -> None:
        self._windows((0, 60))
        self._at(1, "timeout")
        self._to(60)
        for minute in (62, 63, 64):
            self._at(minute, "dns_fail")
        self.assertEqual(self._told(FOLLOW_UP), 0)
        self._at(65, "timeout")
        self.assertEqual(self._told(FOLLOW_UP), 1)

    def test_flapping_after_the_window_uses_the_threshold(self) -> None:
        self._windows((0, 60))
        for minute, kind in ((1, "timeout"), (60, "ok"), (62, "timeout"), (63, "timeout")):
            self._at(minute, kind)
        self.assertEqual(self._counts(), (0, 0, 0))
        self._at(64, "timeout")
        self.assertEqual((self._told(ALERT), self._told(FOLLOW_UP), self.beep.call_count), (1, 0, 1))

    def test_a_window_set_while_it_was_checked(self) -> None:
        self._to(5)
        self._down(2)
        end = self._begin("timeout")
        self._windows((0, 60))
        end()
        self.assertEqual(self._counts(), (0, 0, 0))

    def _six(self, **settings: Any) -> list[dict[str, Any]]:
        """Six targets that are still down at the end of a window."""
        six = [{**A, "name": f"设备{n}", "address": f"http://10.0.1.{n}/"} for n in range(6)]
        self._set(correlation_alert_threshold=3, cooldown_minutes=60, **settings)
        self.runtime.update_targets(six)
        self.clock = 0.0
        self.engine._clock = lambda: self.clock
        self._windows((0, 60))
        self._to(1)
        self._to(60)
        for target in six:
            self._at(62, "timeout", target)
        return six

    def _pass(self, seconds: float) -> None:
        self.clock += seconds
        self.engine.tick_platform_events()

    def _waiting(self) -> int:
        self.keeper.tick()
        return len(self.db.load_maintenance_follow_ups())

    def test_many_follow_ups_are_told_together_and_name_everyone(self) -> None:
        six = self._six()
        self.assertEqual((len(self.channel.sent), self._waiting()), (2, 4))  # the first ones on their own
        self._pass(1)
        self.assertEqual(len(self.channel.sent), 2)  # more may follow
        self._pass(5)
        self.assertEqual((len(self.channel.sent), self._waiting()), (3, 0))
        for target in six:
            self.assertEqual(self._told(target["name"]), 1, self.channel.sent)
        self.assertEqual((self._told("维护已结束"), self._told("关联告警")), (3, 0))
        for target in six:  # known now: the cooldown applies, and the recovery is told
            self._at(63, "timeout", target)
        self._pass(30)
        self.assertEqual(len(self.channel.sent), 3)
        for target in six:
            self._at(64, "ok", target)
        self.assertEqual(self._told(RECOVERY), 6)

    def test_many_follow_ups_not_delivered(self) -> None:
        six = self._six()
        with mock.patch.object(self.channel, "send_markdown", return_value=False):
            self._pass(5)
        self.assertEqual(self._waiting(), 4)
        for target in six:
            self._at(63, "timeout", target)
        self._pass(5)
        self.assertEqual((len(self.channel.sent), self._waiting()), (3, 0))

    def test_what_changes_before_many_are_told(self) -> None:
        six = self._six()
        self._at(62.1, "ok", six[2])
        self.runtime.update_targets([*six[:3], {**six[3], "alert_enabled": False}, *six[4:]])
        self._windows((0, 60), (62, 70), scope="target", ref=target_ref(six[4]))
        self._pass(5)
        self.assertEqual([self._told(target["name"]) for target in six], [1, 1, 0, 0, 0, 1])

    def test_paused_before_many_are_told(self) -> None:
        self._six()
        self.engine.tick_platform_events(evaluate=False)
        self._pass(60)
        self.assertEqual((len(self.channel.sent), self._waiting()), (2, 4))

    def test_more_names_than_fit_into_one_message(self) -> None:
        many = [{**A, "name": f"很长的设备名称-{n:03d}-" + "楼" * 20, "address": f"http://10.0.2.{n}/"} for n in range(100)]
        self._set(correlation_alert_threshold=3)
        self.runtime.update_targets(many)
        self.engine._clock = lambda: 0.0
        self._windows((0, 60))
        for minute in (1, 60, 62):
            self._to(minute)
        for target in many:
            self.engine.process(target, _res("timeout"))
        self.engine._clock = lambda: 5.0
        self.engine.tick_platform_events()
        self.assertEqual({self._told(target["name"]) for target in many}, {1})
        self.assertLess(max(len(str(text).encode()) for text in self.channel.sent), 4096)

    def test_restart_with_a_parent_that_is_still_down(self) -> None:
        child = {**B, "parent": A["name"]}
        self.runtime.update_targets([dict(A), child])
        self._windows((0, 60))
        for minute in (1, 60, 62):
            self._at(minute, "timeout")
            self._at(minute, "timeout", child)
        self.assertEqual((self._told(FOLLOW_UP), self._waiting()), (1, 1))
        self.keeper = MaintenanceKeeper(self.db, logging.getLogger("test"), now=lambda: self.now)
        self.engine.maintenance = self.runtime.maintenance = self.keeper
        self.engine._latest_status_by_name.clear()
        self.runtime.update_settings(self.runtime.get_state_snapshot()["settings"])
        for minute in (90, 92):
            self._at(minute, "timeout", child)  # its result comes first
            self._at(minute, "timeout")
        self.assertEqual((self._told(FOLLOW_UP), self._waiting()), (1, 1))

    def test_damaged_grace_period(self) -> None:
        for raw, grace in (("abc", 90), ("90.5", 90), ([1], 90), (float("inf"), 90), (None, 90), ("", 90), (-5, 0), (1e9, 3600), (0, 0)):
            with self.subTest(raw=raw):
                self._set(maintenance_grace_seconds=raw)
                self.assertEqual(self.keeper._grace_seconds, grace)

    def test_alerts_switched_off_for_the_target(self) -> None:
        self.runtime.update_targets([{**A, "alert_enabled": False}, dict(B)])
        self._windows((0, 60))
        self._at(1, "timeout", {**A, "alert_enabled": False})
        self._at(60, "timeout", {**A, "alert_enabled": False})
        self._at(62, "timeout", {**A, "alert_enabled": False})
        self.assertEqual(self._counts(), (0, 0, 0))


class LegacyMuteTests(_Live):
    def test_time_zone_of_the_old_value(self) -> None:
        for text, now, muted in (("2026-12-23T23:00:00+08:00", T0 - timedelta(minutes=1), True),
                                 ("2026-12-23T23:00:00+08:00", T0, False),
                                 (T0.astimezone().replace(tzinfo=None).isoformat(), T0 - timedelta(minutes=1), True),
                                 ("9999-12-31T00:00:00", T0, True), ("soon", T0, False), ("", T0, False)):
            self.assertEqual(is_target_muted({"muted_until": text}, now), muted, text)

    def test_policy_reports_a_quiet_end(self) -> None:
        policy = DesktopAlertPolicy({"failure_threshold": 1})
        self.assertEqual(policy.process(A, {"status": "down"}), "alert")
        self.assertEqual(policy.process({**A, "muted_until": "2099-01-01T00:00:00"}, {"status": "up"}), "cleared")
        self.assertIsNone(policy.process(A, {"status": "up"}))
