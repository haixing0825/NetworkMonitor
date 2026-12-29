"""Headless owner of monitoring state, local alarms and event fan-out.

Before the web UI, the Tk main window consumed the monitor's event queue every
200 ms, owned the target list, settings and topology positions, and ran the
local alarm state machine.  That tied checks-to-alarm to a window being open.

``MonitorRuntime`` takes over all of that so it works with no window at all:

* one background thread consumes ``event_queue`` (the only consumer);
* the local alarm state machine (``DesktopAlertPolicy``) runs here, with the
  sound, tray notification and tray colour;
* targets / settings / topology positions live here and are saved here;
* every change is pushed to subscribers (the Tk window, SSE clients).

Concurrency: state is guarded by one ``RLock``.  Writers replace whole
containers (copy-on-write) instead of mutating them in place, and
``get_state_snapshot`` hands out copies, so callers can never mutate the
runtime's state or observe a half-applied update.
"""
from __future__ import annotations

import itertools
import logging
import queue
import sqlite3
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable

from app.core.desktop_alert import DesktopAlertPolicy, as_bool
from app.core.identity import Plan, moved_keys
from app.core.identity_sync import identify, move_backup_folders, new_names
from app.core.maintenance import Calendar, grace_seconds, parse_windows, to_utc_text
from app.core.maintenance_keeper import MaintenanceKeeper
from app.core.result_gate import Ticket, held
from app.core.sound import play_alert_beep
from app.core.storage_guard import StorageGuard
from app.core.watchdog import SchedulerWatchdog
from app.integrations.notifiers import scrub_error
from app.utils.database import MonitorDatabase
from app.utils.redaction import redact_text, safe_address, without_login

TRAY_REFRESH_MIN_INTERVAL_SECONDS = 2.0
SUBSCRIBER_QUEUE_SIZE = 1000
INSPECTION_EVENTS = ("inspection_started", "inspection_progress", "inspection_finished", "inspection_error")


def target_key(target: dict[str, Any]) -> str:
    return MonitorDatabase.target_key(target)


