"""Task 12 S1-S5 acceptance matrix: plans, collection, report, delivery, history and cleanup.

The four-device case goes through real UDP agents, the real collector, scheduler, report builder and
database.  The remaining cases drive the same production components with a deterministic collector
stand-in (or real local agents where zero device access is the point), and verify the hard assertions
of the design's section 8 acceptance matrix.
"""
from __future__ import annotations

import csv
import json
import logging
import queue
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.core import snmp_check
from app.core.result_gate import ResultGate
from app.core.runtime import MonitorRuntime
from app.core.snmp_inspection import collector, scheduler as scheduler_module
from app.core.snmp_inspection.collector import new_item
from app.core.snmp_inspection.report_builder import compute_summary_counts
from app.core.snmp_inspection.service import SnmpInspectionService
from app.core.target_schema import normalize_target
from app.integrations.delivery import DeliveryOutcome
from app.integrations.notifiers import ChannelRateLimiter, MultiChannelNotifier
from app.utils import rollback_export
from app.utils.config import ConfigManager, DEFAULT_SETTINGS
from app.utils.database import MonitorDatabase
from app.web.readonly_app import create_readonly_app
from tests._snmp_agent import SnmpAgent, integer, oid, text, ticks
from tests.test_snmp_inspection_db import NOW as DB_NOW
from tests.test_snmp_inspection_db import delivery_row, item_row, plan_row, report_row, run_row

SENT = DeliveryOutcome("sent", False, "")
URL = "/api/local/snmp-inspections"
SECRETS = ("qa-community", "hook-token")
CPU_BASE = "1.3.6.1.4.1.2011.5.25.31.1.1.1.1.5"
MEM_BASE = "1.3.6.1.4.1.2011.5.25.31.1.1.1.1.7"
HUAWEI = "1.3.6.1.4.1.2011"


def switch_values(name: str, *, cpu: int = 20, mem: int = 40, ports=("GE1/0/1",), down=(), uptime: int = 360_000) -> dict:
    values = {
        snmp_check.SYS_DESCR_OID: text(
            "Huawei Versatile Routing Platform Software VRP (R) software, Version 5.170 (S5735 V200R019C10SPC500)"
        ),
        snmp_check.SYS_OBJECT_ID_OID: oid(f"{HUAWEI}.2.23.1"),
        snmp_check.SYS_UPTIME_OID: ticks(uptime),
        snmp_check.SYS_NAME_OID: text(name),
        f"{CPU_BASE}.1": integer(cpu),
        f"{MEM_BASE}.1": integer(mem),
    }
    for index, port in enumerate(ports, 1):
        values[f"{snmp_check.IF_DESCR_BASE}.{index}"] = text(port)
        values[f"{snmp_check.IF_OPER_STATUS_BASE}.{index}"] = integer(2 if port in down else 1)
    return values


def snmp_target(name: str, address: str, check_id: str, *, port: int = 161, **changes) -> dict:
    return normalize_target({
        "name": name, "address": address, "check_type": "snmp", "snmp_port": port, "snmp_version": "v2c",
        "snmp_community": "qa-community", "device_role": "switch", "group": "机房", "check_id": check_id,
        "asset_id": f"as-{check_id}", "enabled": True, **changes,
    })


class LendMonitor:
    def __init__(self, targets):
        self.targets, self.gate = list(targets), ResultGate()
        self.gate.set_targets(self.targets)
        self.is_paused, self.should_run, self.is_running, self.waking = False, True, True, False
        self.paused_at = self.last_inspection_run_id = None

    def is_in_wake_grace(self):
        return self.waking

    @contextmanager
    def lease_target(self, _target, **_options):
        yield True

    def update_targets(self, targets, *_renames):
        self.targets = list(targets)
        self.gate.set_targets(self.targets)

    def shutdown(self):
        pass


class StubNotifier(MultiChannelNotifier):
    """Real settings and channel readiness; only the robot network is replaced."""

    def __init__(self, settings):
        super().__init__(settings, logging.getLogger("test.snmp"))
        self.sent, self.outcomes, self.wait = [], [], 0.0

    def send_channel_detailed(self, channel_key, content, *, priority="report", log_kind="report"):
        if not self.channel_readiness()[channel_key]:
            return DeliveryOutcome("failed", False, "通知渠道未启用或未配置 Webhook")
        self.sent.append((channel_key, content))
        return self.outcomes.pop(0) if self.outcomes else SENT

    def report_wait_seconds(self, channel_key):
        return self.wait


