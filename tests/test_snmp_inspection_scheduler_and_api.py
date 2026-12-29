"""When inspections run, how their reports get out, what survives a crash, and the local API (Task 8)."""
from __future__ import annotations

import json
import logging
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.core.result_gate import ResultGate
from app.core.runtime import MonitorRuntime
from app.core.snmp_inspection import scheduler as scheduler_module
from app.core.snmp_inspection.collector import new_item
from app.core.snmp_inspection.service import SnmpInspectionService
from app.integrations.delivery import DeliveryOutcome
from app.integrations.notifiers import MultiChannelNotifier
from app.utils.config import DEFAULT_SETTINGS, ConfigManager
from app.utils.database import MonitorDatabase
from app.web.local_app import create_local_app
from app.web.local_auth import LocalAuthManager
from app.web.readonly_app import create_readonly_app
from tests._local_session import login
from tests._snmp_agent import SnmpAgent

URL = "/api/local/snmp-inspections"
SECRETS = ("community-word", "hook-token", "auth-secret-1")
SENT = DeliveryOutcome("sent", False, "")


class Monitor:
    """What the inspection needs of the engine."""

    def __init__(self, targets):
        self.targets, self.gate = targets, ResultGate()
        self.gate.set_targets(targets)
        self.is_paused, self.should_run, self.is_running, self.waking = False, True, True, False
        self.paused_at = self.last_inspection_run_id = None
        self.order = []

    def is_in_wake_grace(self):
        return self.waking

    @contextmanager
    def lease_target(self, _target, **_options):
        yield True

    def update_targets(self, targets, *_renames):
        self.targets = targets
        self.gate.set_targets(targets)

    def shutdown(self):
        self.order.append("monitor")


class Notifier(MultiChannelNotifier):
    """Real settings and channels; only the network is missing."""

    def __init__(self, settings):
        super().__init__(settings, logging.getLogger("test"))
        self.sent, self.outcomes, self.wait, self.hook = [], [], 0.0, None

    def send_channel_detailed(self, channel_key, content, *, priority="report", log_kind="report"):
        if not self.channel_readiness()[channel_key]:
            return DeliveryOutcome("failed", False, "通知渠道未启用或未配置 Webhook")
        self.sent.append((channel_key, content))
        if self.hook:
            self.hook()
        return self.outcomes.pop(0) if self.outcomes else SENT

    def report_wait_seconds(self, channel_key):
        return self.wait


class InspectionCase(unittest.TestCase):
    NOW = datetime(2026, 12, 28, 8, 0, 5)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = self.NOW
        self.config = ConfigManager(self.root)
        self.config.ensure_files()
        self.db = MonitorDatabase(self.root / "data" / "monitor.db")
        self.settings = {**DEFAULT_SETTINGS, "wechat_enabled": True, "wechat_webhook": "https://example.invalid/send?key=hook-token",
                         "dingtalk_enabled": True, "dingtalk_webhook": "https://example.invalid/robot?access_token=hook-token2",
                         "daily_report_enabled": True, "daily_report_time": "08:00"}
        targets = [self.target(f"SW{n}", f"10.0.0.{n}", f"chk{n}") for n in (1, 2, 3)]
        self.monitor = Monitor(targets)
        self.notifier = Notifier(self.settings)
        self.runtime = self.make_runtime(targets)
        self.collected, self.answers = [], {}
        patch = mock.patch.object(scheduler_module, "collect_target_inspection", self.collect)
        patch.start()
        self.addCleanup(patch.stop)
        self.service = self.new_service()
        self.service.confirm_readonly(["chk1", "chk2"], "已核对")

    def target(self, name, address, check_id):
        from app.core.target_schema import normalize_target
        return normalize_target({"name": name, "address": address, "check_type": "snmp", "snmp_community": "community-word", "device_role": "switch",
                                 "group": "机房", "check_id": check_id, "asset_id": f"as-{check_id}", "enabled": True})

    def make_runtime(self, targets):
        return MonitorRuntime(
            config=self.config, database=self.db, monitor=self.monitor, alert_engine=mock.Mock(settings=self.settings), notifier=self.notifier,
            event_queue=queue.Queue(), logger=mock.Mock(), targets=targets, settings=self.settings, tray=mock.Mock())

    def new_service(self):
        """As after a start of the program."""
        service = SnmpInspectionService(self.runtime, config_dir=self.config.config_dir, now=lambda: self.now)
        self.runtime.snmp_inspections = service
        self.addCleanup(service.stop)
        return service

    def collect(self, target, **options):
        self.collected.append(target["name"])
        answer = self.answers.get(target["name"], "normal")
        if callable(answer):
            answer = answer(options)
        if options["confirmation"] is None:
            return new_item(target, "skipped", error_kind="readonly_unconfirmed", error_msg="尚未确认")
        if answer == "failed":
            return new_item(target, "failed", error_kind="timeout", error_msg="超时")
        return {**new_item(target, "valid"), "started_at": self.now.isoformat(timespec="seconds"), "conclusion": answer, "uptime_ticks": 1000,
                "metrics_json": {"cpu": {"state": "ok", "value": 20.0, "unit": "%", "threshold": 90}}}

    def draft(self, **changes):
        return {**self.service.morning_template(), "enabled": True, "scope_type": "targets", "scope_refs": ["chk1", "chk2"],
                "channels": ["wechat"], **changes}

    def plan(self, *, at=None, **changes):
        """A plan that was stored the day before, or at ``at``."""
        now, self.now = self.now, at or self.now - timedelta(days=1)
        try:
            return self.service.create_plan(self.draft(**changes))["plan_id"]
        finally:
            self.now = now

    def tick(self):
        self.service.scheduler.tick()
        self.assertTrue(self.service.scheduler.join(10))

    def runs(self, **filters):
        """Oldest first."""
        return self.db.list_snmp_runs(filters)[::-1]

    def run_of(self, plan_id, **filters):
        found = self.runs(plan_id=plan_id, **filters)
        self.assertEqual(len(found), 1, [r["collection_status"] for r in found])
        return self.db.get_snmp_run_detail(found[0]["run_id"])


