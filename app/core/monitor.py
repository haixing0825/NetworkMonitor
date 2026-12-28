"""Background monitoring scheduler, daily inspection workflow, and GUI events."""
from __future__ import annotations

import logging
import math
import queue
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any

from app.core import http_check, ping_check, snmp_check, tcp_check
from app.core.alert import AlertEngine
from app.core.daily_report import build_daily_report
from app.core.identity import Triple
from app.core.maintenance_keeper import MaintenanceKeeper
from app.core.result_gate import ResultGate, Ticket
from app.core.result_kinds import INTERNAL, ensure_kind, make_result
from app.utils.database import MonitorDatabase


CHECKERS: dict[str, Callable[[str], dict[str, object]]] = {
    "tcp": tcp_check.check,
    "http": http_check.check,
}

CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
CLEANUP_RETRY_SECONDS = 60 * 60
INSPECTION_RUN_KEY = "_inspection_run_id"
TICKET_KEY = "_result_ticket"
REPORT_CHECK_INTERVAL_SECONDS = 30
LAST_REPORT_DATE_KEY = "last_daily_report_date"
LAST_BACKUP_DATE_KEY = "last_config_backup_date"
WAKE_JUMP_THRESHOLD_SECONDS = 30.0
WAKE_GRACE_SECONDS = 20.0
CHECK_WORKERS = 8
# Over how long checks that began together are spread. Below the time in which failures count as one
# (a minute for the alert for several devices, two for platform events), so that they mostly still do.
SPREAD_SECONDS = 30.0
# How often platform events are judged for what time alone changes (waits, retries).
PLATFORM_TICK_SECONDS = 5.0
REPORT_RETRY_DELAY_SECONDS = 10 * 60
REPORT_MAX_ATTEMPTS_PER_DAY = 3


def detect_sleep_resume(prev_wall: float, curr_wall: float, threshold: float = WAKE_JUMP_THRESHOLD_SECONDS) -> bool:
    """Return True when wall-clock time jumped forward, indicating OS sleep/hibernate resume."""
    return (curr_wall - prev_wall) >= threshold


