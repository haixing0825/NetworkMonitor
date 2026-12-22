"""Failure-threshold, cooldown, correlation suppression, mute, and resource warning alert logic."""
from __future__ import annotations

import collections
import dataclasses
import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from app.core.desktop_alert import as_bool
from app.core.ops_reports import find_down_ancestor
from app.core.platform_events import BASELINE_RULE, PlatformEvent, PlatformEventEngine
from app.integrations.wechat import WeChatNotifier
from app.utils.database import MonitorDatabase

_CORRELATION_WINDOW_SECONDS = 60
# Platform event notifications list at most this many affected checks.
_PLATFORM_LIST_LIMIT = 20


def is_target_muted(target: dict[str, Any], now: datetime | None = None) -> bool:
    """Return True if a target is currently inside a temporary maintenance mute window."""
    raw = str(target.get("muted_until") or "").strip()
    if not raw:
        return False
    try:
        until = datetime.fromisoformat(raw)
        if until.tzinfo is not None:
            until = until.replace(tzinfo=None)
    except ValueError:
        return False
    current = now or datetime.now()
    return current < until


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
    ) -> None:
        self.platform_events = PlatformEventEngine(settings, clock=platform_clock)
        self.settings = settings
        self.notifier = notifier
        self.logger = logger
        self._state_store = state_store
        self._event_queue = event_queue
        # Keeps judging platform events, their database writes and queue pushes in one order.
        # Never held while a notification is being sent.
        self._platform_io_lock = threading.Lock()
        # Left over from a failed database write, retried by the next step: open events
        # (event id -> event, opened_at) and rows whose delivery is not recorded yet.
        self._unsaved_events: dict[int, tuple[PlatformEvent, str]] = {}
        self._unsaved_delivered: set[int] = set()
        self._restore_platform_events()
        self._states = self._load_states()
        self._warning_cooldowns: dict[str, datetime] = {}
        # Consecutive slow 'up' results per target, for slow_warning_consecutive.
        self._slow_streaks: dict[str, int] = {}
        self._recent_failures: collections.deque[tuple[float, str, str]] = collections.deque()
        self._last_correlation_alert: datetime | None = None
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

    def update_targets_topology(self, targets: list[dict[str, Any]]) -> None:
        """Sync target definitions so parent-dependency suppression stays current."""
        with self._lock:
            self._targets_by_name = {str(t.get("name", "")): t.copy() for t in targets if t.get("name")}
        enabled = [
            t for t in targets
            if t.get("enabled", True) and all(field in t for field in ("name", "address", "check_type"))
        ]
        self.platform_events.set_enabled_checks(MonitorDatabase.target_key(t) for t in enabled)
        self.platform_events.set_baselines({
            MonitorDatabase.target_key(t): str(t["name"]) for t in enabled if as_bool(t.get("baseline"), default=False)
        })

    def _restore_platform_events(self) -> None:
        if self._state_store is None:
            return
        try:
            rows = self._state_store.list_platform_events(open_only=True, limit=500)
        except Exception:
            self.logger.exception("读取未关闭的平台事件失败")
            return
        self.platform_events.restore(
            PlatformEvent(str(row["rule_key"]), str(row["title"]), tuple(row.get("affected") or ()),
                          open_notified=bool(row.get("open_notified")), row_id=row.get("id"))
            for row in reversed(rows)
        )

    def _observe_platform(self, target: dict[str, Any], result: dict[str, Any]) -> None:
        """Feed every result to the platform event rules."""
        self._platform_step(lambda: self.platform_events.observe(target, result))

    def tick_platform_events(self, *, evaluate: bool = True) -> None:
        """The scheduler's timed check: end waits and retry notifications without a new result.

        With ``evaluate`` off (monitoring paused) nothing is judged, since the last results
        say nothing about now; only what was already found is still delivered.
        """
        if not evaluate:
            self.platform_events.restart_wait()
        self._platform_step(self.platform_events.tick if evaluate else lambda: ([], []))

    def restart_platform_wait(self) -> None:
        self.platform_events.restart_wait()

    def _platform_step(self, judge: Callable[[], tuple[list[PlatformEvent], list[PlatformEvent]]]) -> None:
        """Judge, record the outcome in the same order, then notify outside every lock."""
        outbox: list[tuple[str, PlatformEvent, str]] = []
        with self._platform_io_lock:
            # Judging and recording are one step: otherwise a second thread could record the
            # close of an event before the first one has recorded its opening.
            try:
                opened, closed = judge()
            except Exception:
                self.logger.exception("平台事件判定失败")
                return
            self._save_pending_platform_state()
            for action, events in (("close", closed), ("open", opened)):
                for event in events:
                    self._record_platform_event(action, event, outbox)
        if any(event.rule_key == BASELINE_RULE for event in (*opened, *closed)):
            with self._lock:
                self._baseline_hold_logged.clear()  # a new hold episode logs again
        for item in outbox:
            self._notify_platform_event(*item)
        # Retry open notifications that did not get through (e.g. the webhook host
        # needs the same broken DNS); at most once per minute per event.
        for event in self.platform_events.due_notifications():
            self._notify_platform_event("open", event, datetime.now().isoformat(timespec="seconds"))

    def _save_pending_platform_state(self) -> None:
        """Write what an earlier database error left unsaved, so a restart neither forgets nor repeats it."""
        if self._state_store is None or not (self._unsaved_events or self._unsaved_delivered):
            return
        try:
            for event_id, (event, stamp) in list(self._unsaved_events.items()):
                row_id = self._state_store.open_platform_event(event, stamp)
                self.platform_events.attach_row(event_id, row_id)
                del self._unsaved_events[event_id]
                if self.platform_events.is_notified(event_id):
                    self._unsaved_delivered.add(row_id)
            for row_id in list(self._unsaved_delivered):
                self._state_store.mark_platform_event_notified(row_id)
                self._unsaved_delivered.discard(row_id)
        except Exception as exc:
            self.logger.warning("平台事件状态仍无法保存：%s", exc)

    def _record_platform_event(
        self, action: str, event: PlatformEvent, outbox: list[tuple[str, PlatformEvent, str]],
    ) -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        # A global event taken over by a common-cause event closes without a recovery message.
        note = (f"已并入共因事件 {event.superseded_by}，未单独发送恢复通知"
                if action == "close" and event.superseded_by else None)
        if self._state_store is not None:
            try:
                if action == "open":
                    row_id = self._state_store.open_platform_event(event, stamp)
                    self.platform_events.attach_row(event.event_id, row_id)
                    event = dataclasses.replace(event, row_id=row_id)
                else:
                    self._unsaved_events.pop(event.event_id, None)
                    self._state_store.close_platform_event(
                        event.rule_key, stamp, title=event.title, affected=event.affected, row_id=event.row_id,
                        note=note,
                    )
            except Exception:
                self.logger.exception("保存平台事件失败：%s", event.title)
                if action == "open":
                    self._unsaved_events[event.event_id] = (event, stamp)
        if self._event_queue is not None:
            self._event_queue.put({
                "event": "platform_event", "action": action, "rule_key": event.rule_key,
                "title": event.title, "affected": list(event.affected),
            })
        if note is not None:
            self.logger.info("平台事件关闭：%s（%s）", event.title, note)
            return
        self.logger.info("平台事件%s：%s", "开启" if action == "open" else "关闭", event.title)
        outbox.append((action, event, stamp))

    def _notify_platform_event(self, action: str, event: PlatformEvent, stamp: str) -> None:
        delivered = False
        try:
            delivered = bool(self.notifier.send_markdown(self._platform_message(action, event, stamp)))
        except Exception:
            self.logger.exception("平台事件通知发送异常：%s", event.title)
        finally:
            if action == "open" and not delivered:
                self.platform_events.release_notification(event.event_id)
        if not delivered:
            self.logger.error("平台事件通知发送失败：%s", event.title)
        elif action == "open":
            marked = self.platform_events.mark_notified(event.event_id)
            row_id = event.row_id if event.row_id is not None else marked
            if row_id is not None and self._state_store is not None:
                try:
                    self._state_store.mark_platform_event_notified(row_id)
                except Exception:
                    self.logger.exception("保存平台事件通知状态失败：%s", event.title)
                    with self._platform_io_lock:
                        self._unsaved_delivered.add(row_id)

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
        with self._lock:
            self._slow_streaks[key] = self._slow_streaks.get(key, 0) + 1 if slow else 0

    def process(self, target: dict[str, Any], result: dict[str, Any]) -> str | None:
        """Process one result, without holding state locks during webhook I/O."""
        self._observe_platform(target, result)
        self._update_slow_streak(target, result)
        t_name = str(target.get("name", ""))
        if t_name:
            with self._lock:
                self._latest_status_by_name[t_name] = str(result.get("status", "unknown"))
                self._targets_by_name.setdefault(t_name, target.copy())
                down_ancestor = (
                    find_down_ancestor(target, self._latest_status_by_name, self._targets_by_name)
                    if result.get("status") == "down"
                    else None
                )
            if down_ancestor:
                self.logger.info("目标 %s 因上游 %s 故障，已抑制重复告警", t_name, down_ancestor)
                return None

        if self.platform_events.holds_device_alert(target):
            key = self._key(target)
            with self._lock:
                first = key not in self._baseline_hold_logged
                self._baseline_hold_logged.add(key)
            if first:  # once per hold episode, not every cycle
                self.logger.info("目标 %s 因全部内网基准点异常，已暂缓告警", t_name)
            return None

        if is_target_muted(target):
            return None

        with self._lock:
            action, content = self._reserve_notification(target, result)

        if action is None:
            # Check performance / SNMP resource / TLS expiry warnings on healthy checks.
            if target.get("alert_enabled", True) and result.get("status") == "up":
                return self._maybe_send_warning(target, result)
            return None

        if action == "correlation":
            delivered = self.notifier.send_markdown(content)
            return "correlation" if delivered else None

        delivered = self.notifier.send_markdown(content)
        correction_content = ""
        with self._lock:
            state = self._states[self._key(target)]
            if state.get("notifying") != action:
                return None
            state["notifying"] = None
            if delivered and action == "alert":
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
            self._persist_state_locked(self._key(target), state)
        if correction_content:
            corrected = self.notifier.send_markdown(correction_content)
            with self._lock:
                state = self._states[self._key(target)]
                if state.get("notifying") == "alert":
                    state["notifying"] = None
                    if corrected:
                        state["alerted"] = True
                        state["last_alert"] = datetime.now()
                    self._persist_state_locked(self._key(target), state)
            return "alert" if corrected else "recovery"
        return action if delivered else None

    def _maybe_send_warning(self, target: dict[str, Any], result: dict[str, Any]) -> str | None:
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
        with self._lock:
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

    def _reserve_notification(self, target: dict[str, Any], result: dict[str, Any]) -> tuple[str | None, str]:
        """Atomically update health state and reserve one notification, if due."""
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
                    self._persist_state_locked(key, state)
                    return "recovery", self._recovery_message(target, result)
                return None, ""
            if not state["notifying"]:
                state.update({"failures": 0, "alerted": False, "last_alert": None})
                self._persist_state_locked(key, state)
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
        if state["failures"] >= threshold and due and not state["notifying"]:
            corr_threshold = max(0, int(self.settings.get("correlation_alert_threshold", 0) or 0))
            if corr_threshold >= 2:
                mono_now = time.monotonic()
                while self._recent_failures and mono_now - self._recent_failures[0][0] > _CORRELATION_WINDOW_SECONDS:
                    self._recent_failures.popleft()
                self._recent_failures.append((mono_now, key, str(target.get("name", ""))))
                distinct_names = list(dict.fromkeys(item[2] for item in self._recent_failures))
                if len(distinct_names) >= corr_threshold:
                    state["alerted"] = True
                    state["last_alert"] = now
                    self._persist_state_locked(key, state)
                    if self._last_correlation_alert is None or now - self._last_correlation_alert >= cooldown:
                        self._last_correlation_alert = now
                        return "correlation", self._correlation_message(distinct_names, result.get("check_time", ""))
                    # Suppress individual storm alert within active correlation cooldown.
                    return None, ""

            state["notifying"] = "alert"
            self._persist_state_locked(key, state)
            return "alert", self._failure_message(target, result, state["failures"])
        self._persist_state_locked(key, state)
        return None, ""

    @staticmethod
    def _failure_message(target: dict[str, Any], result: dict[str, Any], failures: int) -> str:
        detail_line = f"> **详情**：{result['detail']}\n" if result.get("detail") else ""
        return (
            "# <font color=\"warning\">网哨告警</font>\n"
            f"> **故障对象**：{target['name']}\n"
            f"> **地址**：{target['address']}\n"
            f"> **检测类型**：{target['check_type'].upper()}\n"
            f"> **连续失败**：{failures} 次\n"
            f"> **错误信息**：{result.get('error_msg') or '连接失败'}\n"
            f"{detail_line}"
            f"> **时间**：{result['check_time']}"
        )

    @staticmethod
    def _recovery_message(target: dict[str, Any], result: dict[str, Any]) -> str:
        detail_line = f"> **详情**：{result['detail']}\n" if result.get("detail") else ""
        return (
            "# <font color=\"info\">网哨恢复</font>\n"
            f"> **恢复对象**：{target['name']}\n"
            f"> **地址**：{target['address']}\n"
            f"> **检测类型**：{target['check_type'].upper()}\n"
            f"{detail_line}"
            f"> **时间**：{result['check_time']}"
        )

    @staticmethod
    def _platform_message(action: str, event: PlatformEvent, stamp: str) -> str:
        names = list(event.affected)
        listed = "、".join(names[:_PLATFORM_LIST_LIMIT])
        if len(names) > _PLATFORM_LIST_LIMIT:
            listed += f" 等 {len(names) - _PLATFORM_LIST_LIMIT} 项"
        prefix = "【平台事件】" if action == "open" else "【平台恢复】"
        # Closing an event whose open notification never arrived: say what it was.
        missed = "（此前的平台事件通知未能送达）\n" if action == "close" and not event.open_notified \
            and not event.in_flight else ""
        return (
            f"{prefix}{event.title}\n"
            f"{missed}"
            f"> **受影响检查项**：{listed or '-'}\n"
            f"> **时间**：{stamp}"
        )

    @staticmethod
    def _correlation_message(names: list[str], check_time: str) -> str:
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
        joined = "；".join(warnings)
        return (
            "# <font color=\"warning\">网哨资源 / 性能预警</font>\n"
            f"> **对象**：{target['name']}（{target['address']}）\n"
            f"> **预警内容**：{joined}\n"
            f"> **时间**：{result.get('check_time') or datetime.now().isoformat(timespec='seconds')}"
        )