class ScheduleTests(InspectionCase):
    def test_effective_from_prevents_backfill_on_new_plan_and_cross_midnight_keeps_plan_date(self):
        self.now = datetime(2026, 12, 28, 10, 0)
        fresh = self.plan(at=self.now)
        self.tick()
        self.assertEqual(self.runs(plan_id=fresh), [])
        self.assertEqual(self.service.get_plan(fresh)["next_run_at"], "2026-12-29T08:00:00")
        self.assertEqual(self.service.get_plan(fresh)["latest_cutoff_at"], "2026-12-29T08:05:00")

        self.now = datetime(2026, 12, 28, 23, 58, 5)
        late = self.plan(at=datetime(2026, 12, 28, 12, 0), schedule_times=["23:58"])

        def past_midnight(options):
            self.now = datetime(2026, 12, 29, 0, 2)
            self.assertAlmostEqual(options["deadline_mono"], scheduler_module.time.monotonic() + 300, delta=5)
            return "normal"

        self.answers["SW1"] = past_midnight
        self.tick()
        self.tick()
        run = self.run_of(late)
        self.assertEqual((run["plan_date"], run["slot_time"], run["trigger_kind"], run["collection_status"]),
                         ("2026-12-28", "23:58", "scheduled", "completed"))
        self.assertEqual((run["cutoff_at"], run["finished_at"]), ("2026-12-29T00:03:05", "2026-12-29T00:02:00"))

    def test_a_slot_runs_once_and_everything_is_stored_together(self):
        plan = self.plan()
        self.tick()
        self.tick()
        run = self.run_of(plan)
        self.assertEqual((run["trigger_kind"], run["collection_status"], run["delivery_status"]), ("scheduled", "completed", "pending"))
        self.assertEqual(run["summary_counts_json"]["normal"], 2)
        self.assertEqual(run["purge_after"], "2027-01-27T08:00:05")
        self.assertEqual({r["channel"] for r in run["reports"]}, {"preview", "wechat"})
        self.assertEqual([(d["channel"], d["status"], d["attempts"]) for d in run["deliveries"]], [("wechat", "pending", 0)])
        self.assertNotIn("community-word", json.dumps(run, ensure_ascii=False))

    def test_late_within_the_window_is_a_catch_up_and_after_it_missed(self):
        plan = self.plan()
        off = self.plan(catchup_enabled=False)
        self.now = datetime(2026, 12, 28, 8, 50)
        self.tick()
        self.assertEqual(self.run_of(plan)["trigger_kind"], "catchup")
        self.assertEqual(self.run_of(off)["collection_status"], "missed")
        gone = self.plan(schedule_times=["07:00"])
        self.tick()
        self.tick()
        missed = self.run_of(gone)
        self.assertEqual((missed["collection_status"], missed["delivery_status"], missed["items"]), ("missed", "not_sent", []))

    def test_pause_skip_then_resume_allows_single_in_window_catchup(self):
        plan = self.plan()
        self.monitor.is_paused = True
        for _ in range(4):
            self.tick()
            self.now += timedelta(seconds=15)
        self.assertEqual([r["collection_status"] for r in self.runs(plan_id=plan)], ["skipped_paused"])
        self.assertEqual(self.collected, [])
        self.monitor.is_paused = False
        self.now = datetime(2026, 12, 28, 8, 40)
        for _ in range(3):
            self.tick()
        self.assertEqual(sorted((r["collection_status"], r["trigger_kind"]) for r in self.runs(plan_id=plan)),
                         [("completed", "catchup"), ("skipped_paused", "scheduled")])
        self.assertEqual(sorted(self.collected), ["SW1", "SW2"])

    def test_resumed_after_the_window_nothing_is_added(self):
        plan = self.plan()
        self.monitor.is_paused = True
        self.tick()
        self.monitor.is_paused = False
        self.now = datetime(2026, 12, 28, 9, 30)
        self.tick()
        self.assertEqual(self.run_of(plan)["collection_status"], "skipped_paused")

    def test_after_waking_it_waits_for_the_network(self):
        plan = self.plan()
        self.monitor.waking = True
        self.tick()
        self.assertEqual(self.runs(plan_id=plan), [])
        self.monitor.waking = False
        self.tick()
        self.assertEqual(self.run_of(plan)["collection_status"], "completed")

    def test_a_pause_in_the_middle_makes_its_results_worthless(self):
        plan = self.plan()

        def pause(options):
            self.monitor.gate.advance()
            self.assertFalse(options["gate_ticket"].is_current())
            return "normal"

        self.answers["SW1"] = pause
        self.tick()
        self.assertEqual(self.run_of(plan)["trigger_kind"], "scheduled")

    def test_nothing_to_say_is_only_said_on_this_computer(self):
        empty = self.plan(scope_refs=["chk1"])
        self.service.revoke_readonly(["chk1"])
        failing = self.plan(scope_refs=["chk2"])
        self.answers["SW2"] = "failed"
        self.tick()
        self.assertEqual({self.run_of(p)["delivery_status"] for p in (empty, failing)}, {"suppressed_empty"})
        self.service.dispatcher.tick()
        self.assertEqual(self.notifier.sent, [])
        events = self.db.list_platform_events(open_only=True)
        self.assertEqual({e["rule_key"] for e in events}, {f"snmp_inspection:empty:{empty}", f"snmp_inspection:empty:{failing}"})
        self.answers["SW2"] = "normal"
        self.now += timedelta(days=1)
        self.tick()
        self.assertEqual({e["rule_key"] for e in self.db.list_platform_events(open_only=True)}, {f"snmp_inspection:empty:{empty}"})

    def test_a_chosen_target_that_is_gone_or_off_is_skipped_with_a_reason(self):
        plan = self.plan(scope_refs=["chk1", "chk2", "gone"])
        self.runtime.update_targets([{**t, "enabled": t["name"] != "SW2"} for t in self.monitor.targets])
        self.tick()
        items = {i["target_ref"]: (i["collection_status"], i["error_msg"]) for i in self.run_of(plan)["items"]}
        self.assertEqual(items["gone"], ("skipped", "目标不存在"))
        self.assertEqual(items["chk2"], ("skipped", "目标已停用"))
        self.assertEqual(self.collected, ["SW1"])

    def test_yesterday_is_compared(self):
        plan = self.plan(at=datetime(2026, 12, 26, 9, 0))
        self.now -= timedelta(days=1)
        self.tick()
        self.now += timedelta(days=1)
        self.tick()
        today = self.db.get_snmp_run_detail(self.runs(plan_id=plan)[-1]["run_id"])
        # A day later with the same uptime: it was started anew in between.
        self.assertTrue(all(i["diff_json"]["suspected_reboot"] and i["conclusion"] == "warning" for i in today["items"]))
        self.assertEqual(today["summary_counts_json"]["warning"], 2)

    def test_a_disabled_or_deleted_plan_does_not_run(self):
        off, gone = self.plan(), self.plan()
        self.service.toggle_plan(off, False)
        self.service.delete_plan(gone)
        self.tick()
        self.assertEqual(self.runs(), [])

    def test_a_device_that_hangs_does_not_hold_up_the_report(self):
        plan = self.plan()
        let_go = threading.Event()
        self.addCleanup(let_go.set)
        self.answers["SW1"] = lambda _options: let_go.wait(20) and "normal"
        with mock.patch.object(scheduler_module, "CUTOFF_GRACE_SECONDS", -299.5):
            self.tick()
        run = self.run_of(plan)
        self.assertEqual(run["collection_status"], "partial")
        self.assertEqual({i["target_name"]: i["collection_status"] for i in run["items"]}, {"SW1": "cutoff_incomplete", "SW2": "valid"})


