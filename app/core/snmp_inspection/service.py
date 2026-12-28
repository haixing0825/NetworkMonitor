"""The SNMP inspection as the rest of the program sees it: plans, confirmations, runs and their reports.

Four things can be done by hand, and none of them does what another does: collecting asks devices and
sends nothing, a preview asks nobody, a test push only sends a test message, and a resend sends what was
stored and asks no device. Nothing that is returned holds a community, a key or a webhook address.
"""
from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.core.snmp_inspection import RULE_PREFIX
from app.core.snmp_inspection import dispatcher as delivering
from app.core.snmp_inspection.collector import METRIC_GROUPS, new_item, target_ref
from app.core.snmp_inspection.dispatcher import ReportDispatcher, iso
from app.core.snmp_inspection.readonly_guard import (
    compute_credential_fingerprint, evaluate_readonly_status, load_or_create_hmac_key, snapshot_approved_custom_profiles, validate_inspection_plan_raw,
)
from app.core.snmp_inspection.report_builder import compute_summary_counts, decide_delivery_mode, render_report_segments
from app.core.snmp_inspection.scheduler import WORKERS, InspectionScheduler, next_slot, report_expiry, resolve_scope
from app.core.snmp_profiles import get_custom_profiles
from app.integrations.notifiers import CHANNEL_LABELS
from app.utils.database import MonitorDatabase

_logger = logging.getLogger("network_monitor.snmp_inspection")

TICK_SECONDS = 15.0
SEND_SECONDS = 2.0
RESEND_FOR = timedelta(minutes=60)
SECONDS_PER_DEVICE = 12  # what a usual device takes
SAME_TIME_MINUTES = 30
MORNING_TEMPLATE: dict[str, Any] = {
    "name": "每天早班巡检", "enabled": False, "schedule_times": ["08:00"], "scope_type": "all", "scope_refs": [],
    "metrics": ["identity", "uptime", "resources", "critical_ports", "hardware"], "report_mode": "summary", "max_segments_per_batch": 6,
    "channels": [], "hide_address": True, "send_when_all_normal": True, "cutoff_minutes": 5, "catchup_enabled": True,
    "catchup_window_minutes": 60, "retention_days": 30,
}
_JSON_FIELDS = ("schedule_times", "scope_refs", "metrics", "channels")
_FLAGS = ("enabled", "hide_address", "send_when_all_normal", "catchup_enabled")
_NUMBERS = {"max_segments_per_batch": ("每批最大段数", 2, 12), "cutoff_minutes": ("截止时间（分钟）", 1, 30),
            "catchup_window_minutes": ("补采窗口（分钟）", 5, 240), "retention_days": ("留存天数", 7, 365)}
_ROW_FLAGS = ("hide_address", "send_on_complete", "in_maintenance", "is_resend", "retryable")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
TAG_NAMES = {
    "critical_port_down": "关键口中断", "critical_port_not_found": "关键口未找到", "hardware_fault": "硬件故障", "cpu_high": "CPU 偏高",
    "mem_high": "内存偏高", "disk_high": "磁盘偏高", "temperature_high": "温度偏高", "port_errors": "错包/丢包", "low_optical_power": "收光偏低",
    "missing_metrics": "部分指标未取到", "no_metrics": "无适用指标", "suspected_reboot": "疑似重启",
}


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    """Not now."""


# --- plans ----------------------------------------------------------------------------------------------

def _texts(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(entry, str) and entry.strip() for entry in value):
        raise ValueError(f"{what}格式无效。")
    return list(dict.fromkeys(entry.strip() for entry in value))


