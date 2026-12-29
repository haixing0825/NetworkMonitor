"""Failure-threshold, cooldown, correlation suppression, mute, and resource warning alert logic."""
from __future__ import annotations

import collections
import json
import logging
import queue
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from app.core.desktop_alert import as_bool
from app.core.identity import Triple, moved_keys
from app.core.maintenance import is_target_muted
from app.core.maintenance_keeper import MaintenanceKeeper
from app.core.ops_reports import find_down_ancestor
from app.core.platform_events import BASELINE_RULE, WINDOW_SECONDS, PlatformEvent, PlatformEventEngine
from app.core.platform_notices import RECOVERY_KEEP_SECONDS
from app.core.result_gate import ResultGate, Ticket, held
from app.core.snmp_inspection import RULE_PREFIX as SNMP_INSPECTION_RULES
from app.core.storage_guard import RULE_PREFIX as STORAGE_RULES
from app.integrations.wechat import WeChatNotifier
from app.utils.database import MonitorDatabase
from app.utils.redaction import redact_row, shown_name, without_login

_CORRELATION_WINDOW_SECONDS = 60
# Platform event notifications list at most this many affected checks.
_PLATFORM_LIST_LIMIT = 20
# After this many failures in a row the other due notifications wait for the next timed check.
_PLATFORM_FAILURES_PER_ROUND = 3
_PLATFORM_ROWS_KEPT = 1000
_PLATFORM_TOLD = "platform_told"  # app_state: checks reported as broken, not yet as working again


# Follow-ups after maintenance that come in numbers are told together, once no more of them came for
# a moment, and none waits longer than the second value.
_TOGETHER_AFTER_SECONDS, _TOGETHER_AT_MOST_SECONDS = 5.0, 30.0
_TOGETHER_NAME_BYTES = 2800  # in one message; WeCom takes 4096 bytes


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and 0 <= value < 1e9 else 0.0


