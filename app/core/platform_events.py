"""Platform events: persistent, widespread and common-cause unknowns (V4.2 R2.1, R2.2).

Unknown results neither open nor close device incidents, so a broken collector
would otherwise go silent. This engine turns such unknowns into platform events:

* common cause  ``common:{kind}:{check_type}`` - within 120 seconds the same
  collector error hits at least ``aggregate_min_checks`` checks of one type;
* single check  ``unknown:{target_key}`` - one check unknown for
  ``unknown_escalate_cycles`` consecutive results;
* global        ``unknown:global`` - at least ``unknown_escalate_percent`` % of the
  enabled checks have been unknown at least twice in a row.

Priority is common > single > global. Check identity is ``MonitorDatabase.target_key``.

One outage must yield one event: the global rule waits (at most WINDOW_SECONDS) while
a common-cause event can still form among checks not yet heard from, and a global
event that is open anyway is closed silently once open common-cause events account
for every current unknown (``superseded_by``; no recovery message).
"""
from __future__ import annotations

import collections
import itertools
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from app.core.result_kinds import INTERNAL, KIND_LABELS
from app.utils.database import MonitorDatabase

WINDOW_SECONDS = 120
# A check counts towards the global ratio only after this many unknowns in a row.
GLOBAL_MIN_STREAK = 2
GLOBAL_RULE = "unknown:global"
BASELINE_RULE = "baseline:all"
# An undelivered open notification is retried at most this often per event.
NOTIFY_RETRY_SECONDS = 60
# setting -> (default, minimum, maximum); the range matches the settings validator.
_SETTING_LIMITS = {
    "unknown_escalate_cycles": (5, 2, 60),
    "unknown_escalate_percent": (20, 5, 100),
    "aggregate_min_checks": (3, 2, 50),
}


@dataclass(frozen=True)
class PlatformEvent:
    rule_key: str  # "common:{kind}:{check_type}" | "unknown:{target_key}" | "unknown:global" | "baseline:all"
    title: str
    affected: tuple[str, ...]  # check names, sorted
    # Whether the open notification reached the operator (meaningful on closed events).
    open_notified: bool = field(default=True, compare=False)
    # This open episode, unique within the engine: a late delivery result only marks its own episode.
    event_id: int = field(default=0, compare=False)
    # The platform_events row that records this episode (None until it is stored).
    row_id: int | None = field(default=None, compare=False)
    # The open notification was still being sent when this snapshot was taken.
    in_flight: bool = field(default=False, compare=False)
    # Set on a close: the common-cause rule that took this event over (closed without a message).
    superseded_by: str | None = field(default=None, compare=False)


def _common_title(kind: str, check_type: str, count: int) -> str:
    label = KIND_LABELS.get(kind, (kind, ""))[0]
    return f"{label}：{count} 个 {check_type.upper()} 检查项受影响"


@dataclass
class _OpenEvent:
    rule_key: str
    title: str
    affected: dict[str, str] = field(default_factory=dict)  # target_key -> name
    # Loaded from the database after a restart: affected keys are rebuilt by observation.
    restored: bool = False
    restored_names: frozenset[str] = frozenset()
    # Whether the open notification was delivered; restored from the event's row after a restart.
    notified: bool = False
    last_attempt: float = 0.0
    # A thread is sending the open notification right now; nobody else may.
    sending: bool = False
    serial: int = 0
    row_id: int | None = None

    def snapshot(self) -> PlatformEvent:
        names = tuple(sorted(set(self.affected.values()) | self.restored_names))
        title = self.title
        if self.rule_key.startswith("common:"):
            _, kind, check_type = self.rule_key.split(":", 2)
            title = _common_title(kind, check_type, len(names))
        return PlatformEvent(self.rule_key, title, names, open_notified=self.notified, event_id=self.serial,
                             row_id=self.row_id, in_flight=self.sending)


def _check_type_of_key(key: str) -> str:
    return key.rsplit("|", 1)[-1].lower()