class MonitorRuntime:
    """Thread-safe state owner shared by the tray, the Tk window and the web servers."""

    def __init__(
        self,
        *,
        config: Any,
        database: MonitorDatabase,
        monitor: Any,
        alert_engine: Any,
        notifier: Any,
        event_queue: queue.Queue[dict[str, Any]],
        logger: logging.Logger,
        targets: list[dict[str, Any]],
        settings: dict[str, Any],
        tray: Any = None,
        on_settings_saved: Callable[[dict[str, Any]], None] | None = None,
        on_show_window: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        maintenance: MaintenanceKeeper | None = None,
    ) -> None:
        self.maintenance = maintenance
        self.config = config
        self.database = database
        self.monitor = monitor
        self.alert_engine = alert_engine
        self.notifier = notifier
        self.event_queue = event_queue
        self.logger = logger
        self.tray = tray
        self.on_settings_saved = on_settings_saved
        self.on_show_window = on_show_window
        self.on_exit = on_exit

        self._lock = threading.RLock()
        self._targets: list[dict[str, Any]] = [dict(t) for t in targets]
        self._settings: dict[str, Any] = dict(settings)
        try:
            self._positions: dict[str, dict[str, float]] = dict(config.load_topology_layout())
        except Exception:
            self.logger.exception("读取拓扑布局失败，使用空布局")
            self._positions = {}
        self._active_alerts: dict[str, str] = {}
        self._live_results: dict[str, dict[str, Any]] = {}
        self._storage_errors: dict[str, str] = {}
        self._last_storage_failure: dict[str, str] | None = None
        self._inspection_state: dict[str, Any] = {"status": "idle"}
        self._policy = DesktopAlertPolicy(self._settings)
        self._policy.sync_targets(self._targets)
        self._configure_maintenance(self._targets, self._settings)

        self._subscribers: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._sub_ids = itertools.count(1)
        self._stop = threading.Event()
        self._watchdog = SchedulerWatchdog(monitor, lambda content: self.notifier.send_markdown(content), self._show_platform_message, logger)
        self.storage = StorageGuard(
            database.db_path.parent, lambda: self._settings, database, lambda content: self.notifier.send_markdown(content),
            self._show_platform_message, logger,
            changed=lambda action, rule, title: self.broadcast({"type": "platform_event", "action": action, "rule_key": rule, "title": title}))
        monitor.refuse_large = self.storage.refuse_large
        self.snmp_inspections: Any = None  # a SnmpInspectionService; see ``assembly``
        self.ledger: Any = None  # a LedgerService, which also sets the next one
        self.on_targets_saved: Callable[[list[dict[str, Any]], list[dict[str, Any]]], None] | None = None
        self._thread: threading.Thread | None = None
        self._tray_dirty = True
        self._last_tray_refresh = float("-inf")

    # ------------------------------------------------------------------ lifecycle
    def start_background(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        try:
            self.database.hold_open()
        except sqlite3.Error:
            self.logger.exception("无法保持数据库连接")
        self._thread = threading.Thread(target=self._run, name="monitor-runtime", daemon=True)
        self._thread.start()
        if hasattr(self.monitor, "heartbeats"):  # the window self-test has no scheduler
            self._watchdog.start()
            self.storage.start()
            if self.snmp_inspections is not None:
                self.snmp_inspections.start()

    def stop_inspections(self) -> None:
        """Before the monitor, from which the inspection borrows its devices. May be called twice."""
        if self.snmp_inspections is not None:
            self.snmp_inspections.stop()

    def shutdown(self) -> None:
        self.stop_inspections()
        end_monitor = getattr(self.monitor, "shutdown", None)  # the window self-test has none
        if callable(end_monitor):
            end_monitor()
        self._stop.set()
        self._watchdog.stop()
        self.storage.stop()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self.database.release()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                event = self.event_queue.get(timeout=0.25)
            except queue.Empty:
                event = None
            if event is not None:
                try:
                    self._handle_event(event)
                except Exception:
                    self.logger.exception("处理监控事件失败：%s", event.get("event"))
            self._refresh_tray_if_due()

    # ------------------------------------------------------------------ snapshots
    def get_state_snapshot(self) -> dict[str, Any]:
        """Return an isolated copy of the current state (safe to mutate)."""
        with self._lock:
            targets, settings, positions = self._targets, self._settings, self._positions
            active, inspection, errors = self._active_alerts, self._inspection_state, self._storage_errors
        paused_at = getattr(self.monitor, "paused_at", None)
        return {
            "targets": [dict(t) for t in targets],
            "settings": dict(settings),
            "topology_positions": {k: dict(v) for k, v in positions.items()},
            "monitoring_running": bool(getattr(self.monitor, "is_running", False)),
            "paused": bool(getattr(self.monitor, "is_paused", False)),
            "paused_at": paused_at.isoformat(timespec="seconds") if paused_at else None,
            "active_alerts": dict(active),
            "inspection_state": dict(inspection),
            "storage_errors": dict(errors),
        }

    def build_legacy_web_state(self) -> dict[str, Any]:
        """State in the shape the stdlib ``ReadOnlyWebDashboardServer`` expects."""
        snap = self.get_state_snapshot()
        return {
            "targets": snap["targets"],
            "settings": snap["settings"],
            "snapshot": self.database.get_dashboard_snapshot(snap["targets"]),
            "database": self.database,
            "topology_positions": snap["topology_positions"],
            "monitoring_running": snap["monitoring_running"],
            "paused": snap["paused"],
            "paused_at": snap["paused_at"],
            "maintenance": {
                target_key(target): found for target in snap["targets"] if (found := self.maintenance_of(target)) is not None},
        }

    def maintenance_of(self, target: dict[str, Any]) -> dict[str, Any] | None:
        """The maintenance a target is in now: until when (UTC; None: no end in sight), and why."""
        hit = self._calendar.hit(target, datetime.now(timezone.utc).replace(microsecond=0))
        if hit is None:
            return None
        return {"until": to_utc_text(hit.until) if hit.until is not None else None, "scope": hit.scope, "label": hit.label}

    def get_live_result(self, key: str) -> dict[str, Any] | None:
        """Result held only in memory because the database write failed."""
        with self._lock:
            result = self._live_results.get(key)
        return dict(result) if result is not None else None

    # ------------------------------------------------------------------ subscriptions
    def subscribe_events(self) -> tuple[int, queue.Queue[dict[str, Any]]]:
        sub_id = next(self._sub_ids)
        sub_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        with self._lock:
            self._subscribers = {**self._subscribers, sub_id: sub_queue}
        return sub_id, sub_queue

    def unsubscribe_events(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers = {k: v for k, v in self._subscribers.items() if k != sub_id}

    def broadcast(self, message: dict[str, Any]) -> None:
        """Deliver to every subscriber; a slow subscriber loses its oldest message, never blocks."""
        with self._lock:
            subscribers = list(self._subscribers.values())
        for sub_queue in subscribers:
            while True:
                try:
                    sub_queue.put_nowait(message)
                    break
                except queue.Full:
                    try:
                        sub_queue.get_nowait()
                    except queue.Empty:
                        pass

    # ------------------------------------------------------------------ event handling
    def _handle_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("event")
        if event_type == "result":
            self._handle_result(event["target"], event["result"], str(event.get("storage_error", "")),
                                event.get("ticket"))
        elif event_type in INSPECTION_EVENTS:
            self._handle_inspection(event_type, event)
        elif event_type == "platform_event":
            self.broadcast({
                "type": "platform_event", "action": event.get("action"),
                "rule_key": event.get("rule_key"), "title": event.get("title"),
            })
        elif event_type == "tray_show":
            if self.on_show_window is not None:
                self.on_show_window()
            self.broadcast({"type": "show_window"})
        elif event_type == "tray_exit":
            if self.on_exit is not None:
                self.on_exit()
            self.broadcast({"type": "exit"})
        elif event_type == "tray_toggle_pause":
            if getattr(self.monitor, "is_paused", False):
                self.resume_monitoring()
            else:
                self.pause_monitoring()

    def storage_error_summary(self) -> dict[str, Any]:
        """Targets whose latest write is failing, plus the most recent failure since start."""
        with self._lock:
            last = dict(self._last_storage_failure) if self._last_storage_failure else None
            return {"count": len(self._storage_errors), "last": last}

    def _handle_result(
        self, target: dict[str, Any], result: dict[str, Any], storage_error: str, ticket: Ticket | None = None,
    ) -> None:
        key = target_key(target)
        with self._lock, held(ticket) as valid:
            if not valid:
                self.logger.debug("忽略已过时的检测结果：%s", target.get("name", "未知目标"))
                return
            # A check can finish after its target was deleted or edited: resolve
            # it against the saved configuration so a queued result can neither
            # resurrect a deleted target nor bypass an alert switch just turned off.
            current = next((t for t in self._targets if target_key(t) == key), None)
            if current is None:
                self.logger.debug("忽略已删除目标的延迟检测结果：%s", target.get("name", "未知目标"))
                return
            if storage_error:
                self.storage.lost(scrub_error(storage_error))
                self._live_results = {**self._live_results, key: dict(result)}
                self._storage_errors = {**self._storage_errors, key: storage_error}
                self._last_storage_failure = {
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "target": redact_text(str(current.get("name") or ""), current.get("address")), "error": scrub_error(storage_error),
                }
            else:
                self.storage.saved()
            if not storage_error and (key in self._live_results or key in self._storage_errors):
                self._live_results = {k: v for k, v in self._live_results.items() if k != key}
                self._storage_errors = {k: v for k, v in self._storage_errors.items() if k != key}
            transition: str | None = None
            try:
                phase = self.maintenance.phase(current, "desktop") if self.maintenance is not None else None
                transition = self._policy.process(current, result, phase)
                if self.maintenance is not None and phase is not None and phase.name != "active" \
                        and (transition == "alert" or result.get("status") == "up"):
                    self.maintenance.settle(key, "desktop")
            except Exception:
                self.logger.exception("处理本机声光告警状态失败：%s", current.get("name", "未知"))
            settings = self._settings
            if transition == "alert":
                self._active_alerts = {**self._active_alerts, key: str(current.get("name") or "未知目标")}
            was_alerting = False
            if transition in ("recovery", "cleared"):
                was_alerting = key in self._active_alerts
                self._active_alerts = {k: v for k, v in self._active_alerts.items() if k != key}
            active_alerts = dict(self._active_alerts)
            self._tray_dirty = True
        if transition == "cleared":
            transition = None
        if transition:
            self._deliver_alert(transition, current, result, settings, was_alerting)
        self.broadcast({
            "type": "state_changed",
            "reason": "result",
            "target_key": key,
            "status": result.get("status"),
            "storage_error": storage_error,
            "transition": transition,
            "active_alerts": active_alerts,
        })

    def _deliver_alert(
        self,
        transition: str,
        target: dict[str, Any],
        result: dict[str, Any],
        settings: dict[str, Any],
        was_alerting: bool,
    ) -> None:
        real = str(target.get("address") or "")
        name, address = redact_text(str(target.get("name") or "未知目标"), real), safe_address(real)
        flash_enabled = as_bool(settings.get("desktop_alert_flash_enabled", True))
        if transition == "alert":
            if as_bool(settings.get("desktop_alert_sound_enabled", True)):
                play_alert_beep(self.logger)
            if flash_enabled:
                detail = redact_text(str(result.get("error_msg") or "连接失败"), real)
                self._notify_tray("网络断开告警", f"{name} {address}\n{detail}".strip())
            self.logger.warning("本机声光告警：%s（%s）", name, address)
        elif transition == "recovery" and was_alerting:
            if as_bool(settings.get("send_recovery_notification", True)) and flash_enabled:
                self._notify_tray("网络恢复", f"{name} {address}\n已恢复正常".strip())
            self.logger.info("本机告警恢复：%s（%s）", name, address)

    def _show_platform_message(self, title: str, text: str) -> None:
        self.logger.error("%s：%s", title, text)
        self._notify_tray(title, text)

    def _notify_tray(self, title: str, message: str) -> None:
        notify = getattr(self.tray, "notify", None)
        if callable(notify):
            notify(without_login(title), without_login(message))

    def _handle_inspection(self, event_type: str, event: dict[str, Any]) -> None:
        state: dict[str, Any] = {"status": event_type.removeprefix("inspection_")}
        if event_type == "inspection_started":
            state.update(total=int(event.get("total", 0)), retry=bool(event.get("retry")))
        elif event_type in ("inspection_progress", "inspection_finished"):
            state.update(summary=dict(event.get("summary") or {}))
        elif event_type == "inspection_error":
            state.update(message=str(event.get("message", "巡检数据保存失败")))
        with self._lock:
            self._inspection_state = state
        self.broadcast({"type": "inspection_progress", "event": event_type, **state})

    def _refresh_tray_if_due(self) -> None:
        update = getattr(self.tray, "update_status", None)
        if not callable(update) or not self._tray_dirty:
            return
        now = time.monotonic()
        if now - self._last_tray_refresh < TRAY_REFRESH_MIN_INTERVAL_SECONDS:
            return
        self._last_tray_refresh = now
        self._tray_dirty = False
        with self._lock:
            targets = self._targets
        try:
            down = int(self.database.get_dashboard_snapshot(targets)["status_counts"].get("down", 0))
            update(down)
        except Exception:
            self.logger.debug("刷新托盘状态失败", exc_info=True)

    # ------------------------------------------------------------------ configuration
    def save_targets_and_settings(self, targets: list[dict[str, Any]], settings: dict[str, Any]) -> None:
        self._save(targets=targets, settings=settings)

    def update_targets(self, targets: list[dict[str, Any]]) -> None:
        self._save(targets=targets, settings=None)

    def update_settings(self, settings: dict[str, Any]) -> None:
        self._save(targets=None, settings=settings)

    def _save(self, *, targets: list[dict[str, Any]] | None, settings: dict[str, Any] | None) -> None:
        with self._lock, self.maintenance.saves_held() if self.maintenance is not None else nullcontext():
            before, plan = self._targets, None
            new_targets = [dict(t) for t in targets] if targets is not None else self._targets
            new_settings = dict(settings) if settings is not None else self._settings
            # Persist first: a failed write must leave memory and disk in agreement.
            if targets is not None:
                new_targets, plan = identify(self.database, new_targets, before)
            try:
                # The database keeps the change only once the files are written.
                with self.database.identity_change(plan) if plan is not None and not plan.is_empty else nullcontext():
                    if targets is not None:
                        self.config.save_targets(new_targets)
                    if settings is not None:
                        self.config.save_settings(new_settings)
            except Exception:
                if targets is not None:
                    self._take_back(before, self._settings if settings is not None else None)
                raise
            self._targets, self._settings = new_targets, new_settings
            self._apply_saved_config(new_targets, new_settings, plan)
            if targets is not None:
                self._follow_names(new_names(before, new_targets))
            active_alerts = dict(self._active_alerts)
            self._tray_dirty = True
        if targets is not None and self.on_targets_saved is not None:
            self.on_targets_saved(before, new_targets)
        if settings is not None and self.on_settings_saved is not None:
            try:
                self.on_settings_saved(dict(new_settings))
            except Exception:
                self.logger.exception("应用新设置时出错")
        self.logger.info("配置已更新")
        self.broadcast({"type": "state_changed", "reason": "config", "active_alerts": active_alerts})

    def _take_back(self, targets: list[dict[str, Any]], settings: dict[str, Any] | None) -> None:
        """Not everything could be written: the files may be new by now, but the database is not."""
        try:
            self.config.save_targets(targets)
            if settings is not None:
                self.config.save_settings(settings)
        except Exception:
            self.logger.exception("保存失败，且配置文件未能还原，下次启动时按配置文件重新核对")

    def _follow_names(self, names: dict[str, str]) -> None:
        """Map position and saved configurations go by name."""
        if not names:
            return
        positions = moved_keys(self._positions, names)
        if positions != self._positions:
            try:
                self.config.save_topology_layout(positions)
                self._positions = positions
            except OSError:
                self.logger.exception("设备改名后，拓扑坐标未能保存")
        move_backup_folders(self.config.config_backups_dir, names, self.logger)

    def _configure_maintenance(
        self, targets: list[dict[str, Any]], settings: dict[str, Any], renames: dict[str, str] | None = None,
    ) -> None:
        windows, problems = parse_windows(settings.get("maintenance_windows"))
        self._calendar = Calendar(windows)
        if self.maintenance is None:
            return
        for problem in problems:
            self.logger.warning("%s", problem)
        self.maintenance.configure(targets, windows, grace_seconds(settings.get("maintenance_grace_seconds")),
                                   renames=renames)

    def _apply_saved_config(self, targets: list[dict[str, Any]], settings: dict[str, Any], plan: Plan | None = None) -> None:
        """Called under the lock: push saved config to the engines and prune stale state."""
        renames = plan.renames if plan is not None else {}
        self._configure_maintenance(targets, settings, renames)
        if renames and plan is not None:
            self.monitor.update_targets(targets, plan.moved)
            self._policy.rename_keys(renames)
            # The last result says nothing about another address.
            self._live_results = moved_keys(self._live_results, {
                "|".join(old): "|".join(new) for old, new in plan.moved.items() if old[1] == new[1]})
            self._storage_errors = moved_keys(self._storage_errors, renames)
            names = {"|".join(new): new[0] for new in plan.moved.values()}
            self._active_alerts = {key: names.get(key, name) for key, name in moved_keys(self._active_alerts, renames).items()}
        else:
            self.monitor.update_targets(targets)
        self.alert_engine.settings = settings
        update_notifier = getattr(self.notifier, "update_settings", None)
        if callable(update_notifier):
            update_notifier(settings)
        level_name = str(settings.get("log_level", "INFO")).upper()
        # setLevel raises ValueError on an unknown name, which would abort the save.
        self.logger.setLevel(getattr(logging, level_name, logging.INFO))
        self._policy.update_settings(settings)
        self._policy.sync_targets(targets)
        valid_keys = {target_key(t) for t in targets}
        self._live_results = {k: v for k, v in self._live_results.items() if k in valid_keys}
        self._storage_errors = {k: v for k, v in self._storage_errors.items() if k in valid_keys}
        desktop_enabled = as_bool(settings.get("desktop_alert_enabled", True))
        alert_keys = {
            target_key(t)
            for t in targets
            if desktop_enabled
            and as_bool(t.get("alert_enabled", True))
            and as_bool(t.get("desktop_alert_enabled", True))
        }
        self._active_alerts = {k: v for k, v in self._active_alerts.items() if k in alert_keys}
        if not desktop_enabled:
            self._policy.reset()

    def save_topology_positions(self, positions: dict[str, dict[str, float]]) -> None:
        new_positions: dict[str, dict[str, float]] = {}
        for name, coords in positions.items():
            try:
                new_positions[str(name)] = {"x": round(float(coords["x"]), 1), "y": round(float(coords["y"]), 1)}
            except (KeyError, TypeError, ValueError):
                continue
        with self._lock:
            self.config.save_topology_layout(new_positions)
            self._positions = new_positions
        self.broadcast({"type": "state_changed", "reason": "topology"})

    # ------------------------------------------------------------------ monitoring control
    def _set_tray_paused(self, paused: bool) -> None:
        if self.tray is not None:
            try:
                self.tray.paused = paused
            except Exception:
                pass

    def pause_monitoring(self) -> None:
        self.monitor.pause()
        self._set_tray_paused(True)
        self.broadcast({"type": "state_changed", "reason": "paused"})

    def resume_monitoring(self) -> None:
        self.monitor.resume()
        self._set_tray_paused(False)
        self.broadcast({"type": "state_changed", "reason": "resumed"})

    def check_all_now(self) -> int:
        return int(self.monitor.check_now() or 0)

    def start_website_inspection(self, retry_only: bool = False) -> int:
        if retry_only:
            return int(self.monitor.retry_inspection_failures(self.monitor.last_inspection_run_id) or 0)
        return int(self.monitor.check_websites_now() or 0)