class AcceptanceBase(unittest.TestCase):
    NOW = datetime(2026, 12, 28, 8, 0, 5)

    def setUp(self):
        self.now = self.NOW

    def make_harness(self, targets, *, settings=None, confirm=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = ConfigManager(root)
        config.ensure_files()
        db = MonitorDatabase(root / "data" / "monitor.db")
        base_settings = {
            **DEFAULT_SETTINGS,
            "wechat_enabled": True,
            "wechat_webhook": "https://example.invalid/send?key=hook-token",
            "dingtalk_enabled": True,
            "dingtalk_webhook": "https://example.invalid/robot?access_token=hook-token2",
            "daily_report_enabled": False,
        }
        if settings:
            base_settings.update(settings)
        monitor = LendMonitor(targets)
        notifier = StubNotifier(base_settings)
        runtime = MonitorRuntime(
            config=config, database=db, monitor=monitor,
            alert_engine=mock.Mock(settings=base_settings), notifier=notifier,
            event_queue=queue.Queue(), logger=mock.Mock(), targets=list(targets),
            settings=base_settings, tray=mock.Mock(),
        )
        service = SnmpInspectionService(runtime, config_dir=config.config_dir, now=lambda: self.now)
        runtime.snmp_inspections = service
        self.addCleanup(service.stop)
        harness = SimpleNamespace(
            root=root, config=config, db=db, settings=base_settings, monitor=monitor, notifier=notifier,
            runtime=runtime, service=service, collected=[], answers={},
        )
        if confirm:
            service.confirm_readonly(list(confirm))
        return harness

    def restart_service(self, h):
        h.service.stop()
        h.service = SnmpInspectionService(h.runtime, config_dir=h.config.config_dir, now=lambda: self.now)
        h.runtime.snmp_inspections = h.service
        self.addCleanup(h.service.stop)
        return h.service

    def add_plan(self, h, *, refs=None, store_before=timedelta(days=1), **changes):
        if refs is None:
            refs = [target["check_id"] for target in h.runtime.get_state_snapshot()["targets"]
                    if target.get("check_type") == "snmp"]
        draft = {
            **h.service.morning_template(), "name": "早班巡检", "enabled": True, "scope_type": "targets",
            "scope_refs": list(refs), "channels": ["wechat"], **changes,
        }
        saved_now = self.now
        if store_before:
            self.now = self.now - store_before
        try:
            return h.service.create_plan(draft)["plan_id"]
        finally:
            self.now = saved_now

    @contextmanager
    def fake_collect(self, h, answers=None):
        h.answers = dict(answers or {})
        h.collected.clear()

        def collect(target, **options):
            h.collected.append(target["name"])
            answer = h.answers.get(target["name"], "normal")
            if callable(answer):
                answer = answer(options)
            now_iso = self.now.isoformat(timespec="seconds")
            if options.get("confirmation") is None:
                return new_item(target, "skipped", error_kind="readonly_unconfirmed", error_msg="尚未确认")
            if answer == "failed":
                return {**new_item(target, "failed", error_kind="timeout", error_msg="超时（也可能是团体字错误）"),
                        "started_at": now_iso}
            if answer == "skipped":
                return new_item(target, "skipped", error_kind="readonly_unconfirmed", error_msg="测试跳过")
            metrics = {
                "identity": {"state": "ok", "value": target["name"], "vendor": "华为"},
                "uptime": {"state": "ok", "value": "1天0小时", "seconds": 86400},
                "cpu": {"state": "ok", "value": 20.0, "unit": "%", "threshold": 90},
            }
            tags = []
            if answer == "warning":
                metrics["cpu"] = {"state": "ok", "value": 95.0, "unit": "%", "threshold": 90}
                tags = ["cpu_high"]
            elif answer == "abnormal":
                metrics["critical_ports"] = {
                    "state": "ok", "value": {"GE1/0/24": "DOWN"}, "down": ["GE1/0/24"], "unread": [], "missing": [],
                }
                tags = ["critical_port_down"]
            return {
                **new_item(target, "valid"), "started_at": now_iso, "finished_at": now_iso,
                "conclusion": answer, "tags_json": tags, "uptime_ticks": 8640000, "metrics_json": metrics,
            }

        with mock.patch.object(scheduler_module, "collect_target_inspection", collect):
            yield collect

    def tick(self, h):
        h.service.scheduler.tick()
        self.assertTrue(h.service.scheduler.join(10))

    def runs(self, h, **filters):
        return h.db.list_snmp_runs(filters)[::-1]

    def run_of(self, h, plan_id, **filters):
        found = self.runs(h, plan_id=plan_id, **filters)
        self.assertEqual(len(found), 1, [r["collection_status"] for r in found])
        return h.db.get_snmp_run_detail(found[0]["run_id"])


class EndToEndFourDeviceTests(AcceptanceBase):
    def test_four_simulated_devices_mode_a_b_counts_match_and_timeout_never_reuses_yesterday(self):
        with mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 0.25), ExitStack() as stack:
            agents = [
                stack.enter_context(SnmpAgent(switch_values("SW-NORMAL", cpu=20, mem=40))),
                stack.enter_context(SnmpAgent(switch_values("SW-WARN", cpu=92, mem=40))),
                stack.enter_context(SnmpAgent(switch_values(
                    "SW-DOWN", cpu=20, mem=40, ports=("GE1/0/1", "GE1/0/24"), down=("GE1/0/24",)))),
                stack.enter_context(SnmpAgent(switch_values("SW-TIMEOUT", cpu=73, mem=44))),
            ]
            ports = [agent.port for agent in agents]
            targets = [
                snmp_target("SW-NORMAL", "127.0.0.1", "chk1", port=ports[0], snmp_critical_ports="GE1/0/1"),
                snmp_target("SW-WARN", "127.0.0.1", "chk2", port=ports[1], snmp_critical_ports="GE1/0/1"),
                snmp_target("SW-DOWN", "127.0.0.1", "chk3", port=ports[2], snmp_critical_ports="GE1/0/24"),
                snmp_target("SW-TIMEOUT", "127.0.0.1", "chk4", port=ports[3], snmp_critical_ports="GE1/0/1"),
            ]
            h = self.make_harness(targets, confirm=["chk1", "chk2", "chk3", "chk4"])
            self.now = datetime(2026, 12, 27, 7, 0, 0)
            summary_plan = self.add_plan(
                h, refs=[], store_before=timedelta(0), name="早班 A", report_mode="summary",
                scope_type="all", schedule_times=["08:00"])
            detailed_plan = self.add_plan(
                h, refs=[], store_before=timedelta(0), name="早班 B", report_mode="detailed",
                scope_type="all", schedule_times=["08:00"])
            # Day 1: all four devices answer, including SW-TIMEOUT (CPU 73 baseline).
            self.now = datetime(2026, 12, 27, 8, 0, 5)
            self.tick(h)
            day1 = [self.run_of(h, plan_id) for plan_id in (summary_plan, detailed_plan)]
            self.assertEqual([run["collection_status"] for run in day1], ["completed", "completed"])
            baseline = next(item for item in day1[0]["items"] if item["target_ref"] == "chk4")
            self.assertEqual(baseline["collection_status"], "valid")
            self.assertEqual(baseline["metrics_json"]["cpu"]["value"], 73.0)

            # Day 2: SW-TIMEOUT falls silent, so nothing from yesterday may be shown as today's data.
            agents[3]._answers = agents[3].requests
            self.now = datetime(2026, 12, 28, 8, 0, 5)
            self.tick(h)
            day2 = [
                h.db.get_snmp_run_detail(self.runs(h, plan_id=plan_id)[-1]["run_id"])
                for plan_id in (summary_plan, detailed_plan)
            ]
            expected = {
                "planned": 4, "valid": 3, "failed": 1, "cutoff_incomplete": 0, "skipped": 0,
                "abnormal": 1, "warning": 1, "data_incomplete": 0, "normal": 1,
            }
            for run in day2:
                self.assertEqual(run["collection_status"], "partial")
                self.assertEqual(run["summary_counts_json"], expected)
                self.assertEqual(compute_summary_counts(run["items"]), expected)
                timed_out = next(item for item in run["items"] if item["target_ref"] == "chk4")
                self.assertEqual(
                    (timed_out["collection_status"], timed_out["conclusion"], timed_out["metrics_json"], timed_out["diff_json"]),
                    ("failed", "", {}, {}),
                )
                self.assertIn("超时（也可能是团体字错误）", timed_out["error_msg"])
                self.assertEqual([item["target_ref"] for item in run["items"] if item["conclusion"] == "abnormal"], ["chk3"])

            def header_line(run):
                segment = next(s for s in run["reports"] if s["channel"] == "wechat" and s["segment_index"] == 1)
                return next(line for line in segment["content_markdown"].splitlines() if line.startswith("计划 4 台"))

            self.assertEqual(header_line(day2[0]), "计划 4 台｜有效 3｜失败 1｜未完成 0｜跳过 0")
            self.assertEqual(header_line(day2[0]), header_line(day2[1]))
            all_reports = "\n".join(
                segment["content_markdown"] for run in day2 for segment in run["reports"])
            self.assertNotIn("CPU 73%", all_reports)
            self.assertNotIn("内存 44%", all_reports)
            for run in day2:
                timed_out = next(item for item in run["items"] if item["target_ref"] == "chk4")
                self.assertEqual(timed_out["metrics_json"], {})
                self.assertEqual(timed_out["diff_json"], {})
            blob = all_reports + json.dumps(day2, ensure_ascii=False)
            self.assertNotIn("qa-community", blob)
            for agent in agents:
                self.assertEqual(agent.violations, [])
                kinds = {kind for kind, _names in agent.recorded_pdus}
                self.assertNotIn("SET", kinds)
                self.assertLessEqual(kinds, {"GET", "GETNEXT", "GETBULK"})