class CrashTests(InspectionCase):
    def test_crash_recovery_three_invariants(self):
        # (1) Completed, to be sent, but without anything to send.
        plan = self.plan(send_when_all_normal=True)
        self.tick()
        run_id = self.run_of(plan)["run_id"]
        with closing(sqlite3.connect(self.db.db_path)) as connection, connection:
            connection.execute("DELETE FROM snmp_inspection_deliveries")
        self.service = self.new_service()
        self.service.recover()
        self.service.recover()
        self.assertEqual([(d["channel"], d["status"]) for d in self.db.get_snmp_run_detail(run_id)["deliveries"]], [("wechat", "pending")])

        # (3) Being sent when the program ended; and too old.
        delivery = self.db.get_snmp_run_detail(run_id)["deliveries"][0]["delivery_id"]
        self.assertTrue(self.db.claim_snmp_delivery(delivery, "2026-12-28T08:01:00"))
        self.service = self.new_service()
        self.service.recover()
        run = self.db.get_snmp_run_detail(run_id)
        self.assertEqual((run["deliveries"][0]["status"], run["delivery_status"]), ("unknown", "unknown"))
        self.service.dispatcher.tick()
        self.assertEqual(self.notifier.sent, [])
        self.db.update_snmp_delivery(delivery, {"status": "pending"})
        self.now += timedelta(hours=5)
        self.service.recover()
        run = self.db.get_snmp_run_detail(run_id)
        self.assertEqual((run["deliveries"][0]["status"], run["delivery_status"]), ("failed", "failed"))
        self.assertIn("已过期", run["deliveries"][0]["last_error"])

    def test_the_state_of_a_run_is_made_good_after_a_crash_between_the_two_commits(self):
        """What became of the deliveries was stored, but the program ended before the run said so."""
        plan = self.plan(channels=["wechat", "dingtalk"], send_when_all_normal=True)
        self.tick()
        run_id = self.run_of(plan)["run_id"]
        first, second = (row["delivery_id"] for row in self.db.get_snmp_run_detail(run_id)["deliveries"])
        settled = {"retryable": 0}
        for before, one, two, after in (
            ("pending", "sent", "sent", "sent"), ("pending", "failed", "failed", "failed"), ("pending", "unknown", "unknown", "unknown"),
            ("pending", "sent", "failed", "partial"), ("partial", "sent", "sent", "sent"), ("unknown", "sent", "sent", "sent"),
        ):
            with self.subTest(before=before, deliveries=(one, two)):
                self.db.update_snmp_delivery(first, {**settled, "status": one})
                self.db.update_snmp_delivery(second, {**settled, "status": two})
                self.db.finalize_snmp_run_atomic(run_id, {"delivery_status": before}, [], [], [])
                self.service = self.new_service()
                self.service.dispatcher.recover()
                run = self.db.get_snmp_run_detail(run_id)
                self.assertEqual((run["delivery_status"], [row["status"] for row in run["deliveries"]].count(one)), (after, 2 if one == two else 1))
        self.assertEqual(self.notifier.sent, [])

    def test_recovery_leaves_alone_what_is_right_and_what_has_no_deliveries(self):
        waiting, empty = (self.plan(channels=["wechat"], send_when_all_normal=True) for _ in range(2))
        self.tick()
        waiting, empty = self.run_of(waiting)["run_id"], self.run_of(empty)["run_id"]
        with closing(sqlite3.connect(self.db.db_path)) as connection, connection:
            connection.execute("DELETE FROM snmp_inspection_deliveries WHERE run_id = ?", (empty,))
        self.service = self.new_service()
        with mock.patch.object(self.db, "finalize_snmp_run_atomic") as written:
            self.service.dispatcher.recover()
        written.assert_not_called()
        self.assertEqual(self.db.get_snmp_run_detail(empty)["delivery_status"], "pending")
        self.service.recover()  # which makes the deliveries that are missing
        for run_id in (waiting, empty):
            run = self.db.get_snmp_run_detail(run_id)
            self.assertEqual((run["delivery_status"], [row["status"] for row in run["deliveries"]]), ("pending", ["pending"]))

    def crash(self, plan):
        """The program ends in the middle of a run."""
        with mock.patch.object(self.db, "finalize_snmp_run_atomic", side_effect=SystemExit), mock.patch.object(threading, "excepthook"):
            self.tick()
        self.assertEqual(self.runs(plan_id=plan)[-1]["collection_status"], "running")
        self.service = self.new_service()

    def test_a_run_that_was_cut_off_is_done_again_once(self):
        plan = self.plan()
        self.crash(plan)
        self.now += timedelta(minutes=2)
        self.service.recover()
        self.crash(plan)
        self.assertEqual(sorted((r["collection_status"], r["crash_retry_count"]) for r in self.runs(plan_id=plan)), [("aborted_crash", 0), ("running", 1)])
        self.now += timedelta(minutes=2)
        self.service.recover()
        self.tick()
        self.assertEqual(sorted(r["collection_status"] for r in self.runs(plan_id=plan)), ["aborted_crash", "failed"])
        self.assertIn(f"snmp_inspection:crash:{plan}", {e["rule_key"] for e in self.db.list_platform_events(open_only=True)})
        self.assertEqual(self.notifier.sent, [])

    def test_a_run_that_was_cut_off_long_ago_or_by_hand_is_not_done_again(self):
        plan = self.plan()
        self.crash(plan)
        self.now += timedelta(hours=3)
        self.service.recover()
        self.tick()
        self.assertEqual(self.run_of(plan)["collection_status"], "failed")

    def test_the_end_of_the_program_does_not_wait_for_devices(self):
        plan = self.plan()
        started = threading.Event()
        let_go = threading.Event()
        # LIFO: unblock the device, then drain workers (including any SQLite reads)
        # before the fixture removes the database. Only teardown waits for devices.
        self.addCleanup(self.service.scheduler._pool.shutdown, wait=True)
        self.addCleanup(let_go.set)

        def blocked_device(_options):
            started.set()
            let_go.wait(20)
            return "normal"

        self.answers["SW1"] = blocked_device
        self.service.scheduler.tick()
        self.assertTrue(started.wait(5))
        begin = time.monotonic()
        self.service.stop()
        self.assertLess(time.monotonic() - begin, 5)
        self.assertEqual(self.run_of(plan)["collection_status"], "running")  # for the next start

    def test_a_result_that_could_not_be_stored_before_the_end_is_left_for_the_next_start(self):
        plan = self.plan()
        real, tries = self.db.finalize_snmp_run_atomic, []

        def locked(*arguments):
            tries.append(arguments)
            self.service.scheduler._stop.set()
            if len(tries) == 1:
                raise sqlite3.OperationalError("locked")
            real(*arguments)

        with mock.patch.object(self.db, "finalize_snmp_run_atomic", locked), self.assertLogs("network_monitor.snmp_inspection", "ERROR"):
            self.tick()
        self.assertEqual(self.run_of(plan)["collection_status"], "running")

    def test_inspections_end_before_the_monitor_and_the_database(self):
        order = self.monitor.order
        with mock.patch.object(self.service, "stop", lambda: order.append("inspections")), \
                mock.patch.object(self.db, "release", lambda: order.append("database")):
            self.runtime.shutdown()
        self.assertEqual(order, ["inspections", "monitor", "database"])

    def test_local_only_platform_event_never_pushed_to_group_on_restart(self):
        from app.core.alert import AlertEngine

        self.plan(scope_refs=["chk1"])
        self.answers["SW1"] = "failed"
        self.tick()
        self.assertEqual([e["rule_key"].split(":")[0] for e in self.db.list_platform_events(open_only=True)], ["snmp_inspection"])
        notifier = mock.Mock()
        engine = AlertEngine(dict(self.settings), notifier, logging.getLogger("test"), state_store=self.db)
        self.assertEqual(engine.platform_events.open_events(), [])
        engine.tick_platform_events()
        self.assertEqual(notifier.mock_calls, [])


