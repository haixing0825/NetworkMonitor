"""R2.1 + R2.2: persistent, widespread and common-cause unknowns become platform events."""
from __future__ import annotations

import logging
import queue
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.alert import AlertEngine
from app.core.platform_events import PlatformEvent, PlatformEventEngine
from app.core.result_kinds import make_result
from app.core.runtime import MonitorRuntime
from app.utils.config import DEFAULT_SETTINGS, ConfigManager
from app.utils.database import MonitorDatabase

SETTINGS = {
    "failure_threshold": 3, "cooldown_minutes": 0, "send_recovery_notification": True,
    "unknown_escalate_cycles": 5, "unknown_escalate_percent": 20, "aggregate_min_checks": 3,
}

_LOG = logging.getLogger("test_v42_platform_events")
_LOG.addHandler(logging.NullHandler())
_LOG.propagate = False


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Recorder:
    """Records delivered messages; while ``fail`` is set every send fails (and is only counted)."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.attempts = 0
        self.fail = False

    def send_markdown(self, content: str) -> bool:
        self.attempts += 1
        if self.fail:
            return False
        self.messages.append(content)
        return True


def _target(name: str, check_type: str = "http", address: str = "") -> dict[str, Any]:
    address = address or (f"https://{name.lower()}.example.com" if check_type == "http" else "10.0.0.9")
    return {"name": name, "address": address, "check_type": check_type, "enabled": True, "alert_enabled": True}


def _res(kind: str) -> dict[str, Any]:
    return make_result(kind, error_msg="x", check_time="2026-12-21 10:00:00")


def _key(target: dict[str, Any]) -> str:
    return MonitorDatabase.target_key(target)


class PlatformEventEngineTests(unittest.TestCase):
    def test_single_check_unknown_escalates_after_5_cycles(self) -> None:
        clock = FakeClock()
        engine = PlatformEventEngine(dict(SETTINGS), clock=clock)
        targets = [_target(f"T{i}", "ping", f"10.0.0.{i}") for i in range(10)]
        engine.set_enabled_checks(_key(t) for t in targets)
        for _ in range(4):
            opened, closed = engine.observe(targets[0], _res("tool_missing"))
            self.assertEqual((opened, closed), ([], []))
            clock.advance(30)
        opened, closed = engine.observe(targets[0], _res("tool_missing"))
        self.assertEqual(closed, [])
        self.assertEqual(opened, [PlatformEvent(
            rule_key=f"unknown:{_key(targets[0])}", title="T0 已连续 5 次无法采集（缺少系统命令）", affected=("T0",),
        )])
        self.assertEqual([e.rule_key for e in engine.open_events()], [f"unknown:{_key(targets[0])}"])
        self.assertEqual(engine.observe(targets[0], _res("tool_missing")), ([], []))
        opened, closed = engine.observe(targets[0], _res("ok"))
        self.assertEqual(opened, [])
        self.assertEqual([e.rule_key for e in closed], [f"unknown:{_key(targets[0])}"])
        self.assertEqual(engine.open_events(), [])
        self.assertFalse(engine.holds_device_alert(targets[0]))

    def test_global_unknown_at_20_percent(self) -> None:
        clock = FakeClock()
        engine = PlatformEventEngine(dict(SETTINGS), clock=clock)
        targets = [_target(f"T{i}", "ping", f"10.0.0.{i}") for i in range(10)]
        targets[1] = _target("T1", "tcp", "10.0.0.1:22")
        engine.set_enabled_checks(_key(t) for t in targets)
        events: list[PlatformEvent] = []
        for _ in range(2):
            for target in targets:
                opened, _ = engine.observe(target, _res("permission" if target in targets[:2] else "ok"))
                events.extend(opened)
            clock.advance(30)
        self.assertEqual([(e.rule_key, e.title, e.affected) for e in events],
                         [("unknown:global", "20% 的检查项无法采集", ("T0", "T1"))])
        opened, closed = engine.observe(targets[0], _res("ok"))
        self.assertEqual(opened, [])
        self.assertEqual([e.rule_key for e in closed], ["unknown:global"])

    def test_global_unknown_never_fires_without_enabled_checks(self) -> None:
        engine = PlatformEventEngine(dict(SETTINGS), clock=FakeClock())
        target = _target("T0", "ping", "10.0.0.1")
        for _ in range(3):
            self.assertEqual(engine.observe(target, _res("permission")), ([], []))

    def test_global_ratio_ignores_checks_that_are_not_enabled(self) -> None:
        engine = PlatformEventEngine(dict(SETTINGS), clock=FakeClock())
        enabled = [_target(f"T{i}", "ping", f"10.0.0.{i}") for i in range(10)]
        engine.set_enabled_checks(_key(t) for t in enabled)
        stray = [_target(f"X{i}", "tcp", f"10.9.0.{i}:22") for i in range(2)]
        for _ in range(3):
            for target in stray:
                self.assertEqual(engine.observe(target, _res("permission")), ([], []))

    def test_common_cause_closes_only_when_every_affected_check_moved_on(self) -> None:
        clock = FakeClock()
        engine = PlatformEventEngine(dict(SETTINGS), clock=clock)
        targets = [_target(name) for name in ("A", "B", "C", "D")]
        engine.set_enabled_checks(_key(t) for t in targets)
        for target in targets:
            engine.observe(target, _res("dns_fail"))
        self.assertEqual([(e.title, e.affected) for e in engine.open_events()],
                         [("域名解析失败：4 个 HTTP 检查项受影响", ("A", "B", "C", "D"))])
        for target in targets[:3]:
            self.assertEqual(engine.observe(target, _res("ok")), ([], []))
        opened, closed = engine.observe(targets[3], _res("timeout"))
        self.assertEqual(opened, [])
        self.assertEqual([(e.rule_key, e.affected) for e in closed], [("common:dns_fail:http", ("A", "B", "C", "D"))])

    def test_common_cause_window_drops_records_older_than_120_seconds(self) -> None:
        clock = FakeClock()
        engine = PlatformEventEngine(dict(SETTINGS), clock=clock)
        targets = [_target(name) for name in ("A", "B", "C")]
        engine.set_enabled_checks(_key(t) for t in targets)
        engine.observe(targets[0], _res("dns_fail"))
        clock.advance(121)
        engine.observe(targets[1], _res("dns_fail"))
        engine.observe(targets[2], _res("dns_fail"))
        self.assertEqual(engine.open_events(), [])
        engine.observe(targets[0], _res("dns_fail"))
        self.assertEqual([e.rule_key for e in engine.open_events()], ["common:dns_fail:http"])

    def test_set_enabled_checks_prunes_state_of_removed_checks(self) -> None:
        engine = PlatformEventEngine(dict(SETTINGS), clock=FakeClock())
        kept, removed = _target("A"), _target("B")
        engine.set_enabled_checks([_key(kept), _key(removed)])
        engine.observe(kept, _res("dns_fail"))
        engine.observe(removed, _res("dns_fail"))
        engine.set_enabled_checks([_key(kept)])
        for state in (engine._latest, engine._streaks, engine._names):
            self.assertEqual(set(state), {_key(kept)})

    def test_settings_changes_apply(self) -> None:
        settings = dict(SETTINGS)
        engine = PlatformEventEngine(settings, clock=FakeClock())
        target = _target("T0", "ping", "10.0.0.1")
        engine.set_enabled_checks([_key(t) for t in [target] + [_target(f"T{i}", "ping", f"10.0.0.{i}")
                                                                 for i in range(1, 10)]])
        engine.settings = {**settings, "unknown_escalate_cycles": 2, "unknown_escalate_percent": 100}
        engine.observe(target, _res("internal"))
        opened, _ = engine.observe(target, _res("internal"))
        self.assertEqual([e.title for e in opened], ["T0 已连续 2 次无法采集（采集异常）"])


class AlertEnginePlatformEventTests(unittest.TestCase):
    def _engine(self, targets: list[dict[str, Any]], state_store: Any = None) -> tuple[
            AlertEngine, _Recorder, queue.Queue[dict[str, Any]], FakeClock]:
        notifier, events, clock = _Recorder(), queue.Queue(), FakeClock()
        engine = AlertEngine(dict(SETTINGS), notifier, _LOG, state_store=state_store,
                             event_queue=events, platform_clock=clock)
        engine.update_targets_topology(targets)
        return engine, notifier, events, clock

    @staticmethod
    def _drain(events: queue.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
        items = []
        while not events.empty():
            items.append(events.get_nowait())
        return items

    def _baseline_setup(self) -> tuple[AlertEngine, _Recorder, FakeClock, dict, dict, dict]:
        b1 = {**_target("B1", "ping", "192.168.1.1"), "baseline": True}
        b2 = {**_target("B2", "ping", "192.168.1.2"), "baseline": True}
        dev = _target("D", "ping", "10.0.0.50")
        engine, notifier, _, clock = self._engine([b1, b2, dev])
        return engine, notifier, clock, b1, b2, dev

    def test_all_baselines_down_holds_device_alerts_and_opens_one_event(self) -> None:
        engine, notifier, clock, b1, b2, dev = self._baseline_setup()
        with self.assertLogs(_LOG, "INFO") as logs:
            _LOG.setLevel(logging.INFO)
            for _ in range(3):
                engine.process(b1, _res("timeout"))
                engine.process(b2, _res("timeout"))
                self.assertIsNone(engine.process(dev, _res("timeout")))
        self.assertTrue(any("目标 D 因全部内网基准点异常，已暂缓告警" in line for line in logs.output))
        events = engine.platform_events.open_events()
        self.assertEqual([e.rule_key for e in events], ["baseline:all"])
        self.assertEqual(events[0].title, "全部内网基准点异常：2 个基准点无响应")
        self.assertEqual(events[0].affected, ("B1", "B2"))
        self.assertTrue(all("10.0.0.50" not in m for m in notifier.messages))
        self.assertTrue(notifier.messages[0].startswith("【平台事件】"))
        # B1 recovers: the event closes and D alerts again after 3 timeouts.
        engine.process(b1, _res("ok"))
        self.assertEqual(engine.platform_events.open_events(), [])
        actions = [engine.process(dev, _res("timeout")) for _ in range(3)]
        self.assertEqual(actions, [None, None, "alert"])

    def test_single_baseline_down_suppresses_nothing(self) -> None:
        engine, notifier, clock, b1, b2, dev = self._baseline_setup()
        engine.process(b2, _res("ok"))
        engine.process(b1, _res("timeout"))
        actions = [engine.process(dev, _res("timeout")) for _ in range(3)]
        self.assertEqual(actions, [None, None, "alert"])
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_one_configured_baseline_never_activates_rule(self) -> None:
        b1 = {**_target("B1", "ping", "192.168.1.1"), "baseline": True}
        dev = _target("D", "ping", "10.0.0.50")
        engine, _, _, _ = self._engine([b1, dev])
        engine.process(b1, _res("timeout"))
        actions = [engine.process(dev, _res("timeout")) for _ in range(3)]
        self.assertEqual(actions, [None, None, "alert"])
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_baseline_unknown_does_not_count_as_down(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        engine.process(b1, _res("dns_fail"))
        engine.process(b2, _res("dns_fail"))
        actions = [engine.process(dev, _res("timeout")) for _ in range(3)]
        self.assertEqual(actions, [None, None, "alert"])
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_disabled_baseline_is_ignored(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        engine.update_targets_topology([b1, {**b2, "enabled": False}, dev])
        engine.process(b1, _res("timeout"))
        engine.process(b2, _res("timeout"))
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_baseline_targets_themselves_are_never_held(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        actions = []
        for _ in range(3):
            actions.append(engine.process(b1, _res("timeout")))
            engine.process(b2, _res("timeout"))
        self.assertEqual(actions, [None, None, "alert"])

    def test_restored_baseline_event_waits_for_every_baseline(self) -> None:
        engine, notifier, _, b1, b2, dev = self._baseline_setup()
        engine.platform_events.restore([PlatformEvent("baseline:all", "全部内网基准点异常：2 个基准点无响应", ("B1", "B2"))])
        engine.process(dev, _res("timeout"))
        self.assertEqual([e.rule_key for e in engine.platform_events.open_events()], ["baseline:all"])
        engine.process(b1, _res("timeout"))
        engine.process(b2, _res("timeout"))
        self.assertEqual(notifier.messages, [])
        self.assertEqual(len(engine.platform_events.open_events()), 1)
        engine.process(b1, _res("ok"))
        self.assertEqual(engine.platform_events.open_events(), [])
        self.assertEqual(len(notifier.messages), 1)
        self.assertTrue(notifier.messages[0].startswith("【平台恢复】"))

    def test_restored_baseline_event_closes_when_baselines_removed(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        engine.platform_events.restore([PlatformEvent("baseline:all", "全部内网基准点异常：2 个基准点无响应", ("B1", "B2"))])
        engine.update_targets_topology([{**b1, "baseline": False}, {**b2, "baseline": False}, dev])
        engine.process(dev, _res("ok"))
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_baseline_flag_string_false_is_not_a_baseline(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        engine.update_targets_topology([{**b1, "baseline": "false"}, {**b2, "baseline": "false"}, dev])
        engine.process(b1, _res("timeout"))
        engine.process(b2, _res("timeout"))
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_baseline_hold_is_logged_once_per_episode(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        held = "目标 D 因全部内网基准点异常，已暂缓告警"

        def outage_cycles(count: int) -> list[str]:
            with self.assertLogs(_LOG, "INFO") as logs:
                _LOG.setLevel(logging.INFO)
                for _ in range(count):
                    engine.process(b1, _res("timeout"))
                    engine.process(b2, _res("timeout"))
                    engine.process(dev, _res("timeout"))
            return [line for line in logs.output if held in line]

        self.assertEqual(len(outage_cycles(5)), 1)
        engine.process(b1, _res("ok"))  # the hold episode ends
        self.assertEqual(engine.platform_events.open_events(), [])
        self.assertEqual(len(outage_cycles(3)), 1)  # a new episode logs again

    def test_baseline_flag_null_is_not_a_baseline(self) -> None:
        engine, _, _, b1, b2, dev = self._baseline_setup()
        engine.update_targets_topology([{**b1, "baseline": None}, {**b2, "baseline": None}, dev])
        engine.process(b1, _res("timeout"))
        engine.process(b2, _res("timeout"))
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_normalize_target_treats_null_baseline_as_off(self) -> None:
        from app.core.target_schema import normalize_target
        base = {"name": "S", "address": "10.0.0.1", "check_type": "ping"}
        self.assertIs(normalize_target({**base, "baseline": None})["baseline"], False)
        self.assertIs(normalize_target(base)["baseline"], False)
        self.assertIs(normalize_target({**base, "baseline": True})["baseline"], True)

    def test_open_baseline_event_closes_when_one_baseline_turns_unknown(self) -> None:
        engine, _, _, b1, b2, _ = self._baseline_setup()
        engine.process(b1, _res("timeout"))
        engine.process(b2, _res("timeout"))
        self.assertEqual(len(engine.platform_events.open_events()), 1)
        engine.process(b1, _res("dns_fail"))
        self.assertEqual(engine.platform_events.open_events(), [])

    def test_dns_outage_two_minutes_yields_one_event_and_ip_still_alerts(self) -> None:
        domains = [_target(name) for name in ("Web1", "Web2", "Web3")]
        ip_target = _target("Core", "ping", "10.0.0.1")
        engine, notifier, events, clock = self._engine(domains + [ip_target])
        ip_actions = []
        for cycle in range(5):  # t = 0, 30, 60, 90, 120
            for target in domains:
                self.assertIsNone(engine.process(target, _res("dns_fail")))
            if cycle < 3:
                ip_actions.append(engine.process(ip_target, _res("timeout")))
            clock.advance(30)
        self.assertEqual(ip_actions, [None, None, "alert"])
        self.assertEqual([e.rule_key for e in engine.platform_events.open_events()], ["common:dns_fail:http"])
        for target in domains:
            engine.process(target, _res("ok"))
        self.assertEqual(engine.platform_events.open_events(), [])

        self.assertEqual(len(notifier.messages), 3)
        opened, alert, closed = notifier.messages
        self.assertTrue(opened.startswith("【平台事件】"))
        self.assertIn("域名解析失败：3 个 HTTP 检查项受影响", opened)
        self.assertIn("Web1、Web2、Web3", opened)
        self.assertIn("网哨告警", alert)
        self.assertIn("Core", alert)
        self.assertTrue(closed.startswith("【平台恢复】"))
        self.assertIn("Web1、Web2、Web3", closed)
        platform = [e for e in self._drain(events) if e.get("event") == "platform_event"]
        self.assertEqual([(e["action"], e["rule_key"]) for e in platform],
                         [("open", "common:dns_fail:http"), ("close", "common:dns_fail:http")])
        self.assertEqual(platform[0]["title"], "域名解析失败：3 个 HTTP 检查项受影响")

    def test_common_cause_suppresses_global_unknown_event(self) -> None:
        targets = [_target(f"Web{i:02d}") for i in range(10)]
        engine, notifier, events, clock = self._engine(targets)
        for _ in range(5):
            for target in targets:
                engine.process(target, _res("dns_fail"))
            clock.advance(30)
        self.assertEqual([e.rule_key for e in engine.platform_events.open_events()], ["common:dns_fail:http"])
        self.assertEqual(len(notifier.messages), 1)
        platform = [e for e in self._drain(events) if e.get("event") == "platform_event"]
        self.assertEqual([(e["action"], e["rule_key"]) for e in platform], [("open", "common:dns_fail:http")])

    def test_platform_notifications_only_on_open_and_close(self) -> None:
        targets = [_target(name) for name in ("A", "B", "C")]
        engine, notifier, _, clock = self._engine(targets)
        for _ in range(10):
            for target in targets:
                engine.process(target, _res("dns_fail"))
            clock.advance(30)
        self.assertEqual(len(notifier.messages), 1)
        self.assertTrue(notifier.messages[0].startswith("【平台事件】"))

    def test_observed_even_when_target_is_muted(self) -> None:
        targets = [{**_target(name), "muted_until": "2999-01-01T00:00:00"} for name in ("A", "B", "C")]
        engine, notifier, _, _ = self._engine(targets)
        for target in targets:
            engine.process(target, _res("dns_fail"))
        self.assertEqual([e.rule_key for e in engine.platform_events.open_events()], ["common:dns_fail:http"])

    def test_notification_lists_at_most_20_checks(self) -> None:
        targets = [_target(f"Web{i:02d}") for i in range(25)]
        engine, notifier, _, _ = self._engine(targets)
        engine.settings = {**SETTINGS, "aggregate_min_checks": 25}
        for target in targets:
            engine.process(target, _res("dns_fail"))
        self.assertEqual(len(notifier.messages), 1)
        message = notifier.messages[0]
        self.assertIn("域名解析失败：25 个 HTTP 检查项受影响", message)
        self.assertIn("Web19", message)
        self.assertNotIn("Web20", message)
        self.assertIn("等 5 项", message)

    def _outage(self, engine: AlertEngine, targets: list[dict[str, Any]], kind: str) -> None:
        for target in targets:
            engine.process(target, _res(kind))

    def test_undelivered_open_notification_is_retried_once_after_60_seconds(self) -> None:
        targets = [_target(name) for name in ("A", "B", "C")]
        engine, notifier, _, clock = self._engine(targets)
        notifier.fail = True
        self._outage(engine, targets, "dns_fail")  # opens at t=0; the webhook is down
        self.assertEqual((notifier.attempts, notifier.messages), (1, []))
        notifier.fail = False
        clock.advance(30)
        self._outage(engine, targets, "dns_fail")
        self.assertEqual(notifier.messages, [])
        clock.advance(30)
        self._outage(engine, targets, "dns_fail")  # t=60: retried on the first observe only
        self.assertEqual(len(notifier.messages), 1)
        self.assertTrue(notifier.messages[0].startswith("【平台事件】域名解析失败：3 个 HTTP 检查项受影响"))
        for _ in range(5):
            clock.advance(60)
            self._outage(engine, targets, "dns_fail")
        self.assertEqual(len(notifier.messages), 1)
        self._outage(engine, targets, "ok")
        self.assertEqual(len(notifier.messages), 2)
        self.assertTrue(notifier.messages[1].startswith("【平台恢复】"))
        self.assertNotIn("未能送达", notifier.messages[1])

    def test_retries_are_rate_limited(self) -> None:
        targets = [_target(name) for name in ("A", "B", "C")]
        engine, notifier, _, clock = self._engine(targets)
        notifier.fail = True
        self._outage(engine, targets, "dns_fail")
        for _ in range(10):
            clock.advance(5)  # up to 50 s after the failed attempt
            self._outage(engine, targets, "dns_fail")
        self.assertEqual(notifier.attempts, 1)
        clock.advance(10)
        self._outage(engine, targets, "dns_fail")
        self.assertEqual(notifier.attempts, 2)

    def test_close_of_never_notified_event_sends_one_combined_recovery(self) -> None:
        targets = [_target(name) for name in ("A", "B", "C")]
        engine, notifier, _, clock = self._engine(targets)
        notifier.fail = True
        for _ in range(3):  # t = 0, 30, 60: the open attempt and its retry both fail
            self._outage(engine, targets, "dns_fail")
            clock.advance(30)
        self.assertEqual((notifier.attempts, notifier.messages), (2, []))
        notifier.fail = False
        self._outage(engine, targets, "ok")
        for _ in range(3):
            clock.advance(60)
            self._outage(engine, targets, "ok")
        self.assertEqual(len(notifier.messages), 1)
        message = notifier.messages[0]
        self.assertTrue(message.startswith("【平台恢复】"))
        self.assertIn("（此前的平台事件通知未能送达）", message)
        self.assertIn("域名解析失败：3 个 HTTP 检查项受影响", message)

    def test_title_and_record_follow_the_affected_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "monitor.db")
            targets = [_target(name) for name in ("A", "B", "C", "D", "E")]
            engine, notifier, events, _ = self._engine(targets, state_store=db)
            self._outage(engine, targets, "dns_fail")
            self.assertIn("域名解析失败：3 个 HTTP 检查项受影响", notifier.messages[0])
            self.assertEqual([e.title for e in engine.platform_events.open_events()],
                             ["域名解析失败：5 个 HTTP 检查项受影响"])
            self._outage(engine, targets, "ok")
            closed = notifier.messages[-1]
            self.assertTrue(closed.startswith("【平台恢复】域名解析失败：5 个 HTTP 检查项受影响"))
            self.assertIn("A、B、C、D、E", closed)
            row = db.list_platform_events(limit=1)[0]
            self.assertEqual((row["title"], row["affected"]),
                             ("域名解析失败：5 个 HTTP 检查项受影响", ["A", "B", "C", "D", "E"]))
            self.assertIsNotNone(row["closed_at"])
            platform = [e for e in self._drain(events) if e.get("event") == "platform_event"]
            self.assertEqual(platform[-1]["title"], "域名解析失败：5 个 HTTP 检查项受影响")

    def test_events_persist_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "monitor.db")
            event = PlatformEvent(rule_key="common:dns_fail:http", title="域名解析失败：3 个 HTTP 检查项受影响",
                                  affected=("A", "B", "C"))
            row_id = db.open_platform_event(event, "2026-12-21T10:00:00")
            self.assertIsInstance(row_id, int)
            rows = db.list_platform_events(open_only=True)
            self.assertEqual([(r["id"], r["rule_key"], r["title"], r["affected"], r["opened_at"], r["closed_at"])
                              for r in rows],
                             [(row_id, event.rule_key, event.title, ["A", "B", "C"], "2026-12-21T10:00:00", None)])
            db.close_platform_event(event.rule_key, "2026-12-21T10:05:00")
            self.assertEqual(db.list_platform_events(open_only=True), [])
            self.assertEqual(db.list_platform_events()[0]["closed_at"], "2026-12-21T10:05:00")

            # End to end: an event opened by one engine is restored by the next and not reopened.
            targets = [_target(name) for name in ("A", "B", "C")]
            engine, notifier, _, _ = self._engine(targets, state_store=db)
            for target in targets:
                engine.process(target, _res("dns_fail"))
            self.assertEqual(len(notifier.messages), 1)
            self.assertEqual(len(db.list_platform_events(open_only=True)), 1)

            engine, notifier, _, _ = self._engine(targets, state_store=db)
            self.assertEqual([e.rule_key for e in engine.platform_events.open_events()], ["common:dns_fail:http"])
            for target in targets:
                engine.process(target, _res("dns_fail"))
            self.assertEqual(notifier.messages, [])
            for target in targets:
                engine.process(target, _res("ok"))
            self.assertEqual(len(notifier.messages), 1)
            self.assertTrue(notifier.messages[0].startswith("【平台恢复】"))
            self.assertEqual(db.list_platform_events(open_only=True), [])
            self.assertIsNotNone(db.list_platform_events(limit=1)[0]["closed_at"])

    def test_restored_common_event_waits_for_every_check_of_its_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MonitorDatabase(Path(tmp) / "monitor.db")
            db.open_platform_event(PlatformEvent("common:dns_fail:http", "t", ("A", "B", "C")), "2026-12-21T10:00:00")
            targets = [_target(name) for name in ("A", "B", "C")]
            engine, notifier, _, _ = self._engine(targets, state_store=db)
            engine.process(targets[0], _res("ok"))
            engine.process(targets[1], _res("ok"))
            self.assertEqual(len(engine.platform_events.open_events()), 1)
            engine.process(targets[2], _res("ok"))
            self.assertEqual(engine.platform_events.open_events(), [])
            self.assertEqual(len(notifier.messages), 1)

    def test_settings_assignment_reaches_platform_engine(self) -> None:
        engine, _, _, _ = self._engine([])
        new_settings = {**SETTINGS, "aggregate_min_checks": 7}
        engine.settings = new_settings
        self.assertIs(engine.platform_events.settings, new_settings)

    def test_defaults_and_validation(self) -> None:
        from app.web.routers.settings_system import validate_settings

        self.assertEqual((DEFAULT_SETTINGS["unknown_escalate_cycles"], DEFAULT_SETTINGS["unknown_escalate_percent"],
                          DEFAULT_SETTINGS["aggregate_min_checks"]), (5, 20, 3))
        for key, low, high, label in (("unknown_escalate_cycles", 2, 60, "未知升级连续次数"),
                                      ("unknown_escalate_percent", 5, 100, "未知升级占比(%)"),
                                      ("aggregate_min_checks", 2, 50, "共同异常最少检查项")):
            for bad in (low - 1, high + 1):
                with self.assertRaises(ValueError) as ctx:
                    validate_settings({**DEFAULT_SETTINGS, key: bad})
                self.assertIn(label, str(ctx.exception))
            self.assertEqual(validate_settings({**DEFAULT_SETTINGS, key: high})[key], high)


class RuntimePlatformEventTests(unittest.TestCase):
    def test_platform_event_is_broadcast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = ConfigManager(root)
            cfg.ensure_files()
            rt = MonitorRuntime(
                config=cfg, database=MonitorDatabase(root / "data" / "monitor.db"),
                monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None), alert_engine=mock.Mock(),
                notifier=mock.Mock(), event_queue=queue.Queue(), logger=mock.Mock(), targets=[],
                settings=dict(DEFAULT_SETTINGS), tray=mock.Mock(),
            )
            _, sub = rt.subscribe_events()
            rt._handle_event({"event": "platform_event", "action": "open", "rule_key": "unknown:global",
                              "title": "20% 的检查项无法采集", "affected": ["A", "B"]})
            self.assertEqual(sub.get_nowait(), {"type": "platform_event", "action": "open",
                                                "rule_key": "unknown:global", "title": "20% 的检查项无法采集"})


if __name__ == "__main__":
    unittest.main()