class ReportAndSuppressionTests(AcceptanceBase):
    def test_all_normal_both_modes_use_the_short_report(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h, {"SW1": "normal"}):
            summary_plan = self.add_plan(h, refs=["chk1"], name="模式A", report_mode="summary")
            detailed_plan = self.add_plan(h, refs=["chk1"], name="模式B", report_mode="detailed")
            self.tick(h)
            for plan_id in (summary_plan, detailed_plan):
                run = self.run_of(h, plan_id)
                self.assertEqual(run["collection_status"], "completed")
                self.assertEqual(run["summary_counts_json"]["normal"], 1)
                segments = [s for s in run["reports"] if s["channel"] == "wechat"]
                self.assertEqual(len(segments), 1)
                self.assertEqual(segments[0]["report_mode"], "all_normal_short")
                self.assertIn("1 台全部采集成功", segments[0]["content_markdown"])
                self.assertNotIn("优先处理", segments[0]["content_markdown"])
            h.service.dispatcher.tick()
            self.assertEqual(len(h.notifier.sent), 2)
            self.assertTrue(all("全部采集成功" in body for _channel, body in h.notifier.sent))
            for plan_id in (summary_plan, detailed_plan):
                self.assertEqual(self.run_of(h, plan_id)["delivery_status"], "sent")

    def test_zero_targets_all_skipped_and_all_failed_never_push_and_stay_off_the_lan_page(self):
        # Zero targets: the plan was enabled while the device existed, then the scope became empty.
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h):
            plan = self.add_plan(h, refs=[], name="零目标计划 10.9.8.7", scope_type="all")
            h.runtime.update_targets([])
            self.tick(h)
            run = self.run_of(h, plan)
            self.assertEqual((run["collection_status"], run["delivery_status"]), ("failed", "suppressed_empty"))
            h.service.dispatcher.tick()
            self.assertEqual(h.notifier.sent, [])
            self.assertIn(f"snmp_inspection:empty:{plan}", {e["rule_key"] for e in h.service.open_events()})
            outside = create_readonly_app(h.runtime.build_legacy_web_state, password="")
            paths = {route.path for route in outside.routes}
            self.assertFalse([path for path in paths if "snmp-inspections" in path])
            events_endpoint = next(route.endpoint for route in outside.routes if route.path == "/api/platform-events")
            shown = json.dumps(events_endpoint(), ensure_ascii=False)
            self.assertNotIn("10.9.8.7", shown)
            self.assertNotIn("snmp_inspection", shown)

        # All skipped: the only target lost its read-only confirmation after the plan was enabled.
        h2 = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h2):
            plan2 = self.add_plan(h2, refs=["chk1"], name="全跳过计划")
            h2.service.revoke_readonly(["chk1"])
            self.tick(h2)
            run2 = self.run_of(h2, plan2)
            self.assertEqual((run2["collection_status"], run2["delivery_status"]), ("failed", "suppressed_empty"))
            self.assertEqual(run2["items"][0]["collection_status"], "skipped")
            h2.service.dispatcher.tick()
            self.assertEqual(h2.notifier.sent, [])
            self.assertIn(f"snmp_inspection:empty:{plan2}", {e["rule_key"] for e in h2.service.open_events()})

        # All failed: every confirmed device times out.
        h3 = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h3, {"SW1": "failed"}):
            plan3 = self.add_plan(h3, refs=["chk1"], name="全失败计划")
            self.tick(h3)
            run3 = self.run_of(h3, plan3)
            self.assertEqual((run3["collection_status"], run3["delivery_status"]), ("failed", "suppressed_empty"))
            self.assertEqual(run3["items"][0]["collection_status"], "failed")
            h3.service.dispatcher.tick()
            self.assertEqual(h3.notifier.sent, [])
            self.assertIn(f"snmp_inspection:empty:{plan3}", {e["rule_key"] for e in h3.service.open_events()})