def _shown(target: dict[str, Any], result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """For the text of a message only: what alerts are told apart by keeps the address as it is."""
    texts = {name: result.get(name) for name in ("error_msg", "detail") if result.get(name)}
    return {**target, **redact_row({"name": str(target["name"]), "address": str(target["address"])})}, \
        {**result, **redact_row(texts, target["address"])}


def _names_by_key(value: Any) -> dict[str, str]:
    return {str(key): str(name) for key, name in value.items()} if isinstance(value, dict) else {}


def evaluate_performance_warnings(
    target: dict[str, Any], result: dict[str, Any], settings: dict[str, Any],
    *, slow_consecutive_met: bool = True,
) -> list[str]:
    """Check an 'up' result for slow latency, SNMP resource thresholds, or expiring TLS certs.

    ``slow_consecutive_met`` lets the caller require several consecutive slow
    results (``slow_warning_consecutive``) before the slow-response warning.
    """
    if result.get("status") != "up":
        return []
    warnings: list[str] = []

    slow_ms = max(0, int(settings.get("slow_warning_threshold_ms", 0) or 0))
    latency = result.get("latency")
    if slow_ms > 0 and latency is not None and slow_consecutive_met:
        try:
            lat_val = float(latency)
            if lat_val >= slow_ms:
                warnings.append(f"响应缓慢：{lat_val:.0f} ms（阈值 {slow_ms} ms）")
        except (TypeError, ValueError):
            pass

    detail = str(result.get("detail") or "")
    metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
    if str(target.get("check_type", "")).lower() == "snmp":
        cpu_limit = max(0, int(settings.get("snmp_cpu_threshold", 90) or 0))
        mem_limit = max(0, int(settings.get("snmp_mem_threshold", 90) or 0))
        disk_limit = max(0, int(settings.get("snmp_disk_threshold", 90) or 0))
        temp_limit = max(0, int(settings.get("snmp_temp_threshold", 75) or 0))

        cpu_val = metrics.get("cpu")
        if cpu_val is None and detail:
            cpu_m = re.search(r"CPU\s*(\d+(?:\.\d+)?)\s*%", detail)
            cpu_val = float(cpu_m.group(1)) if cpu_m else None
        if cpu_limit > 0 and cpu_val is not None and float(cpu_val) >= cpu_limit:
            warnings.append(f"CPU 使用率过高：{float(cpu_val):.0f}%（阈值 {cpu_limit}%）")

        mem_val = metrics.get("mem")
        if mem_val is None and detail:
            mem_m = re.search(r"内存\s*(\d+(?:\.\d+)?)\s*%", detail)
            mem_val = float(mem_m.group(1)) if mem_m else None
        if mem_limit > 0 and mem_val is not None and float(mem_val) >= mem_limit:
            warnings.append(f"内存使用率过高：{float(mem_val):.0f}%（阈值 {mem_limit}%）")

        disk_val = metrics.get("disk")
        if disk_val is None and detail:
            disk_m = re.search(r"磁盘最高\s*(\d+(?:\.\d+)?)\s*%", detail)
            disk_val = float(disk_m.group(1)) if disk_m else None
        if disk_limit > 0 and disk_val is not None and float(disk_val) >= disk_limit:
            warnings.append(f"磁盘使用率过高：{float(disk_val):.0f}%（阈值 {disk_limit}%）")

        temp_val = metrics.get("temp")
        if temp_val is None and detail:
            temp_m = re.search(r"温度\s*(\d+(?:\.\d+)?)\s*℃", detail)
            temp_val = float(temp_m.group(1)) if temp_m else None
        if temp_limit > 0 and temp_val is not None and float(temp_val) >= temp_limit:
            warnings.append(f"设备温度过高：{float(temp_val):.0f}℃（阈值 {temp_limit}℃）")

        down_ports = metrics.get("critical_ports_down")
        if isinstance(down_ports, list) and down_ports:
            warnings.append(f"关键端口断开：{'、'.join(str(p) for p in down_ports)}")

        unread_ports = metrics.get("critical_ports_unread")
        if isinstance(unread_ports, list) and unread_ports:
            warnings.append(f"关键端口状态未能读取（设备中途停止应答）：{'、'.join(str(p) for p in unread_ports)}")

        if bool(settings.get("snmp_hardware_alert_enabled", True)):
            hw_issues = metrics.get("hardware_issues")
            if isinstance(hw_issues, list) and hw_issues:
                warnings.append(f"硬件故障：{'；'.join(str(x) for x in hw_issues[:4])}")

        err_limit = max(0, int(settings.get("snmp_port_error_threshold", 10) or 0))
        hotspots = metrics.get("port_error_hotspots")
        if err_limit > 0 and isinstance(hotspots, list):
            breached = [
                f"{item.get('port', '-')}(+{int(item.get('delta', 0))})"
                for item in hotspots
                if isinstance(item, dict) and int(item.get("delta", 0)) >= err_limit
            ]
            if breached:
                warnings.append(f"端口错包/丢包异常：{'、'.join(breached[:4])}")

        try:
            ddm_limit = float(settings.get("snmp_ddm_low_rx_dbm", -20.0))
        except (TypeError, ValueError):
            ddm_limit = -20.0
        if ddm_limit < 0:
            low_optics = metrics.get("low_optical_ports")
            if isinstance(low_optics, list) and low_optics:
                labels = [
                    f"{item.get('name', '-')}({float(item.get('rx_dbm', 0)):.1f}dBm)"
                    for item in low_optics
                    if isinstance(item, dict) and item.get("rx_dbm") is not None and float(item["rx_dbm"]) <= ddm_limit
                ]
                if labels:
                    warnings.append(f"光模块收光功率过低（≤{ddm_limit:.0f}dBm）：{'、'.join(labels[:4])}")
            elif metrics.get("min_rx_dbm") is not None:
                try:
                    min_rx = float(metrics["min_rx_dbm"])
                    if min_rx <= ddm_limit:
                        warnings.append(f"光模块收光功率过低：最低 {min_rx:.1f} dBm（阈值 {ddm_limit:.0f} dBm）")
                except (TypeError, ValueError):
                    pass

    tls_warn_days = max(0, int(settings.get("tls_expiry_warn_days", 30) or 0))
    days_left = result.get("tls_days_left")
    if tls_warn_days > 0 and days_left is not None:
        try:
            days_val = int(days_left)
            if days_val <= tls_warn_days:
                if days_val < 0:
                    warnings.append(f"HTTPS 证书已过期 {abs(days_val)} 天")
                else:
                    warnings.append(f"HTTPS 证书即将过期：剩余 {days_val} 天")
        except (TypeError, ValueError):
            pass
    return warnings


class AlertEngine:
    """Tracks each target's health state and sends state-transition and resource alerts."""

    def __init__(
        self,
        settings: dict[str, Any],
        notifier: WeChatNotifier,
        logger: logging.Logger,
        state_store: Any | None = None,
        *,
        event_queue: queue.Queue[dict[str, Any]] | None = None,
        platform_clock: Callable[[], float] = time.monotonic,
        maintenance: MaintenanceKeeper | None = None,
    ) -> None:
        self.maintenance = maintenance
        # Checks and whether they are baselines (then their name), and which of them are in maintenance:
        # what the platform events were told last.
        self._quiet_lock = threading.Lock()
        self._monitored: dict[str, str | None] = {}
        self._quiet: frozenset[str] = frozenset()
        self.recheck: Callable[[list[str]], None] = lambda keys: None  # set by the scheduler
        self.platform_events = PlatformEventEngine(
            settings, clock=platform_clock, stamp=lambda: datetime.now().isoformat(timespec="seconds"))
        self._platform_dispatch: Callable[[], bool] | None = None
        self._platform_channel_failing = False  # the last round of sending was given up
        self.settings = settings
        self.notifier = notifier
        self.logger = logger
        self._state_store = state_store
        self._event_queue = event_queue
        # Keeps judging platform events, their database writes and queue pushes in one order.
        # Never held while a notification is being sent.
        self._platform_io_lock = threading.Lock()
        # Database writes about platform events, oldest first. Normally empty: a write that
        # failed stays and is tried again by the next tick, before anything newer.
        self._platform_writes: collections.deque[tuple[str, Callable[[], None]]] = collections.deque(maxlen=1000)
        self._platform_writes_failing = False
        self._platform_rows: dict[int, int] = {}  # event id -> database row
        self._restore_platform_events()
        # Decides which results still count. The monitor tells it when monitoring stands still.
        self.gate = ResultGate()
        self._states = self._load_states()
        self._unsaved: set[str] = set()  # keys of states to be written once the gate is released
        self._warning_cooldowns: dict[str, datetime] = {}
        # Consecutive slow 'up' results per target, for slow_warning_consecutive.
        self._slow_streaks: dict[str, int] = {}
        self._recent_failures: collections.deque[tuple[float, str, str]] = collections.deque()
        self._last_correlation_alert: datetime | None = None
        # The devices that a correlation alert speaks for while it is on its way; None: there is none.
        self._in_correlation: list[dict[str, Any]] | None = None
        self._clock = platform_clock
        self._recent_follow_ups: dict[str, float] = {}
        # Follow-ups to be told together: since when, and the target. Whatever gets lost here comes
        # back with the next failure, since the keeper has them until they are delivered.
        self._together: dict[str, tuple[float, dict[str, Any]]] = {}
        self._latest_status_by_name: dict[str, str] = {}
        self._targets_by_name: dict[str, dict[str, Any]] = {}
        # Checks whose baseline hold was logged in the current baseline:all episode.
        self._baseline_hold_logged: set[str] = set()
        self._lock = threading.Lock()

    @property
    def settings(self) -> dict[str, Any]:
        return self._settings

    @settings.setter
    def settings(self, value: dict[str, Any]) -> None:
        self._settings = value
        self.platform_events.settings = value

    def update_targets_topology(
        self, targets: list[dict[str, Any]], renames: dict[Triple, Triple] | None = None,
    ) -> None:
        """Sync target definitions so parent-dependency suppression stays current.

        ``renames``: targets that got another name or address; what is known about them stays."""
        enabled = [
            t for t in targets
            if t.get("enabled", True) and all(field in t for field in ("name", "address", "check_type"))
        ]
        with self._lock:
            if renames:
                self._rename_locked(renames, targets)
            before = self._targets_by_name
            self._targets_by_name = {str(t.get("name", "")): t.copy() for t in targets if t.get("name")}
            self._forget_unmonitored(before, {MonitorDatabase.target_key(t) for t in enabled})
        with self._quiet_lock:
            self._monitored = {MonitorDatabase.target_key(t): str(t["name"]) if as_bool(t.get("baseline"), default=False)
                               else None for t in enabled}
            self._declare_checks(self.maintenance.quiet_keys() if self.maintenance is not None else frozenset())
        # Nothing is sent any more about what is gone; the records follow. The caller may hold a
        # lock, so the platform worker writes them if there is one.
        dispatch = self._platform_dispatch
        if self.platform_events.has_unmonitored() and not (dispatch is not None and dispatch()):
            self._platform_step(self.platform_events.drop_unmonitored)

    def _declare_checks(self, quiet: frozenset[str]) -> None:
        self._quiet = quiet
        self.platform_events.set_enabled_checks(self._monitored, quiet)
        self.platform_events.set_baselines(
            {key: name for key, name in self._monitored.items() if name is not None and key not in quiet})

    def _follow_maintenance(self) -> None:
        """Platform events are about the checks that are not in maintenance (now)."""
        if self.maintenance is None or self.maintenance.quiet_keys() is self._quiet:
            return
        with self._quiet_lock:
            self._declare_checks(self.maintenance.quiet_keys())
        if self.platform_events.has_unmonitored():
            self._platform_step(self.platform_events.drop_unmonitored)

    def _rename_locked(self, renames: dict[Triple, Triple], targets: list[dict[str, Any]]) -> None:
        keys = {"|".join(old): "|".join(new) for old, new in renames.items()}
        self._states = moved_keys(self._states, keys)
        self._slow_streaks = moved_keys(self._slow_streaks, keys)
        self._warning_cooldowns = moved_keys(self._warning_cooldowns, keys)
        self._recent_follow_ups = moved_keys(self._recent_follow_ups, keys)
        self._together = {key: item for key, item in self._together.items() if key not in keys}  # the next failure brings it back
        for old, new in renames.items():  # the last status says something only about the address it came from
            if old[1] != new[1]:
                self._latest_status_by_name.pop(old[0], None)
        names = {old[0]: new[0] for old, new in renames.items() if old[0] != new[0]}
        self._latest_status_by_name = moved_keys(self._latest_status_by_name, names)
        current = {str(target.get("name", "")): target for target in targets}
        self._targets_by_name = {**moved_keys(self._targets_by_name, names),
                                 **{new: current[new].copy() for new in names.values() if new in current}}
        # Stored under the old keys and moved a moment ago; what came in between is only here.
        self._unsaved |= {key for key in keys.values() if key in self._states}
        self._persist_unsaved_locked()

    def _key_now(self, state: dict[str, Any]) -> str | None:
        """A target may get another key while a message about it is being sent."""
        return next((key for key, known in self._states.items() if known is state), None)

    def _forget_unmonitored(self, before: dict[str, dict[str, Any]], enabled: set[str]) -> None:
        """What is not monitored any more suppresses nobody, and starts counting anew if it comes
        back. A fault that was reported stays: its recovery is still to be told."""
        for name in list(self._latest_status_by_name):
            old, new = before.get(name), self._targets_by_name.get(name)
            if old is None or new is None or self._key(old) != self._key(new) or self._key(new) not in enabled:
                del self._latest_status_by_name[name]
        for key, state in self._states.items():
            if key not in enabled and not state["alerted"] and not state["notifying"]:
                state["failures"] = 0
        self._slow_streaks = {key: count for key, count in self._slow_streaks.items() if key in enabled}

    def _restore_platform_events(self) -> None:
        if self._state_store is None:
            return
        try:
            rows = [row for row in self._state_store.list_platform_events(open_only=True, limit=500)
                    if not str(row["rule_key"]).startswith((STORAGE_RULES, SNMP_INSPECTION_RULES))]
            unheard = self._state_store.undelivered_platform_recoveries(
                (datetime.now() - timedelta(seconds=RECOVERY_KEEP_SECONDS)).isoformat(timespec="seconds"))
            told = self._stored_told(self._state_store.load_app_state().get(_PLATFORM_TOLD))
        except Exception:
            self.logger.exception("读取未关闭的平台事件失败")
            return
        if told is None:  # written before the list was kept
            told = {key: name for row in (*rows, *unheard) if row.get("open_notified") and row["rule_key"] != BASELINE_RULE
                    for part in ("left", "keys") for key, name in _names_by_key((row.get("state") or {}).get(part)).items()}
        self.platform_events.restore_told(told)
        self.platform_events.restore(self._stored_platform_event(row) for row in reversed(rows))
        for row in reversed(unheard):
            event = self._stored_platform_event(row)
            closed_at = str(row["closed_at"])
            event_id = self.platform_events.restore_recovery(event, closed_at, self._seconds_since(closed_at) or 0.0)
            self._platform_rows[event_id] = int(row["id"])

    @staticmethod
    def _stored_told(text: str | None) -> dict[str, str] | None:
        try:
            stored = json.loads(text) if text is not None else None
        except ValueError:
            return None
        return _names_by_key(stored) if isinstance(stored, dict) else None

    @staticmethod
    def _seconds_since(stamp: Any) -> float | None:
        """None when the wall clock cannot tell: no usable time, or one in the future."""
        try:
            seconds = (datetime.now() - datetime.fromisoformat(str(stamp))).total_seconds()
        except (TypeError, ValueError):
            return None
        return seconds if seconds >= 0 else None

    @staticmethod
    def _stored_platform_event(row: dict[str, Any]) -> PlatformEvent:
        state = row.get("state") or {}
        causes, merged, unkeyed = state.get("causes"), row.get("merged_from"), state.get("unkeyed")
        stored = _number(state.get("age"))
        age = AlertEngine._seconds_since(state.get("since") or row.get("opened_at"))
        if age is None or age < stored - 1:  # the wall clock was set back: nothing may still join silently
            age = max(stored, WINDOW_SECONDS + 1.0)
        recovering = state.get("recovering")
        return PlatformEvent(
            str(row["rule_key"]), str(row["title"]), tuple(row.get("affected") or ()),
            open_notified=bool(row.get("open_notified")) and not state.get("unheard"),
            unheard=bool(state.get("unheard")), row_id=row.get("id"), opened_at=row.get("opened_at"),
            merged_from=tuple(merged or ()), age_seconds=age,
            keys=_names_by_key(state.get("keys")), left=_names_by_key(state.get("left")),
            recovering={str(key): _number(seconds) for key, seconds in recovering.items()}
            if isinstance(recovering, dict) else {},
            unkeyed=tuple(str(name) for name in unkeyed) if isinstance(unkeyed, list) else (),
            causes=tuple((str(c[0]), str(c[1])) for c in causes if isinstance(c, list) and len(c) == 2)
            if isinstance(causes, list) else (),
        )

    def set_platform_dispatch(self, dispatch: Callable[[], bool] | None) -> None:
        """``dispatch`` asks the scheduler's platform worker to send what is due (False: it cannot).

        Without one, platform notifications are sent by the thread that found them.
        """
        self._platform_dispatch = dispatch

    def platform_epoch(self) -> int:
        """Identifies the current stretch of monitoring."""
        return self.gate.epoch

    def tick_platform_events(self, *, evaluate: bool = True) -> None:
        """The scheduler's timed check: end waits and send or retry notifications without a new result.

        With ``evaluate`` off (monitoring paused) nothing is judged, since the last results
        say nothing about now; only what was already found is still delivered.
        """
        self._follow_maintenance()
        if not evaluate:
            self._together = {}
            self.platform_events.restart_wait()
        with self._platform_io_lock:
            self._write_platform_state()
        self._platform_step(self.platform_events.tick if evaluate else self.platform_events.drop_unmonitored,
                            progress=True)
        self._send_follow_ups_together()
        self._send_platform_notices()

    def restart_platform_wait(self) -> None:
        """Monitoring stands still: results collected before now have no effect any more."""
        self.gate.advance()
        self._together = {}
        self.platform_events.restart_wait()

    def stop_platform_events(self) -> None:
        """The app exits: send nothing more, and store what a restart needs."""
        self.platform_events.stop()
        self._platform_step(self.platform_events.drop_unmonitored)
        with self._platform_io_lock:
            self._write_platform_state()
            self._store_changed_events(everything=True)

    def _platform_step(
        self, judge: Callable[[], tuple[list[PlatformEvent], list[PlatformEvent]]], *, progress: bool = False,
    ) -> None:
        """Judge and record the outcome in the same order. Sends nothing."""
        with self._platform_io_lock:
            # Judging and recording are one step: otherwise a second thread could record the
            # close of an event before the first one has recorded its opening.
            try:
                opened, closed = judge()
            except Exception:
                self.logger.exception("平台事件判定失败")
                return
            # An event merged into one opened now is closed by that one's database transaction.
            merging = {event_id for event in opened for event_id in event.merged_ids}
            merged = {event.event_id: event for event in closed if event.event_id in merging}
            for event in closed:
                self._record_platform_close(event, store=event.event_id not in merging)
            for event in opened:
                self._record_platform_open(event, [merged[i] for i in event.merged_ids])
            self._store_changed_events(progress=progress)
        if any(event.rule_key == BASELINE_RULE for event in (*opened, *closed)):
            with self._lock:
                self._baseline_hold_logged.clear()  # a new hold episode logs again

    def _store_changed_events(self, *, progress: bool = False, everything: bool = False) -> None:
        if self._platform_writes:
            return  # the database is not writable now: one up-to-date write later is enough
        self._store_told()
        for event in self.platform_events.take_changed(progress=progress, everything=everything):
            self._store_platform("更新", event.title, lambda e=event: self._update_platform_row(e))
        for event in self.platform_events.take_shrunk():
            self._store_platform("更新恢复通知的", event.title, lambda e=event: self._update_recovery_row(e))
        for event in self.platform_events.take_settled():
            self._settle_recovery(event)

    def _store_told(self) -> None:
        told = self.platform_events.take_told()
        if told is not None:
            self._store_platform("更新", "已通知的检查项", lambda: self._state_store.save_app_state(
                _PLATFORM_TOLD, json.dumps(told, ensure_ascii=False)))

    def _settle_recovery(self, event: PlatformEvent) -> None:
        def write() -> None:
            row_id = self._platform_row(event)
            if row_id is not None:
                self._state_store.settle_platform_recovery(row_id)

        self._store_platform("记录恢复通知的", event.title, write)

    def _send_platform_notices(self, *, retries: int | None = None) -> None:
        """Send what is due, one by one, each decided right before it goes out.

        No lock is held while sending. A failing channel is left alone after a few attempts;
        the rest stays due for the next timed check.
        """
        failures = 0
        while failures < _PLATFORM_FAILURES_PER_ROUND:
            self._follow_maintenance()
            notice = self.platform_events.claim_notice(fresh_only=retries == 0)
            if notice is None:
                self._platform_channel_failing = False
                return
            if notice.retry and retries is not None:
                retries -= 1
            stamp = notice.stamp or datetime.now().isoformat(timespec="seconds")
            failures = 0 if self._notify_platform_event(notice.action, notice.event, stamp) else failures + 1
        self._platform_channel_failing = True

    def _store_platform(self, what: str, title: str, write: Callable[[], None]) -> None:
        """Queue one database write (ordering lock held); it runs now unless older ones are still failing."""
        if self._state_store is None:
            return
        self._platform_writes.append((f"{what}平台事件：{title}", write))
        if len(self._platform_writes) == 1:
            self._write_platform_state()

    def _write_platform_state(self) -> None:
        while self._platform_writes:
            what, write = self._platform_writes[0]
            try:
                write()
            except Exception as exc:
                if not self._platform_writes_failing:
                    self.logger.exception("无法%s；稍后重试", what)
                self._platform_writes_failing = True
                self.logger.debug("平台事件仍无法写入：%s", exc)
                return
            self._platform_writes_failing = False
            self._platform_writes.popleft()

    def _platform_row(self, event: PlatformEvent) -> int | None:
        return event.row_id if event.row_id is not None else self._platform_rows.get(event.event_id)

    @staticmethod
    def _platform_detail(event: PlatformEvent) -> dict[str, Any]:
        """What a restart needs to go on with an open event, besides title and names."""
        since = datetime.now() - timedelta(seconds=event.age_seconds)
        return {"keys": dict(event.keys), "causes": [list(cause) for cause in event.causes],
                "since": since.isoformat(timespec="seconds"), "age": round(event.age_seconds),
                "left": dict(event.left), "unkeyed": list(event.unkeyed) if event.keys or event.left else [],
                "recovering": {key: round(seconds, 1) for key, seconds in event.recovering.items()},
                "merged_from": list(event.merged_from), **({"unheard": True} if event.unheard else {})}

    def _update_platform_row(self, event: PlatformEvent) -> None:
        row_id = self._platform_row(event)
        if row_id is not None:
            self._state_store.update_platform_event(
                row_id, title=event.title, affected=event.affected, detail=self._platform_detail(event))

    def _update_recovery_row(self, event: PlatformEvent) -> None:
        row_id = self._platform_row(event)
        if row_id is not None:
            self._state_store.update_platform_recovery(
                row_id, title=event.title, affected=event.affected, detail=self._recovery_detail(event))

    @staticmethod
    def _recovery_detail(event: PlatformEvent) -> dict[str, Any]:
        """What a restart needs to send the recovery of a closed event."""
        return {"merged_from": list(event.merged_from), "recovery_pending": True, "keys": dict(event.keys),
                "causes": [list(cause) for cause in event.causes], "left": dict(event.left)}

    def _close_arguments(self, event: PlatformEvent, stamp: str) -> dict[str, Any]:
        return {
            "rule_key": event.rule_key, "closed_at": stamp, "title": event.title, "affected": event.affected,
            "row_id": self._platform_row(event), "note": self._silent_note(event),
            "detail": self._recovery_detail(event) if self._recovery_matters(event)
            else {"merged_from": list(event.merged_from)},
        }

    @classmethod
    def _recovery_matters(cls, event: PlatformEvent) -> bool:
        """The operator was, or may have been, told of the opening: the recovery has to arrive."""
        return cls._silent_note(event) is None and (event.open_notified or event.in_flight)

    @staticmethod
    def _silent_note(event: PlatformEvent) -> str | None:
        if event.superseded_by:
            return f"已并入共因事件 {event.superseded_by}，未单独发送恢复通知"
        return "检查项已停用或移除，未发送恢复通知" if event.dropped else None

    def _announce_platform_event(self, action: str, event: PlatformEvent) -> None:
        if self._event_queue is not None:
            self._event_queue.put({
                "event": "platform_event", "action": action, "rule_key": event.rule_key,
                "title": event.title, "affected": list(event.affected),
            })

    def _record_platform_close(self, event: PlatformEvent, *, store: bool) -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        if store:
            self._store_platform("关闭", event.title, lambda: self._state_store.close_platform_event(
                **self._close_arguments(event, stamp)))
        self._announce_platform_event("close", event)
        note = self._silent_note(event)
        self.logger.info("平台事件关闭：%s%s", event.title, f"（{note}）" if note else "")

    def _record_platform_open(self, event: PlatformEvent, merged: list[PlatformEvent]) -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        opened_at, detail = event.opened_at or stamp, self._platform_detail(event)

        def write() -> None:
            row_id = self._state_store.open_platform_event(
                event, opened_at, notified=event.open_notified, detail=detail,
                merges=[self._close_arguments(part, stamp) for part in merged])
            self._platform_rows[event.event_id] = row_id
            while len(self._platform_rows) > _PLATFORM_ROWS_KEPT:  # open events know their row themselves
                del self._platform_rows[next(iter(self._platform_rows))]
            self.platform_events.attach_row(event.event_id, row_id, opened_at)

        self._store_platform("保存", event.title, write)
        self._announce_platform_event("open", event)
        if event.needs_notice:
            self.logger.info("平台事件开启：%s", event.title)
        else:
            self.logger.info("平台事件开启：%s（由 %s 合并而来，沿用其通知，不重复发送）",
                             event.title, "、".join(event.merged_from))

    def _notify_platform_event(self, action: str, event: PlatformEvent, stamp: str) -> bool:
        """Send one claimed notice and report its outcome."""
        delivered, outcome = False, None
        try:
            delivered = bool(self.notifier.send_markdown(self._platform_message(action, self._shown_event(event), stamp)))
        except Exception:
            self.logger.exception("平台事件通知发送异常：%s", event.title)
        finally:
            outcome = self.platform_events.finish_notice(action, event.event_id, delivered)
        if not delivered:
            self.logger.error("平台事件通知发送失败：%s", event.title)

        def opening_delivered() -> None:
            rows = {self._platform_row(event), self._platform_rows.get(outcome) if outcome is not None else None}
            for row_id in sorted(rows - {None}):
                self._state_store.mark_platform_event_notified(row_id)

        with self._platform_io_lock:
            # Before the row says that it was delivered: who was told, and whether it informed anybody.
            self._store_told()
            self._store_changed_events()
            if action == "open" and delivered:
                self._store_platform("记录送达的", event.title, opening_delivered)
            elif action == "close" and outcome is None:
                self._settle_recovery(event)
        return delivered

    def _load_states(self) -> dict[str, dict[str, Any]]:
        """Restore failures/cooldowns without restoring a half-sent webhook flag."""
        if self._state_store is None:
            return {}
        try:
            stored = self._state_store.load_alert_states()
        except Exception:
            self.logger.exception("读取持久化告警状态失败，将从当前检测结果重新累计")
            return {}
        states: dict[str, dict[str, Any]] = {}
        for key, value in stored.items():
            if not isinstance(value, dict):
                continue
            last_alert = value.get("last_alert")
            if isinstance(last_alert, str):
                try:
                    last_alert = datetime.fromisoformat(last_alert)
                except ValueError:
                    last_alert = None
            if not isinstance(last_alert, datetime):
                last_alert = None
            states[str(key)] = {
                "failures": max(0, int(value.get("failures", 0))),
                "alerted": bool(value.get("alerted", False)),
                "last_alert": last_alert,
                "notifying": None,
                "recovery_invalidated": False,
                "last_failure_result": None,
            }
        return states

    def _persist_state_locked(self, key: str, state: dict[str, Any]) -> None:
        if self._state_store is None:
            return
        try:
            self._state_store.save_alert_state(key, state)
        except Exception:
            self.logger.exception("保存告警状态失败")

    @staticmethod
    def _key(target: dict[str, Any]) -> str:
        return f"{target['name']}|{target['address']}|{target['check_type']}"

    def _update_slow_streak(self, target: dict[str, Any], result: dict[str, Any]) -> None:
        slow_ms = max(0, int(self.settings.get("slow_warning_threshold_ms", 0) or 0))
        slow = False
        if slow_ms > 0 and result.get("status") == "up" and result.get("latency") is not None:
            try:
                slow = float(result["latency"]) >= slow_ms
            except (TypeError, ValueError):
                slow = False
        key = self._key(target)
        self._slow_streaks[key] = self._slow_streaks.get(key, 0) + 1 if slow else 0

    def process(
        self, target: dict[str, Any], result: dict[str, Any], *, ticket: Ticket | None = None, epoch: int | None = None,
    ) -> str | None:
        """Process one result, without holding state locks during webhook I/O.

        The platform rules come first (a baseline outage holds device alerts), but their
        notifications are sent after the device's own: a real fault never queues behind
        them. While the scheduler runs its platform worker sends them; otherwise this
        thread does, but a backlog of retries is left to the timed check. ``ticket`` was
        issued when the check began (or name its ``platform_epoch()``): without a valid one
        the result has no effect.
        """
        if ticket is None and epoch is not None:
            ticket = self.gate.issue(target, epoch=epoch)
        self._follow_maintenance()
        if self._key(target) not in self._quiet:
            self._platform_step(lambda: self.platform_events.observe(target, result, ticket=ticket))
        elif result.get("status") == "up":
            self.platform_events.saw_working(self._key(target))
        try:
            return self._process_device(target, result, ticket)
        finally:
            dispatch = self._platform_dispatch
            # With a failing channel only news is worth a round of its own; retries have the timed check.
            if self.platform_events.notice_due(fresh_only=self._platform_channel_failing) and not (dispatch is not None and dispatch()):
                self._send_platform_notices(retries=1)

    def _process_device(
        self, target: dict[str, Any], result: dict[str, Any], ticket: Ticket | None = None,
    ) -> str | None:
        baseline_down = self.platform_events.holds_device_alert(target)
        with self._lock:
            with held(ticket) as valid:
                if not valid:
                    return None
                if ticket is not None:
                    target = self._with_current_switches(target)
                before = self._latest_status_by_name.get(str(target.get("name", "")))
                action, content = self._judge_device(target, result, baseline_down)
                state = self._states.get(self._key(target), {})
                below = self._down_below(str(target.get("name", ""))) \
                    if result.get("status") == "up" and before not in (None, "up") else []
            self._persist_unsaved_locked()  # not while the gate is held
        if below:  # their failures may have been this one's
            self.recheck(below)

        if action == "ancestor":
            self.logger.info("目标 %s 因上游 %s 故障，已抑制重复告警", target.get("name", ""), content)
            return None
        if action == "baseline":
            if content:  # once per hold episode, not every cycle
                self.logger.info("目标 %s 因全部内网基准点异常，已暂缓告警", content)
            return None
        if action == "muted":
            return None
        if action is None:
            # Check performance / SNMP resource / TLS expiry warnings on healthy checks.
            if target.get("alert_enabled", True) and result.get("status") == "up":
                return self._maybe_send_warning(target, result, ticket)
            return None

        if action == "correlation":
            delivered = False
            try:
                delivered = self.notifier.send_markdown(content)
            finally:
                with self._lock:
                    self._correlation_done(delivered)
            return "correlation" if delivered else None

        delivered = self.notifier.send_markdown(content)
        correction_content = ""
        with self._lock:
            key = self._key_now(state)
            if key is None or state.get("notifying") != action:
                return None
            state["notifying"] = None
            if delivered and action == "alert":
                self._settle_follow_up(key)
                state["alerted"] = True
                state["last_alert"] = datetime.now()
            elif delivered and action == "recovery":
                if state["recovery_invalidated"]:
                    state["notifying"] = "alert"
                    correction_content = self._failure_message(
                        target, state["last_failure_result"], state["failures"]
                    )
                else:
                    state.update({"failures": 0, "alerted": False, "last_alert": None})
            state["recovery_invalidated"] = False
            self._persist_state_locked(key, state)
        if correction_content:
            corrected = self.notifier.send_markdown(correction_content)
            with self._lock:
                key = self._key_now(state)
                if key is not None and state.get("notifying") == "alert":
                    state["notifying"] = None
                    if corrected:
                        state["alerted"] = True
                        state["last_alert"] = datetime.now()
                    self._persist_state_locked(key, state)
            return "alert" if corrected else "recovery"
        return action if delivered else None

    def _correlation_done(self, delivered: bool) -> None:
        if not delivered:
            self._last_correlation_alert = None  # nobody knows yet
        states, self._in_correlation = self._in_correlation or [], None
        for state in states:
            key = self._key_now(state)
            if key is None or state["notifying"] != "alert":
                continue
            state["notifying"] = None
            if delivered:
                state.update({"alerted": True, "last_alert": datetime.now()})
            self._unsaved.add(key)
        self._persist_unsaved_locked()

    def _down_below(self, name: str) -> list[str]:
        """The targets that depend on this one and failed when they were last checked."""
        found = []
        for target in self._targets_by_name.values():
            if self._latest_status_by_name.get(str(target.get("name", ""))) != "down":
                continue
            seen, parent = set(), str(target.get("parent") or "").strip()
            while parent and parent != name and parent not in seen:
                seen.add(parent)
                parent = str(self._targets_by_name.get(parent, {}).get("parent") or "").strip()
            if parent == name and target.get("name") != name:
                found.append(self._key(target))
        return found

    def _with_current_switches(self, target: dict[str, Any]) -> dict[str, Any]:
        """The target as it was checked, but with the alert switches as they are now."""
        current = self._targets_by_name.get(str(target.get("name", "")))
        if current is None or self._key(current) != self._key(target):
            return target
        switches = ("alert_enabled", "muted_until")
        return {**{key: value for key, value in target.items() if key not in switches},
                **{key: current[key] for key in switches if key in current}}

    def _judge_device(
        self, target: dict[str, Any], result: dict[str, Any], baseline_down: bool,
    ) -> tuple[str | None, str]:
        """Take one result into account and reserve what to send. In memory only: the gate is held."""
        self._update_slow_streak(target, result)
        t_name = str(target.get("name", ""))
        if t_name:
            self._latest_status_by_name[t_name] = str(result.get("status", "unknown"))
            self._targets_by_name.setdefault(t_name, target.copy())
            if result.get("status") == "down" and (
                    ancestor := find_down_ancestor(target, self._latest_status_by_name, self._targets_by_name)):
                return "ancestor", str(ancestor)
        if baseline_down:
            key = self._key(target)
            first = key not in self._baseline_hold_logged
            self._baseline_hold_logged.add(key)
            return "baseline", t_name if first else ""
        phase = self.maintenance.phase(target) if self.maintenance is not None else None
        failed = result.get("status") != "up"
        if is_target_muted(target) or phase is not None and (phase.name == "active" or phase.name == "grace" and failed):
            return "muted", ""
        if phase is not None and not failed and self.maintenance is not None:
            self.maintenance.settle(self._key(target), "webhook")
        return self._reserve_notification(target, result, follow_up=phase is not None and phase.name == "due")

    def _settle_follow_up(self, key: str) -> None:
        if self.maintenance is not None:
            self.maintenance.settle(key, "webhook")

    def _send_follow_ups_together(self) -> None:
        """One message for many targets that maintenance is over for and that still fail. Only those
        that it names have been told."""
        with self._lock:
            since = [moment for moment, _target in self._together.values()]
        if not since or self._clock() - max(since) < _TOGETHER_AFTER_SECONDS \
                and self._clock() - min(since) < _TOGETHER_AT_MOST_SECONDS:
            return
        while told := self._claim_follow_ups():
            delivered = self.notifier.send_markdown(self._together_message(self._shown_names(name for name, _state in told)))
            with self._lock:
                for _name, state in told:
                    key = self._key_now(state)
                    if key is None or state["notifying"] != "alert":
                        continue
                    state["notifying"] = None
                    if delivered:
                        self._settle_follow_up(key)
                        state.update({"alerted": True, "last_alert": datetime.now()})
                    self._unsaved.add(key)
                if not delivered:
                    self._together = {}
                self._persist_unsaved_locked()

    def _claim_follow_ups(self) -> list[tuple[str, dict[str, Any]]]:
        """Name and state of those of ``_together`` that are still to be told, as many as one message can name."""
        waiting_for_baselines = {key for key, (_moment, target) in list(self._together.items())
                                 if self.platform_events.holds_device_alert(target)}
        told: list[tuple[str, dict[str, Any]]] = []
        size = 0
        with self._lock:
            for key, (_moment, checked) in list(self._together.items()):
                target = self._with_current_switches(checked)
                name = str(target["name"])
                phase = self.maintenance.phase(target) if self.maintenance is not None else None
                if key not in waiting_for_baselines and phase is not None and phase.name == "due" \
                        and target.get("alert_enabled", True) and not is_target_muted(target) \
                        and self._latest_status_by_name.get(name) == "down" and not self._states[key]["notifying"] \
                        and not find_down_ancestor(target, self._latest_status_by_name, self._targets_by_name):
                    size += len(name.encode("utf-8", "replace")) + 3
                    if told and size > _TOGETHER_NAME_BYTES:
                        break
                    self._states[key]["notifying"] = "alert"
                    told.append((name, self._states[key]))
                self._together.pop(key, None)
        return told

    def _persist_unsaved_locked(self) -> None:
        while self._unsaved:
            key = self._unsaved.pop()
            self._persist_state_locked(key, self._states[key])

    def _maybe_send_warning(
        self, target: dict[str, Any], result: dict[str, Any], ticket: Ticket | None = None,
    ) -> str | None:
        try:
            required = max(1, int(self.settings.get("slow_warning_consecutive", 3) or 1))
        except (TypeError, ValueError):
            required = 3
        with self._lock:
            streak = self._slow_streaks.get(self._key(target), 0)
        warnings = evaluate_performance_warnings(
            target, result, self.settings, slow_consecutive_met=streak >= required,
        )
        if not warnings:
            return None
        key = self._key(target)
        now = datetime.now()
        cooldown = timedelta(minutes=max(5, int(self.settings.get("cooldown_minutes", 5))))
        with self._lock, held(ticket) as valid:
            if not valid:
                return None
            last = self._warning_cooldowns.get(key)
            if last is not None and now - last < cooldown:
                return None
            self._warning_cooldowns[key] = now
        content = self._warning_message(target, result, warnings)
        delivered = self.notifier.send_markdown(content)
        if not delivered:
            with self._lock:
                self._warning_cooldowns.pop(key, None)
            return None
        return "warning"

    def _reserve_notification(
        self, target: dict[str, Any], result: dict[str, Any], *, follow_up: bool = False,
    ) -> tuple[str | None, str]:
        """Atomically update health state and reserve one notification, if due.

        ``follow_up``: maintenance is over and the target had time to come back, so a failure is told
        now, whatever the threshold and the cooldown say.
        """
        if not target.get("alert_enabled", True):
            return None, ""
        if result["status"] == "unknown":
            # R2.1: an unknown result neither opens nor closes an incident.
            return None, ""
        key = self._key(target)
        state = self._states.setdefault(
            key, {
                "failures": 0, "alerted": False, "last_alert": None,
                "notifying": None, "recovery_invalidated": False, "last_failure_result": None,
            }
        )
        if result["status"] == "up":
            if state["alerted"] and self.settings.get("send_recovery_notification", True):
                if not state["notifying"]:
                    state["notifying"] = "recovery"
                    self._unsaved.add(key)
                    return "recovery", self._recovery_message(target, result)
                return None, ""
            if not state["notifying"]:
                state.update({"failures": 0, "alerted": False, "last_alert": None})
                self._unsaved.add(key)
            return None, ""

        state["failures"] += 1
        state["last_failure_result"] = result.copy()
        if state["notifying"] == "recovery":
            state["recovery_invalidated"] = True
        threshold = max(1, int(self.settings.get("failure_threshold", 3)))
        cooldown = timedelta(minutes=max(0, int(self.settings.get("cooldown_minutes", 5))))
        now = datetime.now()
        last_alert = state["last_alert"]
        due = last_alert is None or now - last_alert >= cooldown
        if (follow_up or state["failures"] >= threshold and due) and not state["notifying"]:
            corr_threshold = max(0, int(self.settings.get("correlation_alert_threshold", 0) or 0))
            if follow_up and corr_threshold >= 2:
                moment = self._clock()
                self._recent_follow_ups = {other: at for other, at in self._recent_follow_ups.items()
                                           if moment - at <= _CORRELATION_WINDOW_SECONDS}
                self._recent_follow_ups[key] = moment
                if len(self._recent_follow_ups) >= corr_threshold:
                    self._together.setdefault(key, (moment, target))
                    self._unsaved.add(key)
                    return None, ""
            elif corr_threshold >= 2:
                mono_now = time.monotonic()
                while self._recent_failures and mono_now - self._recent_failures[0][0] > _CORRELATION_WINDOW_SECONDS:
                    self._recent_failures.popleft()
                self._recent_failures.append((mono_now, key, str(target.get("name", ""))))
                distinct_names = list(dict.fromkeys(item[2] for item in self._recent_failures))
                if len(distinct_names) >= corr_threshold:
                    self._unsaved.add(key)
                    if self._in_correlation is not None:  # one is on its way: this one shares its outcome
                        state["notifying"] = "alert"
                        self._in_correlation.append(state)
                        return None, ""
                    if self._last_correlation_alert is None or now - self._last_correlation_alert >= cooldown:
                        self._last_correlation_alert = now
                        state["notifying"] = "alert"
                        self._in_correlation = [state]
                        return "correlation", self._correlation_message(self._shown_names(distinct_names), result.get("check_time", ""))
                    # Suppress individual storm alert within active correlation cooldown.
                    state["alerted"] = True
                    state["last_alert"] = now
                    return None, ""

            state["notifying"] = "alert"
            self._unsaved.add(key)
            return "alert", self._failure_message(target, result, None if follow_up else state["failures"])
        self._unsaved.add(key)
        return None, ""

    @staticmethod
    def _failure_message(target: dict[str, Any], result: dict[str, Any], failures: int | None) -> str:
        """``failures`` None: the first notice after maintenance, which did not count them."""
        target, result = _shown(target, result)
        detail_line = f"> **详情**：{result['detail']}\n" if result.get("detail") else ""
        return (
            "# <font color=\"warning\">网哨告警</font>\n"
            f"> **故障对象**：{target['name']}\n"
            f"> **地址**：{target['address']}\n"
            f"> **检测类型**：{target['check_type'].upper()}\n"
            + ("> **说明**：维护已结束，设备仍未恢复\n" if failures is None else f"> **连续失败**：{failures} 次\n") +
            f"> **错误信息**：{result.get('error_msg') or '连接失败'}\n"
            f"{detail_line}"
            f"> **时间**：{result['check_time']}"
        )

    @staticmethod
    def _recovery_message(target: dict[str, Any], result: dict[str, Any]) -> str:
        target, result = _shown(target, result)
        detail_line = f"> **详情**：{result['detail']}\n" if result.get("detail") else ""
        return (
            "# <font color=\"info\">网哨恢复</font>\n"
            f"> **恢复对象**：{target['name']}\n"
            f"> **地址**：{target['address']}\n"
            f"> **检测类型**：{target['check_type'].upper()}\n"
            f"{detail_line}"
            f"> **时间**：{result['check_time']}"
        )

    def _shown_names(self, names: Iterable[str]) -> list[str]:
        """Each without the login of its own address, which names may repeat in any form."""
        known = self._targets_by_name
        return [shown_name(name, known.get(name, {}).get("address")) for name in names]

    def _shown_event(self, event: PlatformEvent) -> PlatformEvent:
        title = event.title
        for name in event.affected:
            title = title.replace(name, self._shown_names([name])[0]) if name and "@" in name else title
        return replace(event, title=title, affected=tuple(self._shown_names(event.affected)),
                       remaining=tuple(self._shown_names(event.remaining)), unseen=tuple(self._shown_names(event.unseen)))

    @staticmethod
    def _platform_message(action: str, event: PlatformEvent, stamp: str) -> str:
        names = list(event.affected)
        listed = "、".join(names[:_PLATFORM_LIST_LIMIT])
        if len(names) > _PLATFORM_LIST_LIMIT:
            listed += f" 等 {len(names) - _PLATFORM_LIST_LIMIT} 项"
        listed = without_login(listed)
        prefix = "【平台事件】" if action == "open" else "【平台恢复】"
        # Closing an event whose open notification never arrived: say what it was.
        missed = "（此前的平台事件通知未能送达）\n" if action == "close" and not event.open_notified \
            and not event.in_flight else ""
        # Over does not mean everything is fine: some may fail for another reason, or be too few.
        left = event.remaining if action == "close" else ()
        still = f"> **仍无法采集**：{'、'.join(without_login(left[:_PLATFORM_LIST_LIMIT]))}" \
                f"{f' 等 {len(left) - _PLATFORM_LIST_LIMIT} 项' if len(left) > _PLATFORM_LIST_LIMIT else ''}\n" \
            if left else ""
        unseen = event.unseen if action == "close" else ()
        silent = f"> **重启后尚无检测结果**：{'、'.join(without_login(unseen[:_PLATFORM_LIST_LIMIT]))}" \
                 f"{f' 等 {len(unseen) - _PLATFORM_LIST_LIMIT} 项' if len(unseen) > _PLATFORM_LIST_LIMIT else ''}\n" \
            if unseen else ""
        return (
            f"{prefix}{without_login(event.title)}\n"
            f"{missed}"
            f"> **受影响检查项**：{listed or '-'}\n"
            f"{still}"
            f"{silent}"
            f"> **时间**：{stamp}"
        )

    @staticmethod
    def _together_message(names: list[str]) -> str:
        names = [shown_name(name) for name in names]
        return (
            "# <font color=\"warning\">网哨告警</font>\n"
            f"> **说明**：维护已结束，以下 **{len(names)}** 台设备仍未恢复\n"
            f"> **故障对象**：{'、'.join(names)}\n"
            f"> **时间**：{datetime.now().isoformat(timespec='seconds')}"
        )

    @staticmethod
    def _correlation_message(names: list[str], check_time: str) -> str:
        names = [shown_name(name) for name in names]
        listed = "、".join(names[:10]) + (f" 等 {len(names)} 台" if len(names) > 10 else "")
        return (
            "# <font color=\"warning\">网哨关联告警（防刷屏合并）</font>\n"
            f"> **现象**：60 秒内共有 **{len(names)}** 个目标同时失联\n"
            f"> **疑似原因**：上游核心设备故障或本机网络中断\n"
            f"> **涉及目标**：{listed}\n"
            f"> **时间**：{check_time or datetime.now().isoformat(timespec='seconds')}"
        )

    @staticmethod
    def _warning_message(target: dict[str, Any], result: dict[str, Any], warnings: list[str]) -> str:
        warnings = redact_row({"warnings": warnings}, target["address"])["warnings"]
        target, result = _shown(target, result)
        joined = "；".join(warnings)
        return (
            "# <font color=\"warning\">网哨资源 / 性能预警</font>\n"
            f"> **对象**：{target['name']}（{target['address']}）\n"
            f"> **预警内容**：{joined}\n"
            f"> **时间**：{result.get('check_time') or datetime.now().isoformat(timespec='seconds')}"
        )