def _parse_report_time(raw: str) -> tuple[int, int] | None:
    """Parse "HH:MM" into (hour, minute); return None on malformed input."""
    try:
        hour_str, minute_str = str(raw).split(":", 1)
        hour, minute = int(hour_str), int(minute_str)
    except (ValueError, AttributeError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def should_send_daily_report(
    now: datetime,
    report_time: str,
    last_sent_date: date | None,
    suppressed_today: bool,
    enabled: bool,
) -> bool:
    """Pure decision: should the daily report fire right now?

    Args:
        now: current wall-clock time.
        report_time: configured "HH:MM" send time.
        last_sent_date: date the report was last successfully sent, or None.
        suppressed_today: True when startup already passed today's time point
            (we do not back-fill a report for the day on a late boot).
        enabled: whether the daily report is enabled at all.
    """
    if not enabled:
        return False
    today = now.date()
    if last_sent_date == today:
        return False
    if suppressed_today:
        return False
    parsed = _parse_report_time(report_time)
    if parsed is None:
        return False
    hour, minute = parsed
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return now >= due


def _snmp_endpoint(target: dict[str, Any]) -> tuple[str, int] | None:
    """The device behind an SNMP target; two targets may be the same one."""
    if str(target.get("check_type", "")).lower() != "snmp":
        return None
    try:
        port = int(target.get("snmp_port") or 161)
    except (TypeError, ValueError):  # the check itself will say so; here it would end the scheduler
        port = 161
    return str(target.get("address", "")).strip().lower(), port


class MonitorEngine:
    """Schedules independent target checks in a bounded worker pool."""

    def __init__(
        self,
        targets: list[dict[str, Any]],
        database: MonitorDatabase,
        alert_engine: AlertEngine,
        event_queue: queue.Queue[dict[str, Any]],
        logger: logging.Logger,
        config_backup_callback: Any | None = None,
        maintenance: MaintenanceKeeper | None = None,
        clean_at_start: bool = False,
    ) -> None:
        self.targets = targets
        self._clean_at_start = clean_at_start
        self._cleanup_thread: threading.Thread | None = None
        self._closing = threading.Event()
        self.refuse_large: Callable[[], str] = lambda: ""  # set by whoever watches the disk
        self._backup_refused_on: date | None = None
        self.database = database
        self.alert_engine = alert_engine
        gate = getattr(alert_engine, "gate", None)
        self.gate = gate if isinstance(gate, ResultGate) else ResultGate()
        self.gate.set_targets(targets)
        self.gate.asleep = self._unnoticed_sleep
        if hasattr(self.alert_engine, "update_targets_topology"):
            self.alert_engine.update_targets_topology(targets)
        self.event_queue = event_queue
        self.logger = logger
        self._config_backup_callback = config_backup_callback
        self._stop_event: threading.Event | None = None
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._next_run: dict[str, float] = {}
        # Pause keeps the scheduler loop alive (cleanup, daily report) but stops
        # dispatching checks and the scheduled SSH config backup.
        self._paused = False
        self._paused_at: datetime | None = None
        self._pause_periods: list[list[datetime | None]] = []
        self._next_cleanup: float = 0.0
        self._inflight: set[str] = set()
        # Scheduler liveness for the platform-health page; ``clock`` is injectable for tests.
        self.clock: Callable[[], float] = time.time
        self._heartbeat: float | None = None
        self.heartbeats = 0  # for the watchdog: moves with every round, whatever the clock does
        # Keys that came due but were skipped (still in flight) or failed to submit; kept until they run.
        self._backlog: set[str] = set()
        # Keys whose running check will not count: due again as soon as it is out of the way.
        self._recheck: set[str] = set()
        # Lent to the SNMP inspection (see ``lease_target``), and the regular checks that came meanwhile.
        self._leased: set[str] = set()
        self._leased_endpoints: set[tuple[str, int]] = set()
        self._regular_waiting: set[str] = set()
        self._regular_endpoints: dict[str, tuple[str, int]] = {}  # of the SNMP checks in flight or waiting
        self._wake_grace_until: float = 0.0  # monotonic
        self._last_inspection_run_id: str | None = None
        self._last_report_date: date | None = None
        self._report_suppressed_today: bool = False
        # The day a suppression applies to; it lapses when the date changes.
        self._report_suppressed_on: date | None = None
        self._last_backup_date: date | None = None
        self._backup_suppressed_today: bool = False
        self._backup_suppressed_on: date | None = None
        self._next_report_check: float = 0.0
        # Same-day retry bookkeeping for a daily report whose webhook failed.
        self._report_attempts: int = 0
        self._report_attempts_on: date | None = None
        self._report_claimed_at: datetime | None = None
        self._backup_claimed_at: datetime | None = None
        self._report_retry_at: datetime | None = None
        # A bounded pool keeps slow HTTP checks from delaying unrelated targets.
        self._executor = ThreadPoolExecutor(max_workers=CHECK_WORKERS, thread_name_prefix="monitor-check")
        # Platform event ticks may send notifications, so they run neither on the scheduler
        # thread nor in the check pool: one worker, one tick at a time, created on first use.
        self._platform_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="platform-tick")
        self._platform_tick_running = threading.Lock()
        self._next_platform_tick: float = 0.0
        self._platform_send_requested = False
        # Held while a scheduled config backup runs (single-flight).
        self._backup_running = threading.Lock()
        self._maintenance: MaintenanceKeeper | None = None
        if maintenance is not None:
            self.use_maintenance(maintenance)
        if isinstance(alert_engine, AlertEngine):
            alert_engine.recheck = self.recheck

    def use_maintenance(self, keeper: MaintenanceKeeper) -> None:
        """The scheduler tells it the time, does the checks it asks for, and its writes in the pool."""
        def run_save(job: Callable[[], None]) -> None:
            try:
                self._executor.submit(job)
            except RuntimeError:  # shutting down: ``shutdown`` stores the rest
                pass

        keeper.recheck, keeper.run_save, self._maintenance = self.recheck, run_save, keeper

    def recheck(self, keys: Iterable[str]) -> None:
        """Check these targets now instead of when it is their turn; one that is being checked, again after that."""
        with self._lock:
            for key in keys:
                if key in self._inflight:
                    self._recheck.add(key)
                else:
                    self._next_run.pop(key, None)
        self._wake_event.set()

    def start(self) -> bool:
        """Start the scheduler, never reviving an older still-stopping thread."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                if self._stop_event and self._stop_event.is_set():
                    self.logger.warning("上一轮监控尚未退出，拒绝重复启动")
                    return False
                return True
            if self._thread is not None:
                self._stand_still()  # since stop()
                self._heartbeat = self.clock()
            self._stop_event = threading.Event()
            self._next_run.clear()
            self._next_platform_tick = 0.0
            # With clean_at_start the first cleanup comes right away, on a thread of its own.
            self._next_cleanup = 0.0 if self._clean_at_start else time.monotonic() + CLEANUP_INTERVAL_SECONDS
            self._init_daily_report_state()
            stop_event = self._stop_event
            self._wake_event.set()
            self._thread = threading.Thread(target=self._run, args=(stop_event,), name="monitor-scheduler", daemon=True)
            self._thread.start()
        self._call_alert_engine("set_platform_dispatch", self._request_platform_send)
        self.logger.info("监控引擎已启动")
        return True

    def stop(self) -> None:
        """Request scheduling shutdown without blocking the calling (HTTP or tray) thread."""
        with self._lock:
            stop_event = self._stop_event
        if stop_event is None:
            return
        stop_event.set()
        self.gate.advance()
        self._wake_event.set()
        self.logger.info("已请求停止监控引擎")

    def shutdown(self) -> None:
        """Stop scheduling and cancel queued checks during application exit."""
        self._closing.set()
        self.stop()
        self._call_alert_engine("stop_platform_events")
        self._executor.shutdown(wait=False, cancel_futures=True)
        if self._maintenance is not None:
            self._maintenance.flush()
        self._platform_executor.shutdown(wait=False, cancel_futures=True)

    def _call_alert_engine(self, name: str, *args: Any) -> None:
        method = getattr(self.alert_engine, name, None)
        if callable(method):
            method(*args)

    def _request_platform_send(self) -> bool:
        """Have the platform worker send what is due now; False when no scheduler runs."""
        if not self.is_running:
            return False
        self._platform_send_requested = True
        self._wake_event.set()
        return True

    def pause(self, now: datetime | None = None) -> None:
        """Stop dispatching checks and scheduled backups; the scheduler loop keeps running."""
        stamp = now or datetime.now()
        with self._lock:
            if self._paused:
                return
            self._paused = True
            self._paused_at = stamp
            self._pause_periods.append([stamp, None])
            # Keep only the recent periods the daily report can still mention.
            cutoff = stamp - timedelta(days=2)
            self._pause_periods = [p for p in self._pause_periods if p[1] is None or p[1] >= cutoff]
        self._stand_still()
        self.logger.info("监控已暂停（%s 起）", stamp.strftime("%Y-%m-%d %H:%M"))

    def resume(self, now: datetime | None = None) -> None:
        """Resume checks; a backup skipped while paused runs at the next scheduler tick."""
        stamp = now or datetime.now()
        # Results of checks begun before the pause, and all earlier ones, say nothing about now.
        # Before the scheduler may dispatch again, so that no new check carries the old epoch.
        if self._paused:
            self._stand_still()
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            self._paused_at = None
            if self._pause_periods and self._pause_periods[-1][1] is None:
                self._pause_periods[-1][1] = stamp
            self._next_run.clear()
        self._wake_event.set()
        self.logger.info("监控已恢复（%s）", stamp.strftime("%Y-%m-%d %H:%M"))

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def paused_at(self) -> datetime | None:
        return self._paused_at

    def paused_summary_for_date(self, day: date, now: datetime | None = None) -> str:
        """Describe the pause periods overlapping ``day``, e.g. "02:00–09:00、13:10 起至今"."""
        stamp = now or datetime.now()
        day_start = datetime.combine(day, datetime.min.time())
        day_end = day_start + timedelta(days=1)
        with self._lock:
            periods = [(p[0], p[1]) for p in self._pause_periods]
        parts: list[str] = []
        for start, end in periods:
            if start is None:
                continue
            effective_end = end or stamp
            if effective_end <= day_start or start >= day_end:
                continue
            begin = max(start, day_start).strftime("%H:%M")
            if end is None:
                parts.append(f"{begin} 起至今")
            else:
                parts.append(f"{begin}–{min(end, day_end).strftime('%H:%M')}")
        return "、".join(parts)

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._stop_event and not self._stop_event.is_set())

    @property
    def should_run(self) -> bool:
        """Started and not stopped, even if the scheduler thread is no longer alive. Takes no lock."""
        stop_event = self._stop_event
        return stop_event is not None and not stop_event.is_set()

    @property
    def last_inspection_run_id(self) -> str | None:
        """Expose the latest persisted web checklist to the GUI safely."""
        with self._lock:
            return self._last_inspection_run_id

    def update_targets(self, targets: list[dict[str, Any]], renames: dict[Triple, Triple] | None = None) -> None:
        """Replace the scheduler's targets after GUI configuration is saved."""
        self.gate.set_targets(targets)
        # Before the first check under a new name can bring a result.
        if hasattr(self.alert_engine, "update_targets_topology"):
            self.alert_engine.update_targets_topology(targets, *([renames] if renames else []))
        with self._lock:
            self.targets = targets
            self._next_run.clear()
            self._backlog &= {MonitorDatabase.target_key(t) for t in targets}
            for key in self._regular_waiting - {MonitorDatabase.target_key(t) for t in targets if t.get("enabled", True)}:
                self._regular_waiting.discard(key)  # its check will not come any more
                self._regular_endpoints.pop(key, None)
                self._recheck.discard(key)
        self._wake_event.set()

    def check_now(self, target_name: str | None = None, check_type: str | None = None) -> int:
        """Queue matching immediate checks without blocking the calling (HTTP or tray) thread.

        A target already being checked is deliberately skipped. This prevents a
        repeated button click or a scheduled run from piling up duplicate HTTP
        requests for the same device.
        """
        with self._lock:
            candidates = [
                item.copy()
                for item in self.targets
                if item.get("enabled", True)
                and (target_name is None or item.get("name") == target_name)
                and (check_type is None or str(item.get("check_type", "")).lower() == check_type.lower())
            ]
        return len(self._queue_checks(candidates, None))

    def check_websites_now(self) -> int:
        """Start a persisted daily checklist for all enabled HTTP targets."""
        with self._lock:
            candidates = [
                item.copy()
                for item in self.targets
                if str(item.get("check_type", "")).lower() == "http" and item.get("enabled", True)
            ]
        reserved = self._reserve_targets(candidates)
        if not reserved:
            return 0

        run_id: str | None = None
        create_run = getattr(self.database, "create_inspection_run", None)
        if callable(create_run):
            try:
                run_id = str(create_run(reserved, inspection_type="website"))
                with self._lock:
                    self._last_inspection_run_id = run_id
                self.event_queue.put({
                    "event": "inspection_started", "run_id": run_id, "total": len(reserved), "retry": False,
                })
            except Exception as error:
                self.logger.exception("创建每日网页巡检批次失败，仍继续执行本次检测")
                self.event_queue.put({"event": "inspection_error", "message": f"无法保存巡检批次：{error}"})

        return len(self._submit_reserved_checks(reserved, None, run_id))

    def retry_inspection_failures(self, run_id: str | None = None) -> int:
        """Recheck only the targets currently failed in the latest daily run."""
        run_id = run_id or self.last_inspection_run_id
        if not run_id:
            return 0
        try:
            failures = self.database.get_inspection_failures(run_id)
        except Exception as error:
            self.logger.exception("读取网页巡检失败项失败")
            self.event_queue.put({"event": "inspection_error", "message": f"无法读取失败项：{error}"})
            return 0
        if not failures:
            return 0

        with self._lock:
            target_by_key = {MonitorDatabase.target_key(target): target.copy() for target in self.targets}
        candidates = [target_by_key[item["target_key"]] for item in failures if item["target_key"] in target_by_key]
        reserved = self._reserve_targets(candidates)
        if not reserved:
            return 0

        try:
            retried = self.database.prepare_inspection_retry(
                run_id, [MonitorDatabase.target_key(target) for target in reserved]
            )
            if retried != len(reserved):
                self.logger.warning("巡检失败项重测准备数异常：预留 %d，实际 %d", len(reserved), retried)
            if not retried:
                self._release_targets(reserved)
                return 0
            summary = self.database.get_inspection_run(run_id)
        except Exception as error:
            self._release_targets(reserved)
            self.logger.exception("准备网页巡检失败项重测失败")
            self.event_queue.put({"event": "inspection_error", "message": f"无法准备失败项重测：{error}"})
            return 0

        with self._lock:
            self._last_inspection_run_id = run_id
        self.event_queue.put({
            "event": "inspection_started", "run_id": run_id,
            "total": summary["total"] if summary else len(reserved), "retry": True,
        })
        return len(self._submit_reserved_checks(reserved, None, run_id))

    def _reserve_targets(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Atomically claim non-running targets before creating task futures."""
        reserved: list[dict[str, Any]] = []
        with self._lock:
            for target in candidates:
                key = MonitorDatabase.target_key(target)
                if key in self._inflight:
                    self.logger.debug("跳过已在检测中的目标：%s", key)
                    continue
                endpoint = _snmp_endpoint(target)
                if endpoint is not None:
                    self._regular_endpoints[key] = endpoint
                if key in self._leased or endpoint in self._leased_endpoints:
                    self._recheck.add(key)  # as soon as the inspection gives it back
                    self._regular_waiting.add(key)
                    continue
                self._regular_waiting.discard(key)
                self._inflight.add(key)
                reserved.append(target)
        return reserved

    def _release_targets(self, targets: list[dict[str, Any]]) -> None:
        with self._lock:
            for target in targets:
                key = MonitorDatabase.target_key(target)
                self._inflight.discard(key)
                self._regular_endpoints.pop(key, None)
                if key in self._recheck:
                    self._recheck.discard(key)
                    self._next_run.pop(key, None)
                self._backlog.discard(key)

    @contextmanager
    def lease_target(self, target: dict[str, Any], *, timeout_s: float = 5.0, poll_interval_s: float = 0.2) -> Iterator[bool]:
        """Borrow a device for the SNMP inspection; yields whether it was given, and always gives it back.

        Meanwhile no regular check asks the target, nor another target at the same address and port.
        One that comes due, or that somebody asks for, is made up for right after, and the inspection
        waits until it has run before it may borrow the device again. False after ``timeout_s``, or when
        the program ends.

        The lock is only held to look at the sets. Never call the runtime or the database with it: the
        runtime calls this engine while it holds its own lock.
        """
        key, endpoint = MonitorDatabase.target_key(target), _snmp_endpoint(target)
        limit = time.monotonic() + timeout_s
        got = False
        while not self._closing.is_set():
            with self._lock:
                got = self._may_lease(key, endpoint)
                if got:
                    self._leased.add(key)
                    if endpoint is not None:
                        self._leased_endpoints.add(endpoint)
            left = limit - time.monotonic()
            if got or left <= 0:
                break
            self._closing.wait(min(max(0.001, poll_interval_s), left))
        try:
            yield got
        finally:
            if got:
                self._end_lease(key, endpoint)

    def _may_lease(self, key: str, endpoint: tuple[str, int] | None) -> bool:
        """The lock is held."""
        if key in self._leased or endpoint in self._leased_endpoints:
            return False
        # While nothing is scheduled the waiting checks do not come; the next start or the end of the
        # pause makes everything due.
        stopped = self._stop_event is not None and self._stop_event.is_set()
        regular = self._inflight if self._paused or stopped else self._inflight | self._regular_waiting
        return key not in regular and (
            endpoint is None or all(self._regular_endpoints.get(other) != endpoint for other in regular))

    def _end_lease(self, key: str, endpoint: tuple[str, int] | None) -> None:
        with self._lock:
            self._leased.discard(key)
            if endpoint is not None:
                self._leased_endpoints.discard(endpoint)
            for waiting in self._regular_waiting & self._recheck:
                if waiting not in self._leased and self._regular_endpoints.get(waiting) not in self._leased_endpoints:
                    self._recheck.discard(waiting)
                    self._next_run.pop(waiting, None)
        self._wake_event.set()

    def is_in_wake_grace(self) -> bool:
        """Whether the computer has just woken up and its network may not be ready; also when the
        scheduler has not noticed the sleep yet."""
        return time.monotonic() < self._wake_grace_until or self._unnoticed_sleep() is not None

    def _queue_checks(
        self, candidates: list[dict[str, Any]], stop_event: threading.Event | None, inspection_run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._submit_reserved_checks(self._reserve_targets(candidates), stop_event, inspection_run_id)

    def _submit_reserved_checks(
        self, targets: list[dict[str, Any]], stop_event: threading.Event | None, inspection_run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        submitted: list[dict[str, Any]] = []
        for target in targets:
            task_target = {**target, TICKET_KEY: self.gate.issue(target, listed=True)}
            if inspection_run_id:
                task_target[INSPECTION_RUN_KEY] = inspection_run_id
            try:
                future = self._executor.submit(self._check_target, task_target, stop_event)
            except Exception:
                self._release_targets([target])
                self.logger.exception("提交检测任务失败：%s", target.get("name", "未知"))
                continue

            callback = getattr(future, "add_done_callback", None)
            if callable(callback):
                callback(lambda _future, item=target: self._release_targets([item]))
            submitted.append(target)
        return submitted

    def health(self) -> dict[str, Any]:
        """Scheduler liveness: last loop heartbeat, checks in flight, and the due-but-unsubmitted backlog."""
        with self._lock:
            heartbeat, in_flight, backlog = self._heartbeat, len(self._inflight), len(self._backlog)
        if heartbeat is None:
            return {"heartbeat_at": None, "heartbeat_age_s": None, "in_flight": in_flight, "due_backlog": backlog}
        return {
            "heartbeat_at": datetime.fromtimestamp(heartbeat).isoformat(timespec="seconds"),
            "heartbeat_age_s": round(max(0.0, self.clock() - heartbeat), 1),
            "in_flight": in_flight,
            "due_backlog": backlog,
        }

    def _run(self, stop_event: threading.Event) -> None:
        last_wall = time.time()
        while not stop_event.is_set():
            now = time.monotonic()
            curr_wall = time.time()
            if detect_sleep_resume(last_wall, curr_wall):
                self._wake_grace_until = now + WAKE_GRACE_SECONDS
                self.logger.info("检测到系统休眠唤醒，延迟 %.0f 秒恢复检测以等待网卡就绪", WAKE_GRACE_SECONDS)
                self._stand_still()  # before the heartbeat, which is how others see the sleep
                with self._lock:
                    self._next_run.clear()  # all are due anyway, and are spread anew
            last_wall = curr_wall
            self._heartbeat = self.clock()
            self.heartbeats += 1

            if now >= self._next_cleanup:
                self._next_cleanup = now + CLEANUP_INTERVAL_SECONDS
                # Not in the pool: it can take minutes, and the checks need their workers.
                self._cleanup_thread = threading.Thread(target=self._run_cleanup, name="history-cleanup", daemon=True)
                self._cleanup_thread.start()
            if now >= self._next_report_check:
                self._next_report_check = now + REPORT_CHECK_INTERVAL_SECONDS
                self._check_daily_report_due()
                self._check_config_backup_due()
            if now >= self._wake_grace_until:
                self._tick_platform_if_due(now)
            if now >= self._wake_grace_until and not self._paused:
                if self._maintenance is not None:
                    self._maintenance.tick()
                with self._lock:
                    due_targets = self._due(now)
                submitted = self._queue_checks(due_targets, stop_event)
                submitted_keys = {MonitorDatabase.target_key(t) for t in submitted}
                with self._lock:
                    self._backlog |= {MonitorDatabase.target_key(t) for t in due_targets} - submitted_keys
                    self._backlog -= submitted_keys
            self._wake_event.wait(timeout=0.3)
            self._wake_event.clear()

    def _due(self, now: float) -> list[dict[str, Any]]:
        """Copies of the targets to check now, and when each is next; the lock is held.

        At the start, after a pause and after a change of the targets everything is due at once.
        With one interval for all it would stay so, and in every round the last checks would wait
        for all others. So the first gap is shorter, by a different part for each. From then on each
        counts from when it was planned, not from when somebody looked: otherwise all that were found
        in the same look would stay together, and after some days nothing would be left of it."""
        due = [(AlertEngine._key(target), target) for target in self.targets if target.get("enabled", True)]
        due = [(key, target) for key, target in due if now >= self._next_run.get(key, 0)]
        new = sum(key not in self._next_run for key, _target in due)
        # With a threshold of one a device is judged at once by what is known of the one above it;
        # that must be as fresh as possible.
        spread = new > CHECK_WORKERS and self._failure_threshold() > 1
        for n, (key, target) in enumerate(due):
            interval = max(1, int(target.get("interval", 60)))
            earlier = 0.0
            if spread and key not in self._next_run:
                # Multiples of the golden ratio: also neighbours in the list, which are often of
                # one kind, lie far apart.
                earlier = min(interval / 2, SPREAD_SECONDS) * (n * 0.6180339887 % 1)
            planned = self._next_run.get(key, now) + interval - earlier
            if planned < now + interval / 2 and not earlier:  # held up: leave rounds out, at least half a gap
                planned += math.ceil((now + interval / 2 - planned) / interval) * interval
            self._next_run[key] = planned
        return [target.copy() for _key, target in due]

    def _failure_threshold(self) -> int:
        try:
            return int(self.alert_engine.settings.get("failure_threshold", 3))
        except (AttributeError, TypeError, ValueError):
            return 3

    def _tick_platform_if_due(self, now: float) -> None:
        """Hand the timed platform event check to its worker, also when there is something to send;
        skipped while the last one still runs."""
        tick = getattr(self.alert_engine, "tick_platform_events", None)
        if not callable(tick) or (now < self._next_platform_tick and not self._platform_send_requested):
            return
        if now >= self._next_platform_tick:
            self._next_platform_tick = now + PLATFORM_TICK_SECONDS
        if not self._platform_tick_running.acquire(blocking=False):
            return
        self._platform_send_requested = False
        try:
            self._platform_executor.submit(self._run_platform_tick, tick, not self._paused)
        except RuntimeError:  # shutting down
            self._platform_tick_running.release()

    def _run_platform_tick(self, tick: Callable[..., None], evaluate: bool) -> None:
        try:
            tick(evaluate=evaluate)
        except Exception:
            self.logger.exception("平台事件定时检查失败")
        finally:
            self._platform_tick_running.release()

    def _run_cleanup(self) -> None:
        """Run the daily history retention sweep off the scheduler thread; one that is cut short
        by the end of the program goes on with the next start."""
        try:
            retention_days = int(self.alert_engine.settings.get("history_retention_days", 30))
            if isinstance(self.database, MonitorDatabase):
                removed = self.database.cleanup_history(retention_days, stop=self._closing.is_set)
            else:
                removed = self.database.cleanup_history(retention_days)
            if removed:
                self.logger.info("周期清理已删除 %d 条过期检测历史", removed)
        except Exception:
            self._next_cleanup = time.monotonic() + CLEANUP_RETRY_SECONDS
            self.logger.exception("周期性历史清理失败，稍后重试")

    @staticmethod
    def _restore_daily_job_state(
        raw_last_date: str, configured_time: str, now: datetime,
    ) -> tuple[date | None, bool]:
        """Return (last_run_date, suppressed_today) for one once-a-day job.

        Booting after today's time point means the window was missed; the job
        is suppressed until tomorrow instead of being back-filled at startup.
        """
        last_run: date | None = None
        if raw_last_date:
            try:
                last_run = date.fromisoformat(raw_last_date)
            except ValueError:
                last_run = None
        if last_run == now.date():
            return last_run, True
        parsed = _parse_report_time(configured_time)
        if parsed is None:
            return last_run, False
        due = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
        return last_run, now > due

    def _init_daily_report_state(self, now: datetime | None = None) -> None:
        """Restore daily report and scheduled config backup state independently."""
        try:
            state = self.database.load_app_state()
        except Exception:
            self.logger.exception("读取每日报告发送日期失败")
            state = {}
        now = now or datetime.now()
        settings = self.alert_engine.settings
        # Each job is restored on its own: the report having been sent today
        # must not skip restoring the backup date (which previously made a
        # restart re-run the SSH backup of every switch).
        self._last_report_date, self._report_suppressed_today = self._restore_daily_job_state(
            state.get(LAST_REPORT_DATE_KEY, ""), str(settings.get("daily_report_time", "08:00")), now,
        )
        self._last_backup_date, self._backup_suppressed_today = self._restore_daily_job_state(
            state.get(LAST_BACKUP_DATE_KEY, ""), str(settings.get("config_backup_time", "02:30")), now,
        )
        self._report_suppressed_on = now.date()
        self._backup_suppressed_on = now.date()

    def _report_shares(self) -> dict[str, Any]:
        """The figures of the last 24 hours; the report goes out without them rather than not at all."""
        targets = [target for target in self.targets if target.get("enabled", True)]
        try:
            now = datetime.now().replace(microsecond=0)
            shares = self.database.get_time_shares(targets, start=now - timedelta(hours=24), end=now)
            keeper = self._maintenance
            return {"shares": list(shares.values()),
                    "in_maintenance": sum(keeper.hit(target) is not None for target in targets) if keeper is not None else 0}
        except Exception:
            self.logger.exception("统计近 24 小时可用率失败，报告中省略")
            return {}

    def _send_daily_report(self) -> None:
        """Build and send the daily WeCom report; never raise into the scheduler."""
        try:
            settings = self.alert_engine.settings
            # Kick off today's web inspection if it has not started yet; the
            # report below uses the current snapshot and does not wait for it.
            try:
                today = date.today()
                latest = self.database.get_latest_inspection_run(on_date=today)
                if not self._paused and (latest is None or latest.get("status") in (None, "not_started")):
                    self.check_websites_now()
            except Exception:
                self.logger.exception("触发今日网页巡检失败，继续发送报告")

            snapshot = self.database.get_dashboard_snapshot(self.targets)
            first_failures = self.database.get_first_failures(date.today())
            claimed = self._report_claimed_at or datetime.now()
            paused_note = self.paused_summary_for_date(claimed.date(), now=claimed)
            report = build_daily_report(
                snapshot, first_failures, settings, now=datetime.now(), paused_note=paused_note, **self._report_shares())
            delivered = bool(self.alert_engine.notifier.send_markdown(report))
            if delivered:
                # Credit the day the send was claimed for, not the day it
                # finished: a 23:59:59 claim delivered after midnight must not
                # mark (and so skip) the next day's report.
                report_day = (self._report_claimed_at or datetime.now()).date()
                today_iso = report_day.isoformat()
                self._last_report_date = report_day
                self._report_suppressed_today = True
                self._report_suppressed_on = report_day
                try:
                    self.database.save_app_state(LAST_REPORT_DATE_KEY, today_iso)
                except Exception:
                    self.logger.exception("保存每日报告发送日期失败")
                self.logger.info("每日巡检报告已发送（%s）", today_iso)
            else:
                self.logger.warning("每日巡检报告发送失败（未配置 Webhook 或企业微信返回失败）")
                self._schedule_report_retry()
        except Exception:
            self.logger.exception("生成或发送每日巡检报告失败")
            self._schedule_report_retry()

    def _schedule_report_retry(self) -> None:
        """Re-open today's report window after a failed send, up to the daily cap."""
        claimed = self._report_claimed_at or datetime.now()
        if self._report_attempts >= REPORT_MAX_ATTEMPTS_PER_DAY:
            self.logger.error("每日巡检报告今日已失败 %d 次，不再重试", self._report_attempts)
            return
        self._report_retry_at = claimed + timedelta(seconds=REPORT_RETRY_DELAY_SECONDS)
        self._report_suppressed_today = False
        self.logger.info("每日巡检报告将于 %s 重试", self._report_retry_at.strftime("%H:%M"))

    def _check_daily_report_due(self, now: datetime | None = None) -> None:
        """Evaluate the daily report trigger; resets suppression across midnight."""
        settings = self.alert_engine.settings
        wall_now = now or datetime.now()
        # A suppression from an earlier day must not block today's window.
        # (Comparing against _last_report_date instead cleared the late-boot
        # suppression immediately, back-filling the report at every startup.)
        if self._report_suppressed_today and self._report_suppressed_on != wall_now.date():
            self._report_suppressed_today = False
        if self._report_attempts_on != wall_now.date():
            self._report_attempts, self._report_attempts_on, self._report_retry_at = 0, wall_now.date(), None
        if self._report_retry_at is not None and wall_now < self._report_retry_at:
            return
        if should_send_daily_report(
            wall_now,
            str(settings.get("daily_report_time", "08:00")),
            self._last_report_date,
            self._report_suppressed_today,
            bool(settings.get("daily_report_enabled", False)),
        ):
            # Claim the window now so a second wake within 30s does not
            # submit duplicate report jobs; last_sent_date is only updated
            # after a successful send.
            self._report_suppressed_today = True
            self._report_suppressed_on = wall_now.date()
            self._report_attempts += 1
            self._report_claimed_at = wall_now
            self._report_retry_at = None
            self._executor.submit(self._send_daily_report)

    def _run_scheduled_config_backup(self) -> None:
        if not callable(self._config_backup_callback):
            return
        try:
            self._config_backup_callback()
            backup_day = (self._backup_claimed_at or datetime.now()).date()
            today_iso = backup_day.isoformat()
            self._last_backup_date = backup_day
            self._backup_suppressed_today = True
            self._backup_suppressed_on = backup_day
            try:
                self.database.save_app_state(LAST_BACKUP_DATE_KEY, today_iso)
            except Exception:
                self.logger.exception("保存配置定时备份日期失败")
        except Exception:
            self.logger.exception("定时交换机配置备份执行失败")

    def _check_config_backup_due(self, now: datetime | None = None) -> None:
        if not callable(self._config_backup_callback):
            return
        if self._paused:
            # Leave the day unclaimed so the backup runs after a same-day resume.
            return
        settings = self.alert_engine.settings
        wall_now = now or datetime.now()
        if self._backup_suppressed_today and self._backup_suppressed_on != wall_now.date():
            self._backup_suppressed_today = False
        if should_send_daily_report(
            wall_now,
            str(settings.get("config_backup_time", "02:30")),
            self._last_backup_date,
            self._backup_suppressed_today,
            bool(settings.get("config_backup_enabled", False)),
        ):
            refused = self.refuse_large()
            if refused:  # the day stays unclaimed: it runs as soon as there is room again
                if self._backup_refused_on != wall_now.date():
                    self._backup_refused_on = wall_now.date()
                    self.logger.warning("定时交换机配置备份推迟：%s", refused)
                return
            self._backup_suppressed_today = True
            self._backup_suppressed_on = wall_now.date()
            self._backup_claimed_at = wall_now
            self._launch_scheduled_config_backup()

    def _launch_scheduled_config_backup(self) -> bool:
        """Run the backup on its own thread, never on the check pool.

        A batch can take minutes (SSH timeouts across many switches); on the
        8-worker check pool it would delay unrelated target checks.
        """
        if not self._backup_running.acquire(blocking=False):
            self.logger.warning("上一轮定时交换机配置备份仍在进行，跳过本次触发")
            return False

        def run() -> None:
            try:
                self._run_scheduled_config_backup()
            finally:
                self._backup_running.release()

        try:
            threading.Thread(target=run, name="config-backup", daemon=True).start()
        except Exception:
            self._backup_running.release()
            self.logger.exception("启动定时交换机配置备份线程失败")
            return False
        return True

    def _unnoticed_sleep(self) -> float | None:
        """The last heartbeat, if the computer slept since and the scheduler has not noticed yet."""
        heartbeat, stop_event = self._heartbeat, self._stop_event
        if heartbeat is None or (stop_event is not None and stop_event.is_set()) \
                or not detect_sleep_resume(heartbeat, self.clock()):
            return None
        return heartbeat

    def _stand_still(self) -> None:
        """Monitoring pauses, stops or goes on after that: results of checks begun before do not count."""
        if self._maintenance is not None:
            self._maintenance.rebase()
        self._call_alert_engine("restart_platform_wait")
        if getattr(self.alert_engine, "gate", None) is not self.gate:  # else that has advanced it
            self.gate.advance()

    def _run_checker(self, target: dict[str, Any]) -> dict[str, Any]:
        try:
            check_type = str(target.get("check_type", "")).lower()
            if check_type == "snmp":
                result: dict[str, Any] = snmp_check.check(
                    str(target["address"]),
                    port=int(target.get("snmp_port", 161)),
                    version=str(target.get("snmp_version", "v2c")),
                    community=str(target.get("snmp_community", "public")),
                    device_role=str(target.get("device_role", "other")),
                    v3_user=str(target.get("snmp_v3_user", "")),
                    v3_auth_proto=str(target.get("snmp_v3_auth_proto", "SHA")),
                    v3_auth_key=str(target.get("snmp_v3_auth_key", "")),
                    v3_priv_proto=str(target.get("snmp_v3_priv_proto", "AES")),
                    v3_priv_key=str(target.get("snmp_v3_priv_key", "")),
                    critical_ports=target.get("snmp_critical_ports", ""),
                )
            elif check_type == "ping":
                settings = self.alert_engine.settings
                result = ping_check.check(
                    str(target["address"]),
                    count=int(settings.get("ping_count", 1)),
                    timeout_ms=int(settings.get("ping_timeout_ms", 2000)),
                )
            elif check_type == "http":
                result = http_check.check(
                    str(target["address"]),
                    timeout_seconds=target.get("http_timeout_seconds", 5),
                    expected_text=str(target.get("http_expected_text", "")),
                    verify_tls=target.get("http_verify_tls", True),
                )
            else:
                checker = CHECKERS.get(check_type)
                result = (
                    make_result(INTERNAL, error_msg="不支持的检测类型")
                    if checker is None else checker(str(target["address"]))
                )
        except Exception as error:  # Per V4.2 R2.1 a checker failure is a collector error, not a device failure.
            self.logger.exception("检测目标 %s 时发生异常", target.get("name", "未知"))
            result = make_result(INTERNAL, error_msg=str(error))
        return result

    def _check_target(self, task_target: dict[str, Any], stop_event: threading.Event | None) -> None:
        """Execute one network check; internal persistence failures never change it to down.

        Its result takes effect in several places, each of which asks the ticket itself: the
        history (here), the local alarm (runtime), device alerts and platform events (alert engine).
        """
        target = task_target.copy()
        inspection_run_id = str(target.pop(INSPECTION_RUN_KEY, "") or "") or None
        queued: Ticket | None = target.pop(TICKET_KEY, None)
        if stop_event and stop_event.is_set():
            return
        ticket = queued.begin() if queued is not None else self.gate.issue(target)
        if stop_event is not None and self._paused:
            return  # due before the pause, but still waiting for a worker
        if not ticket.is_current():
            self._discard(target, inspection_run_id)
            return
        result = ensure_kind(self._run_checker(target))
        if stop_event and stop_event.is_set():
            return
        result["check_time"] = datetime.now().isoformat(timespec="seconds")
        storage_errors: list[str] = []
        try:
            if isinstance(self.database, MonitorDatabase):
                current = self.database.save_result(target, result, is_current=ticket.is_current)
            else:
                self.database.save_result(target, result)
                current = ticket.is_current()
        except Exception as error:
            # The check did run. Keep its real up/down state visible and make
            # the data-store issue explicit instead of producing a false alarm.
            self.logger.exception("保存检测结果失败：%s", target.get("name", "未知"))
            storage_errors.append(f"检测结果未保存：{error}")
            current = ticket.is_current()
        if not current:
            self._discard(target, inspection_run_id)
            return

        # Let the Tk main loop reflect a real outage immediately.  A WeCom
        # webhook can be slow or unavailable exactly when the network is
        # broken; local sound/light alerts must not wait for that I/O.
        event: dict[str, Any] = {"event": "result", "target": target, "result": result, "ticket": ticket}
        if storage_errors:
            event["storage_error"] = "；".join(storage_errors)
        self.event_queue.put(event)

        try:
            if isinstance(self.alert_engine, AlertEngine):
                self.alert_engine.process(target, result, ticket=ticket)
            else:
                self.alert_engine.process(target, result)
        except Exception:
            self.logger.exception("处理目标告警状态失败：%s", target.get("name", "未知"))
        self._record_inspection(inspection_run_id, target, result)

    def _discard(self, target: dict[str, Any], inspection_run_id: str | None) -> None:
        """The result says nothing about now: it is not stored and has no effect. Check again soon."""
        self.logger.info("检测期间监控暂停过、电脑休眠过或目标已更改，忽略本次结果：%s", target.get("name", "未知"))
        key = MonitorDatabase.target_key(target)
        with self._lock:
            if key in self._inflight:
                self._recheck.add(key)
        result = make_result(INTERNAL, error_msg="检测期间监控暂停过或目标已更改，结果作废，请重新巡检")
        result["check_time"] = datetime.now().isoformat(timespec="seconds")
        self._record_inspection(inspection_run_id, target, result)

    def _record_inspection(self, inspection_run_id: str | None, target: dict[str, Any], result: dict[str, Any]) -> None:
        if not inspection_run_id:
            return
        inspection_summary: dict[str, Any] | None = None
        try:
            inspection_summary = self.database.record_inspection_result(inspection_run_id, target, result)
        except Exception as error:
            self.logger.exception("保存巡检批次结果失败：%s", target.get("name", "未知"))
            self.event_queue.put({"event": "inspection_error", "message": f"巡检批次未更新：{error}"})

        if inspection_summary is not None:
            progress_event = {"event": "inspection_progress", "run_id": inspection_run_id, "summary": inspection_summary}
            self.event_queue.put(progress_event)
            if inspection_summary["status"] == "finished":
                self.event_queue.put({"event": "inspection_finished", "run_id": inspection_run_id, "summary": inspection_summary})
