"""When the SNMP inspections run, and how a run goes.

A run belongs to a slot: a plan, a day and a time. The database lets only one run have a slot, so whatever
happens (a second tick, a restart, a clock that is set back) a slot is not done twice, except once more
after a crash and once after a pause. The time limit goes by the monotonic clock; the wall clock is only
for the slots and for what is shown.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from app.core.snmp_inspection.collector import collect_target_inspection, cutoff_item, new_item, target_ref
from app.core.snmp_inspection.dispatcher import iso, new_deliveries
from app.core.snmp_inspection.report_builder import (
    attach_yesterday_diffs, compute_summary_counts, decide_delivery_mode, render_report_segments,
)
from app.core.snmp_profiles import get_custom_profiles

_logger = logging.getLogger("network_monitor.snmp_inspection")

WORKERS = 6
ON_TIME = timedelta(minutes=2)  # later than this it is a catch-up
CUTOFF_GRACE_SECONDS = 5.0  # for the devices that notice the cutoff themselves
SEND_AT_LEAST = timedelta(minutes=30)  # how long a report may be tried, even at the end of the catch-up window
NOT_TAKEN = ("aborted_crash", "skipped_paused")  # a slot with nothing but such runs is still free
THRESHOLDS = ("snmp_cpu_threshold", "snmp_mem_threshold", "snmp_disk_threshold", "snmp_temp_threshold", "snmp_port_error_threshold",
              "snmp_ddm_low_rx_dbm", "snmp_hardware_alert_enabled")


def resolve_scope(plan: dict[str, Any], targets: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any] | None, str]]:
    """The devices of a plan as (ref, target, why it cannot be inspected). Chosen ones stay on the list
    when they are gone or switched off; of all others only those that are monitored count."""
    devices = {target_ref(target): target for target in targets if target.get("check_type") == "snmp"}
    if plan["scope_type"] == "targets":
        return [(ref, devices.get(ref), "目标不存在" if ref not in devices else "" if devices[ref].get("enabled", True) else "目标已停用")
                for ref in dict.fromkeys(plan["scope_refs_json"])]
    groups = set(plan["scope_refs_json"])
    return [(ref, target, "") for ref, target in devices.items()
            if target.get("enabled", True) and (plan["scope_type"] == "all" or str(target.get("group") or "默认") in groups)]


def scope_label(plan: dict[str, Any]) -> str:
    refs = plan["scope_refs_json"]
    if plan["scope_type"] == "groups":
        return "、".join(refs[:3]) + (f" 等 {len(refs)} 个分组" if len(refs) > 3 else "")
    return "指定设备" if plan["scope_type"] == "targets" else "全部设备"


def _at(day: datetime, slot: str) -> datetime:
    hour, minute = map(int, slot.split(":"))
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def next_slot(plan: dict[str, Any], now: datetime) -> datetime | None:
    if not plan["enabled"]:
        return None
    return min((slot for day in (now, now + timedelta(days=1)) for time_ in plan["schedule_times_json"] if (slot := _at(day, time_)) > now),
               default=None)


def _window(plan: dict[str, Any]) -> timedelta:
    return max(ON_TIME, timedelta(minutes=plan["catchup_window_minutes"])) if plan["catchup_enabled"] else ON_TIME


def report_expiry(run: dict[str, Any], window_minutes: int) -> datetime:
    """Until when a report is worth sending without anybody asking."""
    finished = datetime.fromisoformat(run["finished_at"])
    begun = datetime.fromisoformat(run.get("scheduled_at") or run["started_at"])
    return max(begun + timedelta(minutes=window_minutes), finished + SEND_AT_LEAST)


class _WhileRunning:
    """A ticket that is also worthless once the program ends."""

    def __init__(self, ticket: Any, stop: threading.Event) -> None:
        self._ticket, self._stop = ticket, stop

    def is_current(self) -> bool:
        return not self._stop.is_set() and self._ticket.is_current()

    @contextmanager
    def hold(self) -> Iterator[bool]:
        with self._ticket.hold() as valid:
            yield valid and not self._stop.is_set()


class InspectionScheduler:
    """``changed``: called with a run whose state has changed. ``tell``/``settle``: open and close an event
    that is only shown on this computer. ``send``: there is something to send."""

    def __init__(
        self, runtime: Any, *, hmac_key: bytes, now: Callable[[], datetime], stop: threading.Event, changed: Callable[[str], None],
        tell: Callable[[str, str, str], None], settle: Callable[[str], None], send: Callable[[], None],
    ) -> None:
        self._runtime, self._database, self._hmac_key = runtime, runtime.database, hmac_key
        self._now, self._stop = now, stop
        self._changed, self._tell, self._settle, self._send = changed, tell, settle, send
        self._lock = threading.Lock()
        self._batches: dict[str, tuple[str, threading.Thread]] = {}  # run id: plan id, thread
        self._pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="snmp-inspection")

    # ---------------------------------------------------------------- when
    def tick(self) -> None:
        """Deal with every slot that is due. Slots from before the plan was switched on, or got them, never are."""
        monitor = self._runtime.monitor
        if not monitor.should_run or monitor.is_in_wake_grace():
            return
        now = self._now()
        for plan in self._database.list_snmp_plans():
            if not plan["enabled"]:
                continue
            days = [now - timedelta(days=1), now]
            due = [slot for day in days for text in plan["schedule_times_json"] if (slot := _at(day, text)) <= now and iso(slot) >= plan["effective_from"]]
            if not due:
                continue
            known = self._database.list_snmp_runs({
                "plan_id": plan["plan_id"], "date_from": days[0].date().isoformat(), "date_to": now.date().isoformat(), "limit": 500})
            for slot in due:
                self._deal_with(plan, slot, now, [
                    run for run in known if run["trigger_kind"] != "manual"
                    and (run["plan_date"], run["slot_time"]) == (slot.date().isoformat(), slot.strftime("%H:%M"))])

    def _deal_with(self, plan: dict[str, Any], slot: datetime, now: datetime, runs: list[dict[str, Any]]) -> None:
        states = [run["collection_status"] for run in runs]
        if any(state not in NOT_TAKEN for state in states):
            return
        late = now - slot
        if late > _window(plan):
            if "skipped_paused" not in states:
                self._note(plan, slot, "missed", "程序未运行或电脑休眠，已超过补采时间")
        elif self._runtime.monitor.is_paused:
            if "skipped_paused" not in states:
                self._note(plan, slot, "skipped_paused", "监控已暂停")
        elif not self.is_busy(plan["plan_id"]):
            crashes = [run["crash_retry_count"] + 1 for run in runs if run["collection_status"] == "aborted_crash"]
            self.start_run(plan, trigger="scheduled" if late <= ON_TIME else "catchup", slot=slot, crash_retry_count=max(crashes, default=0))

    def _row(self, plan: dict[str, Any], slot: datetime | None, trigger: str, send: bool) -> dict[str, Any]:
        now = self._now()
        settings = self._runtime.get_state_snapshot()["settings"]
        return {
            "run_id": uuid.uuid4().hex, "plan_id": plan["plan_id"], "plan_name": plan["name"], "trigger_kind": trigger,
            "plan_date": (slot or now).date().isoformat(), "slot_time": slot.strftime("%H:%M") if slot else "",
            "scheduled_at": iso(slot) if slot else None, "started_at": iso(now), "cutoff_at": iso(now + timedelta(minutes=plan["cutoff_minutes"])),
            "purge_after": iso(now + timedelta(days=plan["retention_days"])), "collection_status": "running", "delivery_status": "not_sent",
            "report_mode": plan["report_mode"], "hide_address": plan["hide_address"], "send_on_complete": int(send),
            "config_snapshot_json": {
                "scope_type": plan["scope_type"], "scope_label": scope_label(plan), "metrics": plan["metrics_json"], "channels": plan["channels_json"],
                "max_segments": plan["max_segments_per_batch"], "send_when_all_normal": bool(plan["send_when_all_normal"]),
                "window_minutes": int(_window(plan).total_seconds() // 60), "thresholds": {name: settings.get(name) for name in THRESHOLDS}},
        }

    def _note(self, plan: dict[str, Any], slot: datetime, status: str, reason: str) -> None:
        row = {**self._row(plan, slot, "scheduled", True), "collection_status": status, "skip_reason": reason}
        if self._database.claim_snmp_run({**row, "finished_at": row["started_at"]}):
            self._changed(row["run_id"])

    # ---------------------------------------------------------------- how
    def is_busy(self, plan_id: str) -> bool:
        with self._lock:
            return any(busy == plan_id for busy, _thread in self._batches.values())

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._batches

    def join(self, timeout: float) -> bool:
        """Wait for the runs that are going on; whether all of them have ended."""
        end = time.monotonic() + timeout
        with self._lock:
            threads = [thread for _plan, thread in self._batches.values()]
        for thread in threads:
            thread.join(max(0.0, end - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)

    def stop(self) -> None:
        """What is going on is left as it is, for ``recover`` at the next start."""
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.join(3.0)

    def start_run(
        self, plan: dict[str, Any], *, trigger: str, slot: datetime | None = None, send: bool = True, crash_retry_count: int = 0,
    ) -> str | None:
        """Begin a run in a thread of its own; None if somebody else has the slot or the program ends."""
        run = {**self._row(plan, slot, trigger, send), "crash_retry_count": crash_retry_count}
        deadline = time.monotonic() + plan["cutoff_minutes"] * 60
        with self._lock:
            if self._stop.is_set() or any(busy == plan["plan_id"] for busy, _thread in self._batches.values()):
                return None
            if not self._database.claim_snmp_run(run):
                return None
            thread = threading.Thread(target=self._run, args=(plan, run, deadline), name="snmp-inspection-run", daemon=True)
            self._batches[run["run_id"]] = plan["plan_id"], thread
            self._changed(run["run_id"])
            thread.start()
        return run["run_id"]

    def _run(self, plan: dict[str, Any], run: dict[str, Any], deadline: float) -> None:
        try:
            items = self._collect(plan, deadline)
            if items is not None:
                self._finish(plan, run, items)
        except Exception:
            _logger.exception("SNMP 巡检「%s」执行失败", plan["name"])
            if not self._stop.is_set():  # else it is done again at the next start
                self._give_up(plan, run)
        finally:
            with self._lock:
                self._batches.pop(run["run_id"], None)

    def _give_up(self, plan: dict[str, Any], run: dict[str, Any]) -> None:
        try:
            self._database.finalize_snmp_run_atomic(
                run["run_id"], {"collection_status": "failed", "skip_reason": "程序内部错误，详见日志", "finished_at": iso(self._now())}, [], [], [])
            self._changed(run["run_id"])
            self._tell(f"error:{plan['plan_id']}", f"SNMP 巡检「{plan['name']}」执行失败", "结果未能保存，请查看日志")
        except Exception:  # it stays "running", and is dealt with at the next start
            _logger.exception("无法保存 SNMP 巡检的失败状态")

    def _collect(self, plan: dict[str, Any], deadline: float) -> list[dict[str, Any]] | None:
        """A row for every device, whatever it does; None if the program ends."""
        state = self._runtime.get_state_snapshot()
        items: dict[str, dict[str, Any]] = {}
        jobs: dict[Future[dict[str, Any]], tuple[str, dict[str, Any]]] = {}
        for ref, target, problem in resolve_scope(plan, state["targets"]):
            if target is None or problem:
                shown = target or {"name": ref, "address": "", "check_type": "snmp", "check_id": ref}
                items[ref] = {**new_item(shown, "skipped", error_kind="target_unavailable", error_msg=problem), "target_ref": ref}
                continue
            # All of them now: what is paused or changed while a device waits for its turn counts, too.
            ticket = _WhileRunning(self._runtime.monitor.gate.issue(target, listed=True), self._stop)
            items[ref] = cutoff_item(target)
            try:
                jobs[self._pool.submit(self._ask, target, plan, state["settings"], ticket, deadline)] = ref, target
            except RuntimeError:  # the pool is closed: the program ends
                return None
        waiting = set(jobs)
        while waiting and not self._stop.is_set() and (left := deadline + CUTOFF_GRACE_SECONDS - time.monotonic()) > 0:
            waiting = wait(waiting, timeout=min(0.25, left)).not_done
        if self._stop.is_set():
            return None
        for job, (ref, target) in jobs.items():
            if job in waiting:
                job.cancel()
            elif (error := job.exception()) is not None:
                _logger.error("SNMP 巡检 %s 时出错：%s", target["name"], type(error).__name__)
                items[ref] = new_item(target, "failed", error_kind="internal", error_msg="程序内部错误，详见日志")
            else:
                items[ref] = job.result()
            items[ref]["in_maintenance"] = int(self._runtime.maintenance_of(target) is not None)
        return list(items.values())

    def _ask(self, target: dict[str, Any], plan: dict[str, Any], settings: dict[str, Any], ticket: _WhileRunning, deadline: float) -> dict[str, Any]:
        # Read when it is the device's turn: the confirmation may have been revoked since the run began.
        confirmation = self._database.list_readonly_confirmations().get(target_ref(target))
        return collect_target_inspection(
            target, plan=plan, settings=settings, confirmation=confirmation, hmac_key=self._hmac_key,
            current_custom_profiles=list(get_custom_profiles()), monitor=self._runtime.monitor, deadline_mono=deadline, gate_ticket=ticket)

    def _finish(self, plan: dict[str, Any], run: dict[str, Any], items: list[dict[str, Any]]) -> None:
        """The result, the report and what is to be sent go into the database together."""
        day_before = (datetime.fromisoformat(run["plan_date"]) - timedelta(days=1)).date().isoformat()
        items = attach_yesterday_diffs(
            items, self._database.find_previous_day_valid_items(plan["plan_id"], run["slot_time"], day_before), elapsed_seconds=None)
        counts = compute_summary_counts(items)
        now = self._now()
        run = {**run, "finished_at": iso(now)}
        reason = "" if counts["valid"] else ("范围内没有可巡检的 SNMP 设备" if not items else
                                            "全部设备被跳过" if counts["skipped"] == len(items) else "没有设备采集成功")
        mode = decide_delivery_mode(counts, report_mode=plan["report_mode"], send_when_all_normal=bool(plan["send_when_all_normal"]))
        segments = [segment for channel in ("preview", *plan["channels_json"]) for segment in render_report_segments(
            run, items, channel=channel, report_mode=plan["report_mode"], hide_address=bool(plan["hide_address"]), max_segments=plan["max_segments_per_batch"])]
        to_send: list[dict[str, Any]] = []
        delivery = "not_sent"
        if run["send_on_complete"]:
            if mode.startswith("suppressed"):
                delivery = mode
            elif plan["channels_json"]:
                delivery = "pending"
                to_send = new_deliveries(
                    [segment for segment in segments if segment["channel"] != "preview"], webhook_hash=self._runtime.notifier.channel_webhook_hash,
                    expires_at=report_expiry(run, run["config_snapshot_json"]["window_minutes"]), now=now)
        patch = {"finished_at": run["finished_at"], "delivery_status": delivery, "skip_reason": reason, "summary_counts_json": counts,
                 "collection_status": "failed" if reason else "partial" if counts["failed"] + counts["cutoff_incomplete"] else "completed"}
        for attempt in range(3):
            try:
                self._database.finalize_snmp_run_atomic(run["run_id"], patch, items, [{**s, "created_at": iso(now)} for s in segments], to_send)
                break
            except sqlite3.OperationalError:  # locked: nothing of it was stored
                if attempt == 2 or self._stop.wait(1.0):
                    raise
        self._changed(run["run_id"])
        if to_send:
            self._send()
        if run["trigger_kind"] == "manual":
            return  # whoever started it is looking
        if reason:
            self._tell(f"empty:{plan['plan_id']}", f"SNMP 巡检「{plan['name']}」没有有效结果", f"{reason}，报告未发送到群")
        else:
            for kind in ("empty", "crash", "error"):
                self._settle(f"{kind}:{plan['plan_id']}")