class PlatformEventEngine:
    """Thread-safe: ``observe`` runs on every monitor worker thread, ``tick`` on a timer.

    ``observe`` records one result and judges the rules; ``tick`` only judges them, so
    whatever depends on time alone (the end of a wait, a notification retry) happens on
    time even when no result arrives. Each open notification is claimed by one caller at
    a time (``sending``) until ``mark_notified`` or ``release_notification``.
    """

    def __init__(self, settings: dict[str, Any], *, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self._clock = clock
        self._lock = threading.Lock()
        self._window: collections.deque[tuple[float, str, str, str]] = collections.deque()
        # Latest unknown kind per check (None once it reported anything else).
        self._latest: dict[str, str | None] = {}
        self._streaks: dict[str, int] = {}
        self._names: dict[str, str] = {}
        self._enabled: frozenset[str] | None = None
        self._open: dict[str, _OpenEvent] = {}
        # Latest status per check, and the enabled LAN baseline points (key -> name).
        self._status: dict[str, str] = {}
        self._baselines: dict[str, str] = {}
        self._baselines_known = False
        self._serials = itertools.count(1)
        # When each check last reported anything, and since when the global rule has been waiting.
        self._seen: dict[str, float] = {}
        self._global_waiting_since: float | None = None
        self._fresh_since = float("-inf")

    def _setting(self, name: str) -> int:
        default, low, high = _SETTING_LIMITS[name]
        try:
            value = int(self.settings.get(name, default))
        except (TypeError, ValueError):
            value = default
        return min(high, max(low, value))

    def set_enabled_checks(self, keys: Iterable[str]) -> None:
        enabled = frozenset(keys)
        with self._lock:
            self._enabled = enabled
            for state in (self._latest, self._streaks, self._names, self._status, self._seen):
                for key in [key for key in state if key not in enabled]:
                    del state[key]

    def set_baselines(self, baselines: dict[str, str]) -> None:
        """Declare the enabled LAN baseline points (check key -> name)."""
        with self._lock:
            self._baselines = dict(baselines)
            self._baselines_known = True

    def restore(self, events: Iterable[PlatformEvent]) -> None:
        """Adopt events still open in the database so the same rule is not reopened.

        An event whose open notification was never delivered is retried, the first
        time a full retry interval after the restart.
        """
        with self._lock:
            now = self._clock()
            for event in events:
                if event.rule_key in self._open:
                    continue
                self._open[event.rule_key] = _OpenEvent(
                    event.rule_key, event.title, restored=True, restored_names=frozenset(event.affected),
                    notified=event.open_notified, last_attempt=now, serial=next(self._serials), row_id=event.row_id,
                )

    def due_notifications(self) -> list[PlatformEvent]:
        """Open events whose open notification is still undelivered and due for a retry.

        Each returned event counts as attempted now and is the caller's to send: report
        the outcome with ``mark_notified`` or ``release_notification``.
        """
        with self._lock:
            now = self._clock()
            due = []
            for event in self._open.values():
                if not event.notified and not event.sending and now - event.last_attempt >= NOTIFY_RETRY_SECONDS:
                    event.last_attempt, event.sending = now, True
                    due.append(event.snapshot())
            return due

    def _find(self, event_id: int) -> _OpenEvent | None:
        return next((event for event in self._open.values() if event.serial == event_id), None)

    def attach_row(self, event_id: int, row_id: int) -> None:
        """Remember the database row of an open episode."""
        with self._lock:
            event = self._find(event_id)
            if event is not None:
                event.row_id = row_id

    def mark_notified(self, event_id: int) -> int | None:
        """The open notification of episode ``event_id`` got through; returns its row id if known.

        Matched by episode, not by rule: a late result for an episode that has since
        closed never marks a newer episode of the same rule as delivered.
        """
        with self._lock:
            event = self._find(event_id)
            if event is None:
                return None
            event.notified, event.sending = True, False
            return event.row_id

    def release_notification(self, event_id: int) -> None:
        """The open notification of episode ``event_id`` did not get through; it may be retried."""
        with self._lock:
            event = self._find(event_id)
            if event is not None:
                event.sending = False

    def restart_wait(self) -> None:
        """Monitoring stood still (sleep, pause): that time is no waiting, and results from
        before it no longer count towards the global rule until the check has reported again."""
        with self._lock:
            self._global_waiting_since = None
            self._fresh_since = self._clock()

    def tick(self) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Judge the rules without a new result; return (events opened now, events closed now)."""
        with self._lock:
            now = self._clock()
            self._forget_old_records(now)
            return self._judge(now, [])

    def _forget_old_records(self, now: float) -> None:
        while self._window and now - self._window[0][0] > WINDOW_SECONDS:
            self._window.popleft()

    def is_notified(self, event_id: int) -> bool:
        with self._lock:
            event = self._find(event_id)
            return event is not None and event.notified

    def open_events(self) -> list[PlatformEvent]:
        with self._lock:
            return [event.snapshot() for event in self._open.values()]

    def holds_device_alert(self, target: dict[str, Any]) -> bool:
        """True while all baseline points are down and this non-baseline check is down."""
        key = MonitorDatabase.target_key(target)
        with self._lock:
            if BASELINE_RULE not in self._open or target.get("baseline") or key in self._baselines:
                return False
            return self._status.get(key) == "down"

    def _baselines_all_down(self) -> bool:
        # An unknown or not-yet-seen baseline counts as neither up nor down: the rule stays off.
        return len(self._baselines) >= 2 and all(self._status.get(key) == "down" for key in self._baselines)

    def observe(
        self, target: dict[str, Any], result: dict[str, Any],
    ) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Record one result; return (events opened now, events closed now)."""
        key = MonitorDatabase.target_key(target)
        name = str(target.get("name", ""))
        check_type = str(target.get("check_type", "")).lower()
        kind = str(result.get("error_kind") or INTERNAL) if result.get("status") == "unknown" else None
        with self._lock:
            now = self._clock()
            self._names[key] = name
            self._seen[key] = now
            self._status[key] = str(result.get("status", ""))
            self._latest[key] = kind
            streak = self._streaks.get(key, 0) + 1 if kind else 0
            self._streaks[key] = streak
            self._forget_old_records(now)
            if kind:
                self._window.append((now, kind, check_type, key))
                common = self._open.get(f"common:{kind}:{check_type}")
                if common is not None:
                    common.affected[key] = name
                overall = self._open.get(GLOBAL_RULE)
                if overall is not None and streak >= GLOBAL_MIN_STREAK:
                    overall.affected[key] = name
            # In priority order; each rule sees the events opened before it.
            return self._judge(now, [lambda: self._common_due(kind, check_type),
                                     lambda: self._single_due(key, name, kind, streak)] if kind else [])

    # ------------------------------------------------------------------ rules (called with the lock held)
    def _judge(
        self, now: float, rules: list[Callable[[], _OpenEvent | None]],
    ) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Close what is over, then open what is due: ``rules`` of the new result, then those of time and state."""
        closed = [self._open.pop(rule).snapshot() for rule in list(self._open) if self._is_over(self._open[rule])]
        opened: list[PlatformEvent] = []

        def run(rule: Callable[[], _OpenEvent | None]) -> None:
            event = rule()
            if event is not None:
                event.last_attempt, event.sending = now, True  # the caller sends it
                event.serial = next(self._serials)
                self._open[event.rule_key] = event
                opened.append(event.snapshot())

        for rule in (*rules, lambda: self._global_due(now)):
            run(rule)
        superseded = self._superseded_global()
        if superseded is not None:
            closed.append(superseded)
        run(self._baseline_due)
        return opened, closed

    def _baseline_due(self) -> _OpenEvent | None:
        if BASELINE_RULE in self._open or not self._baselines_all_down():
            return None
        return _OpenEvent(
            BASELINE_RULE, f"全部内网基准点异常：{len(self._baselines)} 个基准点无响应", dict(self._baselines))

    def _common_due(self, kind: str, check_type: str) -> _OpenEvent | None:
        rule_key = f"common:{kind}:{check_type}"
        if rule_key in self._open:
            return None
        hit = {
            key for _, item_kind, item_type, key in self._window
            if item_kind == kind and item_type == check_type and self._latest.get(key) == kind
        }
        if len(hit) < self._setting("aggregate_min_checks"):
            return None
        return _OpenEvent(rule_key, _common_title(kind, check_type, len(hit)), {key: self._names[key] for key in hit})

    def _single_due(self, key: str, name: str, kind: str, streak: int) -> _OpenEvent | None:
        rule_key = f"unknown:{key}"
        if rule_key in self._open or streak < self._setting("unknown_escalate_cycles"):
            return None
        if any(rule.startswith("common:") and key in event.affected for rule, event in self._open.items()):
            return None
        label = KIND_LABELS.get(kind, (kind, ""))[0]
        return _OpenEvent(rule_key, f"{name} 已连续 {streak} 次无法采集（{label}）", {key: name})

    def _global_due(self, now: float) -> _OpenEvent | None:
        enabled = self._enabled or frozenset()
        if GLOBAL_RULE in self._open or not enabled:
            return None
        counted = [key for key in enabled if self._streaks.get(key, 0) >= GLOBAL_MIN_STREAK
                   and self._seen.get(key, float("-inf")) >= self._fresh_since]
        if any(rule.startswith("common:") for rule in self._open) or \
                len(counted) * 100 < self._setting("unknown_escalate_percent") * len(enabled):
            self._global_waiting_since = None
            return None
        if self._common_cause_forming(set(counted)):
            if self._global_waiting_since is None:
                self._global_waiting_since = now
            if now - self._global_waiting_since < WINDOW_SECONDS:
                return None
        self._global_waiting_since = None
        percent = len(counted) * 100 // len(enabled)
        return _OpenEvent(GLOBAL_RULE, f"{percent}% 的检查项无法采集", {key: self._names[key] for key in counted})

    def _common_cause_forming(self, counted: set[str]) -> bool:
        """Can a common-cause event still form that would cover some of ``counted``?

        True when a (kind, check type) group in the window that includes a counted
        check has fewer than ``aggregate_min_checks`` checks, but enough checks of that
        type have not reported since the group's first record to still reach it.
        """
        need = self._setting("aggregate_min_checks")
        groups: dict[tuple[str, str], tuple[float, set[str]]] = {}
        for at, kind, check_type, key in self._window:  # oldest first
            if self._latest.get(key) == kind:
                groups.setdefault((kind, check_type), (at, set()))[1].add(key)
        for (kind, check_type), (start, keys) in groups.items():
            if f"common:{kind}:{check_type}" in self._open or len(keys) >= need or not keys & counted:
                continue
            silent = sum(1 for key in self._enabled or () if _check_type_of_key(key) == check_type
                         and key not in keys and self._seen.get(key, float("-inf")) < start)
            if len(keys) + silent >= need:
                return True
        return False

    def _superseded_global(self) -> PlatformEvent | None:
        """Close the global event silently once open common-cause events cover every current unknown."""
        overall = self._open.get(GLOBAL_RULE)
        commons = [(rule, event) for rule, event in self._open.items() if rule.startswith("common:")]
        if overall is None or not commons:
            return None
        enabled = self._enabled or frozenset()
        if overall.restored and any(key not in self._latest for key in enabled):
            return None  # restored: wait until every check has reported again
        unknown = {key for key in enabled if self._latest.get(key)}
        covered = set().union(*(set(event.affected) for _, event in commons))
        if not unknown or not unknown <= covered:
            return None
        del self._open[GLOBAL_RULE]
        return replace(overall.snapshot(), superseded_by=", ".join(sorted(rule for rule, _ in commons)))

    def _is_over(self, event: _OpenEvent) -> bool:
        if event.rule_key == BASELINE_RULE:
            if not self._baselines_known:
                return False  # restored before the target list was loaded
            if event.restored and any(key not in self._status for key in self._baselines):
                return False  # restored: wait until every baseline has reported again
            return not self._baselines_all_down()
        if event.rule_key == GLOBAL_RULE:
            enabled = self._enabled or frozenset()
            if event.restored and any(key not in self._latest for key in enabled):
                return False
            unknown = sum(1 for key in enabled if self._latest.get(key))
            return unknown * 100 < self._setting("unknown_escalate_percent") * len(enabled) or not enabled
        if event.rule_key.startswith("unknown:"):
            key = event.rule_key[len("unknown:"):]
            if self._enabled is not None and key not in self._enabled:
                return True
            return key in self._latest and self._latest[key] is None
        if event.rule_key.startswith("common:"):
            _, kind, check_type = event.rule_key.split(":", 2)
            candidates = set(event.affected)
            if event.restored:
                candidates |= {key for key in self._enabled or () if _check_type_of_key(key) == check_type}
            if self._enabled is not None:
                candidates &= self._enabled
            if any(key not in self._latest for key in candidates):
                return False
            return all(self._latest[key] != kind for key in candidates)
        return False