class DispatchTests(InspectionCase):
    def finished(self, **changes):
        plan = self.plan(**changes)
        self.tick()
        return self.run_of(plan)["run_id"]

    def rows(self, run_id):
        return self.db.get_snmp_run_detail(run_id)["deliveries"]

    def send(self, times=1):
        for _ in range(times):
            self.service.dispatcher.tick()

    def test_a_report_is_sent_once(self):
        run_id = self.finished(channels=["wechat", "dingtalk"])
        self.send(3)
        self.assertEqual(sorted(channel for channel, _text in self.notifier.sent), ["dingtalk", "wechat"])
        run = self.db.get_snmp_run_detail(run_id)
        self.assertEqual((run["delivery_status"], {d["status"] for d in run["deliveries"]}, {d["attempts"] for d in run["deliveries"]}), ("sent", {"sent"}, {1}))

    def test_it_is_marked_before_it_is_sent_and_not_sent_if_it_cannot_be_marked(self):
        run_id = self.finished()
        seen = []
        self.notifier.hook = lambda: seen.append(self.rows(run_id)[0]["status"])
        with mock.patch.object(self.db, "claim_snmp_delivery", side_effect=sqlite3.OperationalError("locked")):
            self.send()
        self.assertEqual(self.notifier.sent, [])
        self.send()
        self.assertEqual(seen, ["sending"])

    def test_sent_but_not_written_down_is_not_sent_again(self):
        run_id = self.finished()
        with mock.patch.object(self.db, "update_snmp_delivery", side_effect=sqlite3.OperationalError("locked")):
            self.send(3)
        self.assertEqual(len(self.notifier.sent), 1)
        self.send()
        self.assertEqual((len(self.notifier.sent), self.rows(run_id)[0]["status"]), (1, "sent"))

    def test_the_state_of_the_run_is_made_good_later(self):
        run_id = self.finished()
        with mock.patch.object(self.db, "finalize_snmp_run_atomic", side_effect=sqlite3.OperationalError("locked")):
            self.send()
        self.assertEqual((self.rows(run_id)[0]["status"], self.db.get_snmp_run_detail(run_id)["delivery_status"]), ("sent", "pending"))
        self.send()
        self.assertEqual((self.db.get_snmp_run_detail(run_id)["delivery_status"], len(self.notifier.sent)), ("sent", 1))

    def test_alerts_go_first_and_waiting_costs_no_attempt(self):
        run_id = self.finished()
        self.notifier.wait = 20.0
        self.send(5)
        self.assertEqual((self.notifier.sent, self.rows(run_id)[0]["attempts"], self.rows(run_id)[0]["status"]), ([], 0, "pending"))
        self.notifier.wait = 0.0
        self.send()
        self.assertEqual(self.rows(run_id)[0]["status"], "sent")

    def test_failures_are_tried_three_times_and_the_unclear_and_the_hopeless_not_again(self):
        again = DeliveryOutcome("failed", True, "连接失败")
        for outcomes, attempts, status in (
            ([again] * 9, 3, "failed"), ([again, SENT], 2, "sent"),
            ([DeliveryOutcome("unknown", False, "读取超时")], 1, "unknown"), ([DeliveryOutcome("failed", False, "签名错误")], 1, "failed"),
        ):
            with self.subTest(status=status, attempts=attempts):
                run_id = self.finished()
                self.notifier.outcomes = list(outcomes)
                begin = self.now
                for _ in range(8):
                    self.send()
                    self.now += timedelta(minutes=4)
                row = self.rows(run_id)[0]
                self.assertEqual((row["attempts"], row["status"]), (attempts, status))
                self.assertEqual(self.db.get_snmp_run_detail(run_id)["delivery_status"], status)
                self.now, self.notifier.outcomes = begin, []

    def test_segments_arrive_in_order(self):
        for name in ("SW1", "SW2"):
            self.answers[name] = "warning"
        self.finished(report_mode="detailed")
        self.notifier.outcomes = [DeliveryOutcome("failed", True, "连接失败")]
        self.send(2)
        self.assertEqual(len(self.notifier.sent), 1)  # the second does not overtake the first
        self.now += timedelta(minutes=5)
        self.send()
        titles = [text.splitlines()[0] for _channel, text in self.notifier.sent]
        self.assertEqual(titles[0], titles[1])
        self.assertIn("设备明细", titles[2])

    def test_resend_uses_stored_snapshot_zero_snmp_and_guards_webhook_change(self):
        plan = self.plan(channels=["wechat"])
        run_id = self.service.run_now(plan, send_after=False)["run_id"]
        self.assertTrue(self.service.scheduler.join(10))
        self.assertEqual((self.rows(run_id), self.db.get_snmp_run_detail(run_id)["delivery_status"]), ([], "not_sent"))
        self.collected.clear()

        self.now = datetime(2026, 12, 29, 9, 0)
        first = self.service.resend(run_id, channels=["dingtalk"])
        self.assertEqual((first["queued"], first["requires_confirm"], first["webhook_changed_channels"]), (1, False, []))
        with self.assertRaises(ValueError):  # a double click
            self.service.resend(run_id, channels=["dingtalk"])
        self.send()
        self.assertEqual(self.collected, [])
        channel, text = self.notifier.sent[0]
        self.assertEqual((channel, text.splitlines()[0]), ("dingtalk", "【历史补发 · 原采集于 2026-12-28 08:00】"))
        self.assertTrue(self.rows(run_id)[0]["is_resend"])

        # The address changes while a report is waiting for its next attempt.
        self.notifier.sent.clear()
        self.notifier.outcomes = [DeliveryOutcome("failed", True, "连接失败")]
        self.service.resend(run_id, channels=["dingtalk"])
        self.send()
        self.notifier.update_settings({**self.settings, "dingtalk_webhook": "https://example.invalid/robot?access_token=another"})
        self.now += timedelta(minutes=5)
        self.send(3)
        self.assertEqual(len(self.notifier.sent), 1)
        stopped = [row for row in self.rows(run_id) if row["status"] == "failed"]
        self.assertEqual((len(stopped), stopped[0]["retryable"]), (1, 0))
        self.assertIn("地址已更换", stopped[0]["last_error"])
        asked = self.service.resend(run_id, channels=["dingtalk"])
        self.assertEqual((asked["queued"], asked["requires_confirm"], asked["webhook_changed_channels"]), (0, True, ["dingtalk"]))
        self.assertEqual(self.service.resend(run_id, channels=["dingtalk"], confirm_webhook_change=True)["queued"], 1)
        self.send()
        self.assertEqual(len(self.notifier.sent), 2)

    def test_only_the_segments_that_failed_are_sent_again(self):
        for name in ("SW1", "SW2"):
            self.answers[name] = "warning"
        run_id = self.finished(report_mode="detailed")
        self.notifier.outcomes = [SENT, DeliveryOutcome("failed", False, "签名错误")]
        self.send()
        self.assertEqual(self.db.get_snmp_run_detail(run_id)["delivery_status"], "partial")
        self.notifier.sent.clear()
        self.assertEqual(self.service.resend(run_id, failed_only=True)["queued"], 1)
        self.send()
        self.assertIn("设备明细", self.notifier.sent[0][1])
        self.assertEqual(self.db.get_snmp_run_detail(run_id)["delivery_status"], "sent")
        with self.assertRaises(ValueError):
            self.service.resend(run_id, failed_only=True)

    def test_what_may_have_arrived_is_only_sent_again_when_asked_for(self):
        run_id = self.finished()
        self.notifier.outcomes = [DeliveryOutcome("unknown", False, "读取超时")]
        self.send()
        with self.assertRaises(ValueError):
            self.service.resend(run_id)
        self.assertEqual(self.service.resend(run_id, include_unknown=True)["queued"], 1)