def validate_plan(raw: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """The 15 fields of a plan, checked; what ``raw`` leaves out is taken from ``base``. Raises ValueError."""
    validate_inspection_plan_raw(raw)
    plan = {**base, **raw}
    if not isinstance(plan["name"], str) or not 1 <= len(plan["name"].strip()) <= 60:
        raise ValueError("计划名称须为 1–60 个字。")
    plan["name"] = plan["name"].strip()
    for field in _FLAGS:
        if not isinstance(plan[field], bool):
            raise ValueError(f"字段 {field} 必须是布尔值。")
    for field, (label, low, high) in _NUMBERS.items():
        if not isinstance(plan[field], int) or isinstance(plan[field], bool) or not low <= plan[field] <= high:
            raise ValueError(f"{label}须为 {low}–{high} 的整数。")
    plan["schedule_times"] = sorted(_texts(plan["schedule_times"], "巡检时间"))
    if not 1 <= len(plan["schedule_times"]) <= 24 or not all(map(_TIME.fullmatch, plan["schedule_times"])):
        raise ValueError("请设置 1–24 个巡检时间，格式为 HH:MM。")
    if plan["scope_type"] not in ("all", "groups", "targets"):
        raise ValueError("巡检范围类型无效。")
    plan["scope_refs"] = _texts(plan["scope_refs"], "巡检范围")
    if plan["scope_type"] != "all" and not plan["scope_refs"]:
        raise ValueError("请至少选择一个分组或设备。")
    metrics = _texts(plan["metrics"], "巡检指标")
    if not metrics or set(metrics) - set(METRIC_GROUPS):
        raise ValueError("请至少选择一个受支持的巡检指标。")
    plan["metrics"] = [name for name in METRIC_GROUPS if name in metrics]
    if plan["report_mode"] not in ("summary", "detailed"):
        raise ValueError("报告模式无效。")
    channels = _texts(plan["channels"], "通知渠道")
    if set(channels) - set(CHANNEL_LABELS):
        raise ValueError("包含不支持的通知渠道。")
    plan["channels"] = [name for name in CHANNEL_LABELS if name in channels]
    return plan


def _stored(plan: dict[str, Any]) -> dict[str, Any]:
    """As a row of ``snmp_inspection_plans``."""
    return {f"{name}_json" if name in _JSON_FIELDS else name: int(value) if name in _FLAGS else value for name, value in plan.items()}


def _draft_of(row: dict[str, Any]) -> dict[str, Any]:
    return {name: row[f"{name}_json"] if name in _JSON_FIELDS else bool(row[name]) if name in _FLAGS else row[name] for name in MORNING_TEMPLATE}


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """A row as the API shows it: JSON columns without their suffix, flags as booleans."""
    return {name.removesuffix("_json"): bool(value) if name in _ROW_FLAGS else value for name, value in row.items()}


def _minutes(text: str) -> int:
    hour, minute = map(int, text.split(":"))
    return hour * 60 + minute


def _example_items() -> list[dict[str, Any]]:
    """Four devices for a preview before the first run."""
    def item(name: str, status: str, conclusion: str = "", **changes: Any) -> dict[str, Any]:
        shown = {"name": name, "address": "192.0.2.10", "check_type": "snmp", "check_id": name, "group": "示例分组", "device_role": "switch"}
        return {**new_item(shown, status), "conclusion": conclusion, **changes}

    def cpu(value: float) -> dict[str, Any]:
        return {"state": "ok", "value": value, "unit": "%", "threshold": 90}

    def ports(state: str) -> dict[str, Any]:
        return {"state": "ok", "value": {"GE1/0/1": "UP", "GE1/0/24": state}, "down": ["GE1/0/24"] if state != "UP" else [], "unread": [], "missing": []}

    return [
        item("示例-核心交换机", "valid", "normal", metrics_json={"cpu": cpu(21.0), "critical_ports": ports("UP")}),
        item("示例-汇聚交换机", "valid", "warning", metrics_json={"cpu": cpu(92.0), "critical_ports": ports("UP")},
             diff_json={"comparable": True, "suspected_reboot": False, "cpu": {"previous": 80.0, "change": 12.0}}),
        item("示例-接入交换机", "valid", "abnormal", metrics_json={"cpu": cpu(18.0), "critical_ports": ports("DOWN")},
             diff_json={"comparable": True, "suspected_reboot": False, "ports": {"new_down": ["GE1/0/24"], "still_down": [], "recovered": []}}),
        item("示例-楼层交换机", "failed", error_kind="timeout", error_msg="超时（也可能是团体字错误）"),
    ]


class SnmpInspectionService:
    """Owned by ``MonitorRuntime`` as ``snmp_inspections``."""

    def __init__(self, runtime: Any, *, config_dir: Path, now: Callable[[], datetime] = datetime.now) -> None:
        self._runtime, self._database, self._now = runtime, runtime.database, now
        # Loaded once: where it cannot be stored it would be another one each time.
        self._hmac_key = load_or_create_hmac_key(config_dir)
        self._stop, self._wake, self._recovered = threading.Event(), threading.Event(), threading.Event()
        self._edit = threading.Lock()  # of plans, and of what is to be sent again
        self._threads: list[threading.Thread] = []
        self.dispatcher = ReportDispatcher(
            runtime, now=now, changed=lambda run_id: self._announce("snmp_inspection_delivery_updated", run_id), stop=self._stop)
        self.scheduler = InspectionScheduler(
            runtime, hmac_key=self._hmac_key, now=now, stop=self._stop, tell=self._tell, settle=self._settle, send=self._wake.set,
            changed=lambda run_id: self._announce("snmp_inspection_run_updated", run_id))

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._threads or self._stop.is_set():
            return
        self._threads = [threading.Thread(target=self._schedule, name="snmp-inspection-schedule", daemon=True),
                         threading.Thread(target=self._dispatch, name="snmp-inspection-dispatch", daemon=True)]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        """Before the monitor and the database are closed. Waits only briefly for devices and robots."""
        self._stop.set()
        self._wake.set()
        self.scheduler.stop()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(3.0)

    def _schedule(self) -> None:
        while not self._stop.is_set():
            try:
                if not self._recovered.is_set():
                    self.recover()
                    self._recovered.set()
                self.scheduler.tick()
            except Exception:
                _logger.exception("SNMP 巡检调度出错，稍后重试")
            self._stop.wait(TICK_SECONDS)

    def _dispatch(self) -> None:
        while not self._stop.is_set():
            if self._recovered.is_set():
                try:
                    self.dispatcher.tick()
                except Exception:
                    _logger.exception("SNMP 巡检报告投递出错，稍后重试")
            self._wake.wait(SEND_SECONDS)
            self._wake.clear()

    def recover(self) -> None:
        """After a start of the program: put in order what the last one left behind."""
        self.dispatcher.recover()
        now = self._now()
        for run in self._database.list_snmp_runs({"collection_status": "running", "limit": 500}):
            if not self.scheduler.is_active(run["run_id"]):
                self._recover_run(run, now)
        for run in self._database.list_snmp_runs({"delivery_status": "pending", "limit": 500}):
            if run["collection_status"] in ("completed", "partial"):
                self._recover_deliveries(run["run_id"], now)

    def _recover_run(self, run: dict[str, Any], now: datetime) -> None:
        window = timedelta(minutes=int(run["config_snapshot_json"].get("window_minutes") or 0))
        patch = {"collection_status": "failed", "finished_at": iso(now), "skip_reason": "程序在巡检途中退出，未完成"}
        crashed_again = run["crash_retry_count"] >= 1
        if run["trigger_kind"] != "manual" and not crashed_again and now - datetime.fromisoformat(run["scheduled_at"]) <= window:
            patch |= {"collection_status": "aborted_crash", "skip_reason": "程序在巡检途中退出，将重新巡检一次"}  # by the next tick
        elif crashed_again:
            patch["skip_reason"] = "程序连续两次在巡检途中退出，不再重试"
        self._database.finalize_snmp_run_atomic(run["run_id"], patch, [], [], [])
        self._announce("snmp_inspection_run_updated", run["run_id"])
        if crashed_again:
            self._tell(f"crash:{run['plan_id']}", f"SNMP 巡检「{run['plan_name']}」连续中断", f"{patch['skip_reason']}，请查看日志")

    def _recover_deliveries(self, run_id: str, now: datetime) -> None:
        run = self._database.get_snmp_run_detail(run_id)
        if run is None or run["deliveries"]:
            return
        snapshot = run["config_snapshot_json"]
        segments, missing = [], []
        for channel in snapshot.get("channels") or ():
            found, new = self._segments(run, channel)
            segments += found
            missing += found if new else []
        rows = delivering.new_deliveries(segments, webhook_hash=self._runtime.notifier.channel_webhook_hash, now=now,
                                         expires_at=report_expiry(run, int(snapshot.get("window_minutes") or 0)))
        patch = {} if rows else {"delivery_status": "not_sent"}
        self._database.finalize_snmp_run_atomic(run_id, patch, [], [{**s, "created_at": iso(now)} for s in missing], rows)
        self._wake.set()

    # ---------------------------------------------------------------- telling
    def _announce(self, kind: str, run_id: str) -> None:
        run = next(iter(self._runs([run_id])), None)
        if run is not None:
            self._runtime.broadcast({"type": kind, **{name: run[name] for name in (
                "run_id", "plan_id", "collection_status", "delivery_status", "summary_counts")}})

    def open_events(self) -> list[dict[str, Any]]:
        """For the health page of this computer."""
        return [{name: event[name] for name in ("rule_key", "title", "affected", "open_notified")}
                for event in self._database.list_platform_events(open_only=True, limit=500) if event["rule_key"].startswith(RULE_PREFIX)]

    def _tell(self, rule: str, title: str, text: str) -> None:
        """Only on this computer: the tray and the health page, never a robot."""
        try:
            rule = RULE_PREFIX + rule
            if not any(event["rule_key"] == rule for event in self.open_events()):
                self._database.open_platform_event(SimpleNamespace(rule_key=rule, title=title, affected=()), iso(self._now()))
            self._runtime.broadcast({"type": "platform_event", "action": "open", "rule_key": rule, "title": title})
            self._runtime._show_platform_message(title, text)
        except Exception:
            _logger.exception("无法显示 SNMP 巡检的本机提示")

    def _settle(self, rule: str) -> None:
        try:
            rule = RULE_PREFIX + rule
            if any(event["rule_key"] == rule for event in self.open_events()):
                self._database.close_platform_event(rule, iso(self._now()))
                self._runtime.broadcast({"type": "platform_event", "action": "close", "rule_key": rule, "title": ""})
        except Exception:
            _logger.exception("无法关闭 SNMP 巡检的本机提示")

    # ---------------------------------------------------------------- confirmations
    def _state(self) -> dict[str, Any]:
        return self._runtime.get_state_snapshot()

    def _status(self, target: dict[str, Any], confirmations: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return evaluate_readonly_status(target, confirmations.get(target_ref(target)), hmac_key=self._hmac_key,
                                        current_custom_profiles=list(get_custom_profiles()))

    def readonly_status(self) -> list[dict[str, Any]]:
        confirmations = self._database.list_readonly_confirmations()
        items = []
        for target in self._state()["targets"]:
            if target.get("check_type") == "snmp":
                stored = confirmations.get(target_ref(target)) or {}
                items.append({
                    "target_ref": target_ref(target), "target_key": MonitorDatabase.target_key(target), "name": target["name"],
                    "group": str(target.get("group") or "默认"), "device_role": str(target.get("device_role") or "other"),
                    "snmp_version": str(target.get("snmp_version") or "v2c"), **self._status(target, confirmations),
                    "confirmed_at": stored.get("confirmed_at"), "confirmed_by": stored.get("confirmed_by", ""), "note": stored.get("note", "")})
        return items

    def confirm_readonly(self, refs: Any, note: Any = "") -> dict[str, Any]:
        refs = _texts(refs, "设备列表")
        if not isinstance(note, str) or len(note) > 500:
            raise ValueError("备注须为不超过 500 字的文本。")
        targets = {target_ref(t): t for t in self._state()["targets"] if t.get("check_type") == "snmp"}
        if not refs or any(ref not in targets for ref in refs):
            raise ValueError("请选择仍然存在的 SNMP 设备。")
        approved = snapshot_approved_custom_profiles(list(get_custom_profiles()))
        for ref in refs:
            target = targets[ref]
            self._database.upsert_readonly_confirmation({
                "target_ref": ref, "target_key": MonitorDatabase.target_key(target), "device_role": str(target.get("device_role") or "other"),
                "credential_fingerprint": compute_credential_fingerprint(target, self._hmac_key), "approved_custom_profiles_json": approved,
                "confirmed_at": iso(self._now()), "confirmed_by": "本地管理员", "note": note.strip()})
        return {"confirmed": refs, "items": self.readonly_status()}

    def revoke_readonly(self, refs: Any) -> dict[str, Any]:
        return {"revoked": self._database.delete_readonly_confirmations(_texts(refs, "设备列表")), "items": self.readonly_status()}

    def replace_refs(self, refs: dict[str, str]) -> None:
        """Other devices have taken the place of these: the plans follow, the confirmations do not."""
        try:
            with self._edit:
                for plan in self._database.list_snmp_plans():
                    known = plan["scope_refs_json"]
                    if plan["scope_type"] == "targets" and any(ref in refs for ref in known):
                        self._database.save_snmp_plan({**plan, "scope_refs_json": [refs.get(ref, ref) for ref in known]})
                self._database.delete_readonly_confirmations(list(refs))
        except sqlite3.Error:  # the devices have been replaced already; the plans will say that theirs is gone
            _logger.exception("设备已更换，但未能更新引用它的巡检计划，请在计划中重新选择设备")

    # ---------------------------------------------------------------- plans
    def morning_template(self) -> dict[str, Any]:
        return {name: list(value) if isinstance(value, list) else value for name, value in MORNING_TEMPLATE.items()}

    def _counts(self, plan: dict[str, Any], targets: list[dict[str, Any]], confirmations: dict[str, dict[str, Any]]) -> tuple[int, int]:
        """How many devices of a plan are confirmed, and how many are not."""
        found = [target for _ref, target, problem in resolve_scope(plan, targets) if target is not None and not problem]
        confirmed = sum(self._status(target, confirmations)["status"] == "confirmed" for target in found)
        return confirmed, len(found) - confirmed

    def _shown_plans(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        targets, confirmations = self._state()["targets"], self._database.list_readonly_confirmations()
        shown = []
        for row in rows:
            eligible, unconfirmed = self._counts(row, targets, confirmations)
            slot = next_slot(row, self._now())
            shown.append({
                **_draft_of(row), **{name: row[name] for name in ("plan_id", "effective_from", "created_at", "updated_at")},
                "next_run_at": iso(slot) if slot else None, "latest_cutoff_at": iso(slot + timedelta(minutes=row["cutoff_minutes"])) if slot else None,
                "eligible_target_count": eligible, "unconfirmed_target_count": unconfirmed})
        return shown

    def _plan_row(self, plan_id: str) -> dict[str, Any]:
        row = self._database.get_snmp_plan(plan_id)
        if row is None:
            raise NotFound("巡检计划不存在或已被删除。")
        return row

    def get_plan(self, plan_id: str) -> dict[str, Any]:
        return self._shown_plans([self._plan_row(plan_id)])[0]

    def list_plans(self) -> dict[str, Any]:
        settings = self._state()["settings"]
        return {"plans": self._shown_plans(self._database.list_snmp_plans()), "channel_readiness": self._runtime.notifier.channel_readiness(),
                "daily_report_enabled": bool(settings.get("daily_report_enabled")), "daily_report_time": str(settings.get("daily_report_time") or "")}

    def _check_ready(self, plan: dict[str, Any]) -> None:
        """What a plan needs before it may be switched on: a time (every plan has one), a confirmed device, and
        robots that are set up."""
        if not self._counts(_stored(plan), self._state()["targets"], self._database.list_readonly_confirmations())[0]:
            raise ValueError("启用计划须至少包含 1 台已确认只读授权的 SNMP 设备。")
        if not plan["channels"]:
            raise ValueError("启用计划须至少勾选 1 个已配置的机器人接收渠道。")
        ready = self._runtime.notifier.channel_readiness()
        if missing := [CHANNEL_LABELS[name] for name in plan["channels"] if not ready.get(name)]:
            raise ValueError(f"以下通知渠道未启用或未配置 Webhook：{'、'.join(missing)}。")

    def _save(self, plan: dict[str, Any], before: dict[str, Any] | None) -> dict[str, Any]:
        """Switching a plan on, or giving it other times, does not reach back into the past."""
        if plan["enabled"]:
            self._check_ready(plan)
        now = iso(self._now())
        begins = before is None or plan["enabled"] and not before["enabled"] or plan["schedule_times"] != before["schedule_times_json"]
        plan_id = before["plan_id"] if before else uuid.uuid4().hex
        self._database.save_snmp_plan({
            **_stored(plan), "plan_id": plan_id, "effective_from": now if begins or before is None else before["effective_from"],
            "created_at": before["created_at"] if before else now, "updated_at": now})
        return self.get_plan(plan_id)

    def create_plan(self, draft: dict[str, Any]) -> dict[str, Any]:
        with self._edit:
            return self._save(validate_plan(draft, self.morning_template()), None)

    def update_plan(self, plan_id: str, draft: dict[str, Any]) -> dict[str, Any]:
        with self._edit:
            before = self._plan_row(plan_id)
            return self._save(validate_plan(draft, _draft_of(before)), before)

    def toggle_plan(self, plan_id: str, enabled: Any) -> dict[str, Any]:
        return self.update_plan(plan_id, {"enabled": enabled})

    def delete_plan(self, plan_id: str) -> dict[str, Any]:
        with self._edit:
            if not self._database.delete_snmp_plan(plan_id):
                raise NotFound("巡检计划不存在或已被删除。")
        for kind in ("empty", "crash", "error"):
            self._settle(f"{kind}:{plan_id}")
        return {"deleted": True, "plan_id": plan_id}

    def check_conflict(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Hints before a plan is saved; none of them forbids it."""
        plan, state = validate_plan(draft, self.morning_template()), self._state()
        settings, message = state["settings"], ""
        report_time = str(settings.get("daily_report_time") or "")
        ready = self._runtime.notifier.channel_readiness()
        if settings.get("daily_report_enabled") and _TIME.fullmatch(report_time) and any(ready.get(name) for name in plan["channels"]):
            apart = [abs(_minutes(text) - _minutes(report_time)) for text in plan["schedule_times"]]
            if any(min(gap, 24 * 60 - gap) <= SAME_TIME_MINUTES for gap in apart):
                message = f"原综合日报已设在每天 {report_time} 发送，与本计划时间相近且使用相同机器人，群内会先后收到两份报告。"
        eligible, unconfirmed = self._counts(_stored(plan), state["targets"], self._database.list_readonly_confirmations())
        seconds = math.ceil(eligible / WORKERS) * SECONDS_PER_DEVICE
        too_long = seconds > plan["cutoff_minutes"] * 60
        return {
            "conflict": bool(message), "conflict_message": message, "capacity_warning": too_long,
            "capacity_message": (f"{eligible} 台设备以 {WORKERS} 台并发采集，预计约需 {math.ceil(seconds / 60)} 分钟，超过 {plan['cutoff_minutes']} 分钟的"
                                 "截止时间，部分设备可能未完成；建议延长截止时间或拆分计划。") if too_long else "",
            "eligible_target_count": eligible, "unconfirmed_target_count": unconfirmed, "estimated_seconds": seconds}

    # ---------------------------------------------------------------- what is done by hand
    def run_now(self, plan_id: str, *, send_after: Any = False) -> dict[str, Any]:
        if not isinstance(send_after, bool):
            raise ValueError("字段 send_after 必须是布尔值。")
        plan = self._plan_row(plan_id)
        if self._runtime.monitor.is_paused:
            raise Conflict("监控已暂停，恢复监控后才能巡检。")
        run_id = self.scheduler.start_run(plan, trigger="manual", send=send_after)
        if run_id is None:
            raise Conflict("该计划正在巡检，请稍后再试。")
        return {"run_id": run_id, "collection_status": "running"}

    def preview(self, plan_id: str, *, run_id: Any = None, report_mode: Any = None, hide_address: Any = None) -> dict[str, Any]:
        """The report of a stored run (the last one, if none is named), or of an example. Asks nobody."""
        plan = self._plan_row(plan_id)
        if report_mode not in (None, "summary", "detailed"):
            raise ValueError("报告模式无效。")
        if hide_address is not None and not isinstance(hide_address, bool):
            raise ValueError("字段 hide_address 必须是布尔值。")
        if run_id is None:
            last = next((run for run in self._database.list_snmp_runs({"plan_id": plan_id}) if run["summary_counts_json"].get("planned")), None)
            run = self._database.get_snmp_run_detail(last["run_id"]) if last else None
        else:
            run = self._database.get_snmp_run_detail(str(run_id))
            if run is None or run["plan_id"] != plan_id:
                raise NotFound("巡检记录不存在或已被清理。")
            if run["collection_status"] == "running":
                raise Conflict("巡检尚未完成，请稍后再预览。")
        simulated = run is None
        if run is None:
            now = iso(self._now())
            run = {"run_id": None, "plan_name": plan["name"], "slot_time": plan["schedule_times_json"][0], "plan_date": now[:10], "started_at": now,
                   "finished_at": now, "config_snapshot_json": {"scope_label": "示例数据"}, "items": _example_items()}
        mode, counts = report_mode or plan["report_mode"], compute_summary_counts(run["items"])
        segments = render_report_segments(
            run, run["items"], channel="preview", report_mode=mode, max_segments=plan["max_segments_per_batch"],
            hide_address=bool(plan["hide_address"]) if hide_address is None else hide_address)
        return {"mode": decide_delivery_mode(counts, report_mode=mode, send_when_all_normal=bool(plan["send_when_all_normal"])),
                "simulated": simulated, "run_id": run["run_id"], "summary_counts": counts, "segments": segments}

    def test_push(self, channels: Any, plan_name: Any = "") -> dict[str, Any]:
        """A message that says that it is a test. Asks no device."""
        channels = self._channels(channels)
        name = re.sub(r"[\s<>\[\]()*`]+", " ", str(plan_name or ""))[:60].strip()
        text = (f"# 【模拟测试】网哨 SNMP 巡检{f' · {name}' if name else ''}\n这是一条测试消息，用于确认机器人可以收到巡检报告，不含任何设备数据。\n"
                f"发送时间 {iso(self._now()).replace('T', ' ')}")
        results = []
        for channel in channels:
            outcome = self._runtime.notifier.send_channel_detailed(channel, text, priority="report", log_kind="other")
            results.append({"channel": channel, "label": CHANNEL_LABELS[channel], "state": outcome.state,
                            "error": "" if outcome.state == "sent" else outcome.error or "发送失败"})
        return {"results": results}

    @staticmethod
    def _channels(channels: Any) -> list[str]:
        names = _texts(channels, "通知渠道")
        if not names or set(names) - set(CHANNEL_LABELS):
            raise ValueError("请选择受支持的通知渠道。")
        return names

    def _segments(self, run: dict[str, Any], channel: str) -> tuple[list[dict[str, Any]], bool]:
        """The stored report of a run for a channel; for a channel it had none for, made from its stored
        results, and True."""
        names = ("report_mode", "channel", "segment_index", "segment_total", "title", "content_markdown")
        stored = [{name: segment[name] for name in names} for segment in run["reports"] if segment["channel"] == channel]
        if stored:
            return stored, False
        return render_report_segments(
            run, run["items"], channel=channel, report_mode=run["report_mode"], hide_address=bool(run["hide_address"]),
            max_segments=int(run["config_snapshot_json"].get("max_segments") or 6)), True

    def resend(
        self, run_id: str, *, channels: Any = None, failed_only: Any = False, include_unknown: Any = False, confirm_webhook_change: Any = False,
    ) -> dict[str, Any]:
        """Send a stored report again, marked as an old one. What is still on its way is not sent twice, and
        what may have arrived only with ``include_unknown``."""
        if not all(isinstance(flag, bool) for flag in (failed_only, include_unknown, confirm_webhook_change)):
            raise ValueError("补发选项必须是布尔值。")
        with self._edit:
            run = self._database.get_snmp_run_detail(run_id)
            if run is None:
                raise NotFound("巡检记录不存在或已被清理。")
            if run["collection_status"] == "running":
                raise Conflict("巡检尚未完成，暂时不能补发。")
            if not run["summary_counts_json"].get("valid"):
                raise ValueError("该批次没有有效的采集结果，不能发送到群。")
            rows = self._database.list_snmp_deliveries(run_ids=[run_id])
            names = self._channels(channels if channels is not None else run["config_snapshot_json"].get("channels") or [])
            states, last_hash = delivering.segment_states(rows), {row["channel"]: row["webhook_hash"] for row in rows}
            notifier, now = self._runtime.notifier, self._now()
            ready = notifier.channel_readiness()
            wanted, new, unclear, busy = [], [], False, False
            for channel in names:
                segments, made = self._segments(run, channel)
                chosen = []
                for segment in segments:
                    state = states.get((channel, segment["segment_index"]))
                    busy |= state == "pending"
                    unclear |= state == "unknown" and not include_unknown
                    if state == "failed" or state == "unknown" and include_unknown or state in (None, "sent") and not failed_only:
                        chosen.append(segment)
                if chosen and not ready.get(channel):
                    raise ValueError(f"通知渠道「{CHANNEL_LABELS[channel]}」未启用或未配置 Webhook。")
                wanted += chosen
                new += segments if made and chosen else []
            if not wanted:
                raise Conflict("报告正在发送，请等待本次发送结束。") if busy else ValueError(
                    "送达不明的分段需要确认后才能补发。" if unclear else "没有需要补发的分段。")
            result = {"run_id": run_id, "send_batch_id": "", "queued": 0, "webhook_changed_channels": [], "requires_confirm": False}
            changed = [name for name in dict.fromkeys(segment["channel"] for segment in wanted)
                       if name in last_hash and last_hash[name] != notifier.channel_webhook_hash(name)]
            if changed and not confirm_webhook_change:
                return {**result, "webhook_changed_channels": changed, "requires_confirm": True}
            deliveries = delivering.new_deliveries(
                wanted, webhook_hash=notifier.channel_webhook_hash, expires_at=now + RESEND_FOR, now=now, resend=True)
            self._database.finalize_snmp_run_atomic(
                run_id, {"delivery_status": "pending"}, [], [{**segment, "created_at": iso(now)} for segment in new], deliveries)
        self._announce("snmp_inspection_delivery_updated", run_id)
        self._wake.set()
        return {**result, "send_batch_id": deliveries[0]["send_batch_id"], "queued": len(deliveries), "webhook_changed_channels": changed}

    # ---------------------------------------------------------------- runs
    def _shown_run(self, run: dict[str, Any], deliveries: list[dict[str, Any]]) -> dict[str, Any]:
        return {**_public(run), "summary_counts": {**compute_summary_counts([]), **run["summary_counts_json"]},
                "delivery_summary": delivering.delivery_summary(deliveries)}

    def _runs(self, run_ids: list[str]) -> list[dict[str, Any]]:
        found = [run for run_id in run_ids if (run := self._database.get_snmp_run_detail(run_id)) is not None]
        return [self._shown_run({name: value for name, value in run.items() if name not in ("items", "reports", "deliveries")}, []) for run in found]

    def list_runs(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        runs = self._database.list_snmp_runs(filters)
        deliveries: dict[str, list[dict[str, Any]]] = {}
        for row in self._database.list_snmp_deliveries(run_ids=[run["run_id"] for run in runs]):
            deliveries.setdefault(row["run_id"], []).append(row)
        return [self._shown_run(run, deliveries.get(run["run_id"], [])) for run in runs]

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self._database.get_snmp_run_detail(run_id)
        if run is None:
            raise NotFound("巡检记录不存在或已被清理。")
        items = [{**_public(item), "tags": [TAG_NAMES.get(tag, tag) for tag in item["tags_json"]]} for item in run.pop("items")]
        reports, deliveries = run.pop("reports"), run.pop("deliveries")
        return {**self._shown_run(run, self._database.list_snmp_deliveries(run_ids=[run_id])), "items": items, "reports": reports,
                "deliveries": [_public(row) for row in deliveries]}