class ScheduleRecoveryTests(AcceptanceBase):
    def test_cross_midnight_keeps_plan_date_and_restart_does_not_claim_the_slot_twice(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        self.now = datetime(2026, 12, 28, 12, 0, 0)
        with self.fake_collect(h) as _collect:
            plan = self.add_plan(
                h, refs=["chk1"], store_before=timedelta(0), name="跨午夜", schedule_times=["23:58"])

            def past_midnight(_options):
                self.now = datetime(2026, 12, 29, 0, 2, 0)
                return "normal"

            h.answers["SW1"] = past_midnight
            self.now = datetime(2026, 12, 28, 23, 58, 5)
            self.tick(h)
            self.restart_service(h)
            h.service.recover()
            self.tick(h)
            found = self.runs(h, plan_id=plan)
            self.assertEqual(len(found), 1)
            run = self.run_of(h, plan)
            self.assertEqual(
                (run["plan_date"], run["slot_time"], run["trigger_kind"], run["collection_status"]),
                ("2026-12-28", "23:58", "scheduled", "completed"),
            )
            self.assertEqual(run["cutoff_at"], "2026-12-29T00:03:05")
            self.assertEqual(run["finished_at"], "2026-12-29T00:02:00")
            self.assertEqual(h.collected, ["SW1"])

    def test_crash_rerun_is_capped_at_one_and_then_becomes_a_local_alert(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h):
            plan = self.add_plan(h, refs=["chk1"], name="崩溃测试")

            def crash_once(h):
                with mock.patch.object(h.db, "finalize_snmp_run_atomic", side_effect=SystemExit), \
                        mock.patch.object(threading, "excepthook"):
                    self.tick(h)

            crash_once(h)
            self.assertEqual(self.runs(h, plan_id=plan)[-1]["collection_status"], "running")
            self.now += timedelta(minutes=2)
            self.restart_service(h)
            h.service.recover()
            self.assertEqual(self.runs(h, plan_id=plan)[-1]["collection_status"], "aborted_crash")
            crash_once(h)
            self.assertEqual(self.runs(h, plan_id=plan)[-1]["crash_retry_count"], 1)
            self.now += timedelta(minutes=2)
            self.restart_service(h)
            h.service.recover()
            self.tick(h)
            self.assertEqual(
                sorted(r["collection_status"] for r in self.runs(h, plan_id=plan)),
                ["aborted_crash", "failed"],
            )
            self.assertIn(f"snmp_inspection:crash:{plan}",
                          {e["rule_key"] for e in h.db.list_platform_events(open_only=True)})
            h.service.dispatcher.tick()
            self.assertEqual(h.notifier.sent, [])

    def test_sending_becomes_unknown_and_expired_becomes_failed_without_resending(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h, {"SW1": "normal"}):
            plan = self.add_plan(h, refs=["chk1"], name="投递恢复")
            self.tick(h)
            run_id = self.run_of(h, plan)["run_id"]
            delivery = self.run_of(h, plan)["deliveries"][0]["delivery_id"]
            self.assertTrue(h.db.claim_snmp_delivery(delivery, "2026-12-28T08:01:00"))
            self.restart_service(h)
            h.service.recover()
            run = self.run_of(h, plan)
            self.assertEqual(
                (run["deliveries"][0]["status"], run["delivery_status"]), ("unknown", "unknown"))
            h.service.dispatcher.tick()
            self.assertEqual(h.notifier.sent, [])

            h.db.update_snmp_delivery(delivery, {"status": "pending"})
            self.now += timedelta(hours=3)
            h.service.recover()
            run = self.run_of(h, plan)
            self.assertEqual((run["deliveries"][0]["status"], run["delivery_status"]), ("failed", "failed"))
            self.assertIn("已过期", run["deliveries"][0]["last_error"])
            h.service.dispatcher.tick()
            self.assertEqual(h.notifier.sent, [])
            self.assertEqual(h.db.get_snmp_run_detail(run_id)["deliveries"][0]["attempts"], 1)

    def test_pause_skips_then_resume_catches_up_exactly_once_inside_the_window(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h):
            plan = self.add_plan(h, refs=["chk1"], name="暂停补采")
            h.monitor.is_paused = True
            for _ in range(3):
                self.tick(h)
                self.now += timedelta(seconds=15)
            self.assertEqual([r["collection_status"] for r in self.runs(h, plan_id=plan)], ["skipped_paused"])
            self.assertEqual(h.collected, [])
            h.monitor.is_paused = False
            self.now = datetime(2026, 12, 28, 8, 40, 0)
            for _ in range(3):
                self.tick(h)
                self.now += timedelta(seconds=15)
            self.assertEqual(
                sorted((r["collection_status"], r["trigger_kind"]) for r in self.runs(h, plan_id=plan)),
                [("completed", "catchup"), ("skipped_paused", "scheduled")],
            )
            self.assertEqual(h.collected, ["SW1"])


class DeliveryMatrixTests(AcceptanceBase):
    def two_warning_devices(self):
        h = self.make_harness(
            [snmp_target("SW1", "10.0.0.1", "chk1"), snmp_target("SW2", "10.0.0.2", "chk2")],
            confirm=["chk1", "chk2"],
        )
        return h

    def test_partial_segment_failure_retries_only_the_failed_segment_and_permanent_failure_is_not_retried(self):
        h = self.two_warning_devices()
        with self.fake_collect(h, {"SW1": "warning", "SW2": "warning"}):
            plan = self.add_plan(h, refs=["chk1", "chk2"], name="分段重试", report_mode="detailed")
            self.tick(h)
            run_id = self.run_of(h, plan)["run_id"]
            rows = self.run_of(h, plan)["deliveries"]
            self.assertEqual(len(rows), 2)
            h.notifier.outcomes = [SENT, DeliveryOutcome("failed", True, "连接失败")]
            h.service.dispatcher.tick()
            states = [row["status"] for row in self.run_of(h, plan)["deliveries"]]
            self.assertEqual(states, ["sent", "failed"])
            self.assertEqual(len(h.notifier.sent), 2)
            self.now += timedelta(minutes=5)
            h.service.dispatcher.tick()
            self.assertEqual(len(h.notifier.sent), 3)
            self.assertIn("设备明细", h.notifier.sent[-1][1])
            rows = self.run_of(h, plan)["deliveries"]
            self.assertEqual([row["attempts"] for row in rows], [1, 2])
            self.assertEqual(self.run_of(h, plan)["delivery_status"], "sent")

        h2 = self.two_warning_devices()
        with self.fake_collect(h2, {"SW1": "warning", "SW2": "warning"}):
            plan2 = self.add_plan(h2, refs=["chk1", "chk2"], name="永久失败", report_mode="detailed")
            self.tick(h2)
            run2 = self.run_of(h2, plan2)["run_id"]
            h2.notifier.outcomes = [SENT, DeliveryOutcome("failed", False, "签名错误")]
            h2.service.dispatcher.tick()
            rows = self.run_of(h2, plan2)["deliveries"]
            self.assertEqual([(r["status"], r["retryable"]) for r in rows], [("sent", 0), ("failed", 0)])
            self.now += timedelta(minutes=10)
            h2.service.dispatcher.tick()
            self.assertEqual(len(h2.notifier.sent), 2)
            queued = h2.service.resend(run2, failed_only=True)
            self.assertEqual(queued["queued"], 1)
            h2.service.dispatcher.tick()
            self.assertEqual(len(h2.notifier.sent), 3)
            self.assertIn("设备明细", h2.notifier.sent[-1][1])
            self.assertEqual(self.run_of(h2, plan2)["delivery_status"], "sent")

    def test_shared_rate_limiter_lets_alerts_through_and_dispatcher_wait_costs_no_attempt(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h, {"SW1": "normal"}):
            plan = self.add_plan(h, refs=["chk1"], name="限流")
            self.tick(h)
            h.notifier.wait = 20.0
            h.service.dispatcher.tick()
            row = self.run_of(h, plan)["deliveries"][0]
            self.assertEqual((h.notifier.sent, row["attempts"], row["status"]), ([], 0, "pending"))
            h.notifier.wait = 0.0
            h.service.dispatcher.tick()
            self.assertEqual(self.run_of(h, plan)["deliveries"][0]["status"], "sent")

        settings = {
            **DEFAULT_SETTINGS, "wechat_enabled": True,
            "wechat_webhook": "https://example.invalid/send?key=hook-token",
        }
        notifier = MultiChannelNotifier(settings, logging.getLogger("test.snmp.ratelimit"))
        response = mock.Mock(status_code=200, headers={})
        response.json.return_value = {"errcode": 0}
        with mock.patch("app.integrations.wechat.requests.post", return_value=response) as post:
            for _ in range(10):
                self.assertEqual(notifier.send_channel_detailed("wechat", "# 报告\n内容").state, "sent")
            held = notifier.send_channel_detailed("wechat", "# 报告\n内容")
            self.assertEqual((held.state, held.retryable), ("failed", True))
            self.assertGreater(held.retry_after_seconds or 0, 0)
            self.assertEqual(post.call_count, 10)
            alert = notifier.send_channel_detailed("wechat", "# 故障告警\n内容", priority="alert", log_kind="alert")
            self.assertEqual(alert.state, "sent")
            self.assertEqual(post.call_count, 11)
        clock = [1000.0]
        limiter = ChannelRateLimiter(clock=lambda: clock[0])
        self.assertEqual([limiter.acquire("wechat", "report") for _ in range(10)], [0.0] * 10)
        self.assertGreater(limiter.wait_seconds("wechat"), 0.0)
        self.assertEqual(limiter.acquire("wechat", "alert"), 0.0)
        limiter.pause("wechat", 45.0)
        self.assertGreaterEqual(limiter.wait_seconds("wechat"), 45.0)

    def test_unknown_is_never_automatically_resent_and_webhook_change_stops_auto_retry(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h, {"SW1": "normal"}):
            plan = self.add_plan(h, refs=["chk1"], name="未知不重发")
            self.tick(h)
            run_id = self.run_of(h, plan)["run_id"]
            h.notifier.outcomes = [DeliveryOutcome("unknown", False, "读取超时")]
            h.service.dispatcher.tick()
            row = self.run_of(h, plan)["deliveries"][0]
            self.assertEqual((row["status"], row["retryable"], row["attempts"]), ("unknown", 0, 1))
            for _ in range(3):
                self.now += timedelta(minutes=5)
                h.service.dispatcher.tick()
            self.assertEqual(len(h.notifier.sent), 1)
            with self.assertRaises(ValueError):
                h.service.resend(run_id)
            self.assertEqual(h.service.resend(run_id, include_unknown=True)["queued"], 1)
            h.service.dispatcher.tick()
            self.assertEqual(len(h.notifier.sent), 2)
            self.assertTrue(h.notifier.sent[-1][1].startswith("【历史补发"))

        h2 = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h2, {"SW1": "normal"}):
            plan2 = self.add_plan(h2, refs=["chk1"], name="地址变更")
            self.tick(h2)
            run2 = self.run_of(h2, plan2)["run_id"]
            h2.notifier.outcomes = [DeliveryOutcome("failed", True, "连接失败")]
            h2.service.dispatcher.tick()
            self.assertEqual(self.run_of(h2, plan2)["deliveries"][0]["status"], "failed")
            h2.notifier.update_settings({
                **h2.settings, "wechat_webhook": "https://example.invalid/send?key=changed-token"})
            self.now += timedelta(minutes=10)
            h2.service.dispatcher.tick()
            row2 = self.run_of(h2, plan2)["deliveries"][0]
            self.assertEqual((row2["status"], row2["retryable"]), ("failed", 0))
            self.assertIn("地址已更换", row2["last_error"])
            self.assertEqual(len(h2.notifier.sent), 1)
            asked = h2.service.resend(run2)
            self.assertEqual(
                (asked["queued"], asked["requires_confirm"], asked["webhook_changed_channels"]),
                (0, True, ["wechat"]),
            )
            self.assertEqual(h2.service.resend(run2, confirm_webhook_change=True)["queued"], 1)
            h2.service.dispatcher.tick()
            self.assertEqual(len(h2.notifier.sent), 2)