class PreviewTests(InspectionCase):
    def test_the_last_run_with_devices_is_found_behind_any_number_of_empty_ones(self):
        plan = self.plan()
        self.tick()
        valid = self.run_of(plan)
        for number in range(1, 56):
            started = (self.now + timedelta(days=number)).isoformat(timespec="seconds")
            self.assertTrue(self.db.claim_snmp_run({
                "run_id": f"empty{number}", "plan_id": plan, "plan_name": valid["plan_name"], "trigger_kind": "scheduled", "plan_date": started[:10],
                "slot_time": "08:00", "started_at": started, "cutoff_at": started, "finished_at": started, "purge_after": "2027-12-31T00:00:00",
                "collection_status": "missed" if number % 2 else "skipped_paused", "report_mode": "summary"}))
        preview = self.service.preview(plan)
        self.assertEqual((preview["simulated"], preview["run_id"], preview["summary_counts"]["planned"]), (False, valid["run_id"], 2))


class ApiTests(InspectionCase):
    PORT = 19137

    def setUp(self):
        super().setUp()
        auth = LocalAuthManager(expected_port=self.PORT)
        self.app = create_local_app(self.runtime, auth, on_show_window=lambda: None)
        auth.issue_bootstrap_file(self.root)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        login(self.client, auth)
        self.headers = {"X-NM-Requested-With": "1", "Origin": f"http://127.0.0.1:{self.PORT}"}

    def ask(self, method, path, body=None, status=200):
        response = self.client.request(method, URL + path, json=body, headers=self.headers)
        self.assertEqual(response.status_code, status, response.text[:400])
        for secret in SECRETS:
            self.assertNotIn(secret, response.text)
        return response.json()

    def test_api_contract_four_decoupled_actions_and_readonly_app_isolation(self):
        # The confirmation
        items = self.ask("GET", "/readonly-status")["items"]
        self.assertEqual(set(items[0]), {"target_ref", "target_key", "name", "group", "device_role", "snmp_version", "status", "reason",
                                         "custom_profiles_changed", "confirmed_at", "confirmed_by", "note"})
        self.assertEqual([i["status"] for i in items], ["confirmed", "confirmed", "unconfirmed"])
        got = self.ask("POST", "/readonly-confirm", {"target_refs": ["chk3"], "note": "只读"})
        self.assertEqual((got["confirmed"], got["items"][2]["note"]), (["chk3"], "只读"))
        got = self.ask("POST", "/readonly-revoke", {"target_refs": ["chk3"]})
        self.assertEqual((got["revoked"], got["items"][2]["status"]), (1, "unconfirmed"))

        # Plans
        template = self.ask("GET", "/plans/template/morning")["template"]
        self.assertEqual(len(template), 15)
        self.assertEqual((template["enabled"], template["channels"], template["schedule_times"]), (False, [], ["08:00"]))
        draft = {**template, "name": "早班 1", "scope_type": "targets", "scope_refs": ["chk1", "chk3"], "channels": ["wechat"], "enabled": True}
        check = self.ask("POST", "/plans/check-conflict", draft)
        self.assertEqual(set(check), {"conflict", "conflict_message", "capacity_warning", "capacity_message", "eligible_target_count",
                                      "unconfirmed_target_count", "estimated_seconds"})
        self.assertEqual((check["conflict"], check["eligible_target_count"], check["unconfirmed_target_count"]), (True, 1, 1))
        self.assertIn("08:00", check["conflict_message"])
        self.assertFalse(self.ask("POST", "/plans/check-conflict", {**draft, "schedule_times": ["15:00"]})["conflict"])
        plan = self.ask("POST", "/plans", draft)["plan"]
        self.assertEqual(set(plan), {*template, "plan_id", "effective_from", "created_at", "updated_at", "next_run_at", "latest_cutoff_at",
                                     "eligible_target_count", "unconfirmed_target_count"})
        plan_id = plan["plan_id"]
        self.assertEqual({k: plan[k] for k in template}, draft)
        listed = self.ask("GET", "/plans")
        self.assertEqual(set(listed), {"plans", "channel_readiness", "daily_report_enabled", "daily_report_time"})
        self.assertEqual(listed["channel_readiness"], {"wechat": True, "dingtalk": True, "feishu": False, "custom": False})
        changed = self.ask("PUT", f"/plans/{plan_id}", {**draft, "name": "早班 2"})["plan"]
        self.assertEqual((changed["name"], changed["created_at"]), ("早班 2", plan["created_at"]))
        self.assertFalse(self.ask("POST", f"/plans/{plan_id}/toggle", {"enabled": False})["plan"]["enabled"])
        self.assertTrue(self.ask("POST", f"/plans/{plan_id}/toggle", {"enabled": True})["plan"]["enabled"])

        # Preview without a run: an example, and neither a device nor a robot is asked.
        preview = self.ask("POST", f"/plans/{plan_id}/preview", {"run_id": None, "report_mode": None, "hide_address": None})
        self.assertEqual((preview["simulated"], preview["run_id"], self.collected, self.notifier.sent), (True, None, [], []))
        self.assertEqual(set(preview["segments"][0]), {"report_mode", "channel", "segment_index", "segment_total", "title", "content_markdown"})

        # Collect only
        got = self.ask("POST", f"/plans/{plan_id}/run-now", {"send_after": False})
        self.assertEqual(set(got), {"run_id", "collection_status"})
        self.assertTrue(self.service.scheduler.join(10))
        self.service.dispatcher.tick()
        self.assertEqual(self.notifier.sent, [])
        run = self.ask("GET", f"/runs/{got['run_id']}")["run"]
        self.assertEqual((run["trigger_kind"], run["slot_time"], run["delivery_status"]), ("manual", "", "not_sent"))
        self.assertEqual({(i["target_ref"], i["collection_status"]) for i in run["items"]}, {("chk1", "valid"), ("chk3", "skipped")})
        for name in ("tags", "metrics", "diff"):
            self.assertIn(name, run["items"][0])
        self.assertFalse([key for part in (run, run["items"][0]) for key in part if key.endswith("_json")])
        self.assertIs(run["hide_address"], True)
        preview = self.ask("POST", f"/plans/{plan_id}/preview", {"run_id": run["run_id"], "report_mode": "detailed", "hide_address": False})
        self.assertEqual((preview["simulated"], preview["mode"]), (False, "detailed"))
        self.assertIn("10.0.0.1", "".join(s["content_markdown"] for s in preview["segments"]))

        # Test push: only words, no device
        self.collected.clear()
        results = self.ask("POST", "/channels/test-push", {"channels": ["wechat", "feishu"], "plan_name": "早班 2"})["results"]
        self.assertEqual([(r["channel"], r["label"], r["state"]) for r in results], [("wechat", "企业微信", "sent"), ("feishu", "飞书", "failed")])
        self.assertIn("【模拟测试】", self.notifier.sent[0][1])
        self.assertEqual(self.collected, [])

        # Resend
        got = self.ask("POST", f"/runs/{run['run_id']}/resend",
                       {"channels": None, "failed_only": False, "include_unknown": False, "confirm_webhook_change": False})
        self.assertEqual(set(got), {"run_id", "send_batch_id", "queued", "webhook_changed_channels", "requires_confirm"})
        self.service.dispatcher.tick()
        runs = self.ask("GET", f"/runs?plan_id={plan_id}&collection_status=completed&delivery_status=sent&limit=5&offset=0")["runs"]
        self.assertEqual(runs[0]["delivery_summary"]["channels"],
                         [{"channel": "wechat", "label": "企业微信", "sent": got["queued"], "failed": 0, "unknown": 0, "pending": 0, "total": got["queued"]}])
        self.assertEqual(self.ask("GET", "/runs?date_from=2027-01-01")["runs"], [])

        # A new device under the same name is another device for the plan, too, and has to be confirmed.
        key = MonitorDatabase.target_key(self.runtime.get_state_snapshot()["targets"][0])
        response = self.client.post(f"/api/local/targets/{key}/replace-hardware", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        new_ref = self.runtime.get_state_snapshot()["targets"][0]["check_id"]
        self.assertEqual(self.ask("GET", "/plans")["plans"][0]["scope_refs"], [new_ref, "chk3"])
        self.assertEqual(self.ask("GET", "/readonly-status")["items"][0]["status"], "unconfirmed")
        with mock.patch.object(self.db, "list_snmp_plans", side_effect=sqlite3.OperationalError("locked")), \
                self.assertLogs("network_monitor.snmp_inspection", "ERROR"):
            response = self.client.post(f"/api/local/targets/{key}/replace-hardware", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200)  # the device has been replaced by then

        self.assertEqual(self.ask("DELETE", f"/plans/{plan_id}"), {"deleted": True, "plan_id": plan_id})
        self.assertEqual(self.ask("GET", f"/runs/{run['run_id']}")["run"]["plan_name"], "早班 2")

        # Sixteen routes here, none for the local network.
        routes = {(method, path) for path, methods in self.app.openapi()["paths"].items() if path.startswith(URL) for method in methods}
        self.assertEqual(len(routes), 16, sorted(routes))
        outside = TestClient(create_readonly_app(self.runtime.build_legacy_web_state, password=""), client=("127.0.0.1", 52000))
        self.assertEqual(outside.get("/api/overview").status_code, 200)
        for method, path in routes:
            for found in (path, path.replace("/api/local", "/api")):
                self.assertIn(outside.request(method.upper(), found.format(plan_id="x", run_id="x")).status_code, (404, 405), found)
        self.assertEqual(outside.get(URL + "/plans").status_code, 404)

    def test_its_events_are_shown_on_this_computer_and_not_in_the_local_network(self):
        plan = self.plan(name="计划 10.1.2.7", scope_refs=["chk1"])
        self.db.open_platform_event(mock.Mock(rule_key="snmpXinspection:other", title="别的事件", affected=()), "2026-12-28T07:00:00")
        self.answers["SW1"] = "failed"
        self.tick()
        self.assertEqual([e["rule_key"] for e in self.service.open_events()], [f"snmp_inspection:empty:{plan}"])
        self.assertIn("计划 10.1.2.7", self.service.open_events()[0]["title"])
        outside = TestClient(create_readonly_app(self.runtime.build_legacy_web_state, password=""), client=("127.0.0.1", 52000))
        for closed in (False, True):
            with self.subTest(closed=closed):
                if closed:
                    self.service._settle(f"empty:{plan}")
                    # Hidden events must not use up the places of the others.
                    for _ in range(60):
                        self.service._tell("error:x", "计划 10.1.2.7", "")
                        self.service._settle("error:x")
                shown = outside.get("/api/platform-events")
                self.assertEqual(shown.status_code, 200)
                self.assertNotIn("10.1.2.7", shown.text)
                self.assertEqual([e["title"] for e in shown.json()["open"]], ["别的事件"])
        self.db.close_platform_event("snmpXinspection:other", "2026-12-28T07:30:00")
        self.assertEqual([e["title"] for e in outside.get("/api/platform-events").json()["recent"]], ["别的事件"])

    def test_the_health_page_of_this_computer_has_its_open_events(self):
        plan = self.plan(scope_refs=["chk1"])
        self.answers["SW1"] = "failed"
        self.tick()
        self.runtime.alert_engine.platform_events.open_events.return_value = []
        self.monitor.health = dict
        response = self.client.get("/api/local/platform-health", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text[:300])
        found = [e for e in response.json()["platform_events"]["open"] if e["rule_key"] == f"snmp_inspection:empty:{plan}"]
        self.assertEqual([(e["affected"], e["open_notified"]) for e in found], [([], False)])

    def test_errors_are_answers(self):
        draft = self.draft(name="x")
        for changes in ({"schedule_times": ["25:00"]}, {"schedule_times": []}, {"metrics": ["disk"]}, {"channels": ["mail"]}, {"channels": []},
                        {"channels": ["feishu"]}, {"scope_refs": ["chk3"]}, {"scope_refs": []}, {"cutoff_minutes": 0}, {"cutoff_minutes": True},
                        {"max_segments_per_batch": 99}, {"name": " "}, {"hide_address": "no"}, {"effective_from": "2020-01-01T00:00:00"},
                        {"report_mode": "long"}, {"scope_type": "one"}, {"retention_days": 1}, {"catchup_window_minutes": 9999}):
            with self.subTest(changes):
                self.assertIn("detail", self.ask("POST", "/plans", {**draft, **changes}, 400))
        self.ask("POST", "/plans", {**draft, "enabled": False, "channels": [], "scope_refs": ["chk3"]})  # a draft may be incomplete
        for method, path, body in (("PUT", "/plans/none", draft), ("POST", "/plans/none/toggle", {"enabled": True}), ("DELETE", "/plans/none", None),
                                   ("POST", "/plans/none/run-now", {}), ("POST", "/plans/none/preview", {}), ("GET", "/runs/none", None),
                                   ("POST", "/runs/none/resend", {})):
            with self.subTest(path):
                self.ask(method, path, body, 404)
        self.ask("POST", "/readonly-confirm", {"target_refs": "chk1"}, 400)
        plan = self.plan()
        self.monitor.is_paused = True
        self.ask("POST", f"/plans/{plan}/run-now", {}, 409)

    def test_every_route_needs_the_session(self):
        stranger = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50001))
        for path in ("/plans", "/runs", "/readonly-status"):
            self.assertIn(stranger.get(URL + path).status_code, (401, 403))

    def test_changes_are_announced_without_secrets(self):
        _ident, events = self.runtime.subscribe_events()
        plan = self.plan()
        self.tick()
        self.service.dispatcher.tick()
        seen = []
        while not events.empty():
            seen.append(events.get_nowait())
        runs = [e for e in seen if e["type"] == "snmp_inspection_run_updated"]
        self.assertEqual([e["collection_status"] for e in runs], ["running", "completed"])
        self.assertEqual(set(runs[-1]), {"type", "run_id", "plan_id", "collection_status", "delivery_status", "summary_counts"})
        self.assertEqual([e["delivery_status"] for e in seen if e["type"] == "snmp_inspection_delivery_updated"], ["sent"])
        self.assertEqual({e["plan_id"] for e in runs}, {plan})
        self.assertFalse([secret for secret in SECRETS if secret in json.dumps(seen)])

    def test_a_new_time_does_not_reach_back(self):
        plan = self.plan(schedule_times=["15:00"])
        self.now = datetime(2026, 12, 28, 10, 0)
        self.ask("PUT", f"/plans/{plan}", self.draft(schedule_times=["09:30"]))
        self.tick()
        self.assertEqual(self.runs(), [])
        before = self.service.get_plan(plan)["effective_from"]
        self.now += timedelta(hours=1)
        self.ask("PUT", f"/plans/{plan}", self.draft(schedule_times=["09:30"], name="nur der Name"))
        self.assertEqual(self.service.get_plan(plan)["effective_from"], before)