class ZeroAccessAndHistoryTests(AcceptanceBase):
    def test_preview_and_resend_ask_no_device_and_test_push_is_only_a_test_message(self):
        with mock.patch.object(collector, "SNMP_TIMEOUT_SECONDS", 0.4), ExitStack() as stack:
            agent = stack.enter_context(SnmpAgent(switch_values("SW-REAL", cpu=20, mem=40)))
            h = self.make_harness(
                [snmp_target("SW-REAL", "127.0.0.1", "chk1", port=agent.port, snmp_critical_ports="GE1/0/1")],
                confirm=["chk1"],
            )
            plan = self.add_plan(
                h, refs=["chk1"], store_before=timedelta(0), name="零访问", enabled=False)
            example = h.service.preview(plan)
            self.assertEqual((example["simulated"], agent.requests, h.notifier.sent), (True, 0, []))
            run_id = h.service.run_now(plan, send_after=False)["run_id"]
            self.assertTrue(h.service.scheduler.join(10))
            run = self.run_of(h, plan)
            self.assertEqual((run["collection_status"], run["delivery_status"]), ("completed", "not_sent"))
            self.assertEqual(run["items"][0]["collection_status"], "valid")
            self.assertGreater(agent.requests, 0)
            before = agent.requests
            stored_preview = h.service.preview(plan, run_id=run_id, report_mode="detailed")
            self.assertEqual((stored_preview["simulated"], agent.requests, h.notifier.sent), (False, before, []))
            self.assertEqual(h.service.resend(run_id, channels=["wechat"])["queued"], 1)
            h.service.dispatcher.tick()
            self.assertEqual(agent.requests, before)
            self.assertEqual(len(h.notifier.sent), 1)
            self.assertTrue(h.notifier.sent[0][1].startswith("【历史补发 · 原采集于 2026-12-28 08:00】"))
            pushed = h.service.test_push(["wechat"], "QA 测试")
            self.assertEqual(pushed["results"][0]["state"], "sent")
            self.assertEqual(agent.requests, before)
            self.assertIn("【模拟测试】", h.notifier.sent[-1][1])
            self.assertEqual(agent.violations, [])
            self.assertNotIn("SET", {kind for kind, _names in agent.recorded_pdus})

    def test_delete_plan_keeps_history_cleanup_leaves_no_orphans_and_rollback_export_has_no_fingerprint(self):
        h = self.make_harness([snmp_target("SW1", "10.0.0.1", "chk1")], confirm=["chk1"])
        with self.fake_collect(h, {"SW1": "normal"}):
            plan = self.add_plan(h, refs=["chk1"], name="删计划留历史")
            self.tick(h)
            run_id = self.run_of(h, plan)["run_id"]
            h.service.delete_plan(plan)
            self.assertNotIn(plan, [row["plan_id"] for row in h.db.list_snmp_plans()])
            kept = h.db.get_snmp_run_detail(run_id)
            self.assertEqual((kept["plan_name"], len(kept["items"])), ("删计划留历史", 1))
            with closing(sqlite3.connect(h.db.db_path)) as connection, connection:
                connection.execute("UPDATE snmp_inspection_runs SET purge_after = ? WHERE run_id = ?",
                                   ("2026-01-01T00:00:00", run_id))
                connection.execute("UPDATE snmp_inspection_deliveries SET status = 'sent' WHERE run_id = ?", (run_id,))
                connection.execute(
                    "INSERT INTO snmp_inspection_items (run_id, target_ref, target_key, target_name, display_name, target_addr, collection_status) "
                    "VALUES ('ghost', 't', 'k', 'n', 'n', 'a', 'valid')")
                connection.execute(
                    "INSERT INTO snmp_inspection_reports (run_id, report_mode, channel, segment_index, segment_total, title, content_markdown, created_at) "
                    "VALUES ('ghost', 'summary', 'preview', 1, 1, 't', 'c', ?)", (DB_NOW,))
                connection.execute(
                    "INSERT INTO snmp_inspection_deliveries (delivery_id, send_batch_id, run_id, channel, report_mode, segment_index, segment_total, status, expires_at, updated_at) "
                    "VALUES ('ghost-d', 'batch-ghost', 'ghost', 'wechat', 'summary', 1, 1, 'sent', ?, ?)",
                    ("2026-01-02T00:00:00", DB_NOW))
            self.assertEqual(h.db.cleanup_snmp_inspections("2026-12-31T00:00:00"), 1)
            with closing(sqlite3.connect(h.db.db_path)) as connection:
                for table in ("snmp_inspection_runs", "snmp_inspection_items",
                              "snmp_inspection_reports", "snmp_inspection_deliveries"):
                    self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "旧安装"
            config_dir = root / "config"
            config_dir.mkdir(parents=True)
            path = root / "data" / "monitor.db"
            db = MonitorDatabase(path)
            backup = root / "before.db"
            shutil.copyfile(path, backup)
            hook = "https://example.invalid/send?key=hook-token"
            credentials = {
                "snmp_community": "qa-community", "snmp_v3_auth_key": "qa-auth-secret",
                "snmp_v3_priv_key": "qa-priv-secret",
            }
            target = {"check_type": "snmp", "name": "核心", "address": "192.0.2.1", **credentials}
            (config_dir / "targets.json").write_text(json.dumps([target]), encoding="utf-8")
            (config_dir / ".snmp_ro_hmac.key").write_text("ab" * 32, encoding="ascii")
            db.upsert_readonly_confirmation({
                "target_ref": "t1", "target_key": "核心|192.0.2.1|snmp",
                "credential_fingerprint": "private-fingerprint",
                "approved_custom_profiles_json": {"shape": "private-digest"}, "confirmed_at": DB_NOW, "note": hook,
            })
            db.save_snmp_plan(plan_row(name=f"巡检 {hook}"))
            db.claim_snmp_run(run_row("r1", config_snapshot_json=credentials))
            db.finalize_snmp_run_atomic(
                "r1", {"collection_status": "completed"},
                [item_row(target_name="核心", error_msg=hook, metrics_json=credentials)],
                [report_row(content_markdown=hook)],
                [delivery_row("d1", last_error=hook, webhook_hash="private-hash")],
            )
            folder = rollback_export.export_since(root, backup)
            self.assertIsNotNone(folder)
            expected = {
                "SNMP巡检计划.csv": ("计划编号", "p1"),
                "SNMP巡检批次.csv": ("巡检编号", "r1"),
                "SNMP巡检明细.csv": ("名称", "核心"),
                "SNMP巡检投递.csv": ("投递编号", "d1"),
                "SNMP只读确认.csv": ("目标标识", "t1"),
            }
            for name, (column, value) in expected.items():
                with (folder / name).open(encoding="utf-8-sig", newline="") as handle:
                    self.assertEqual([row[column] for row in csv.DictReader(handle)], [value], name)
            exported = "".join(p.name + p.read_text("utf-8-sig") for p in folder.iterdir())
            for secret in (
                "credential_fingerprint", "approved_custom_profiles_json", "private-fingerprint",
                "private-digest", "private-hash", ".snmp_ro_hmac.key", "ab" * 32, "hook-token",
                *credentials.values(),
            ):
                self.assertNotIn(secret, exported)


if __name__ == "__main__":
    unittest.main()