class AssemblyTests(unittest.TestCase):
    @contextmanager
    def installation(self):
        # The application logger outlives the runtime. Release only this installation's
        # file handler before Windows tries to remove the temporary directory.
        logger = logging.getLogger("network_monitor")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                yield ConfigManager(root)
            finally:
                for handler in list(logger.handlers):
                    if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).parent == root / "logs":
                        logger.removeHandler(handler)
                        handler.close()

    def test_the_program_has_the_service(self):
        from app.core.assembly import build_monitor_core

        with self.installation() as config:
            core = build_monitor_core(config)
            try:
                self.assertIsInstance(core.runtime.snmp_inspections, SnmpInspectionService)
            finally:
                core.runtime.shutdown()

    def test_from_the_device_to_the_robot_with_everything_real_but_the_network_of_the_robot(self):
        from app.core.assembly import build_monitor_core
        from app.core.target_schema import normalize_target
        from tests.test_snmp_inspection_collector import interfaces, system

        with self.installation() as config, SnmpAgent({**system(), **interfaces(["GE1/0/1"], down=("GE1/0/1",))}) as agent:
            core = build_monitor_core(config)
            service, sent = core.runtime.snmp_inspections, []
            core.runtime.update_settings({**core.settings, "wechat_enabled": True, "wechat_webhook": "https://example.invalid/send?key=hook-token",
                                        "daily_report_enabled": False})
            core.runtime.update_targets([normalize_target({
                "name": "SW", "address": "127.0.0.1", "check_type": "snmp", "snmp_port": agent.port, "snmp_community": "community-word",
                "device_role": "switch", "snmp_critical_ports": "GE1/0/1", "check_id": "real1", "enabled": True})])
            done = threading.Event()

            def send(channel, content, **_options):
                sent.append((channel, content))
                done.set()
                return SENT

            with mock.patch.object(core.notifier, "send_channel_detailed", send):
                try:
                    core.runtime.start_background()
                    service.confirm_readonly(["real1"])
                    plan = service.create_plan({**service.morning_template(), "enabled": True, "channels": ["wechat"]})
                    run_id = service.run_now(plan["plan_id"], send_after=True)["run_id"]
                    self.assertTrue(done.wait(30))
                    self.assertTrue(service.scheduler.join(5))
                    run = service.get_run(run_id)
                finally:
                    core.runtime.shutdown()
        self.assertEqual((run["collection_status"], run["items"][0]["conclusion"], run["items"][0]["tags"]), ("completed", "abnormal", ["关键口中断"]))
        self.assertIn("GE1/0/1 DOWN", sent[0][1])
        self.assertEqual({kind for kind, _names in agent.recorded_pdus} - {"GET", "GETNEXT", "GETBULK"}, set())
        self.assertFalse(any(word in str(sent) + json.dumps(run, ensure_ascii=False) for word in SECRETS))


if __name__ == "__main__":
    unittest.main()
