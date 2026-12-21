"""Platform events: persistent, widespread and common-cause unknowns (F02 R2.1, R2.2).

Unknown results neither open nor close device incidents, so a broken collector
would otherwise go silent. This engine turns such unknowns into platform events:

* common cause  ``common:{kind}:{check_type}`` - within 120 seconds the same
  collector error hits at least ``aggregate_min_checks`` checks of one type;
* single check  ``unknown:{target_key}`` - one check unknown for
  ``unknown_escalate_cycles`` consecutive results;
* global        ``unknown:global`` - at least ``unknown_escalate_percent`` % of the
  enabled checks have been unknown at least twice in a row.

Priority is common > single > global. Check identity is ``MonitorDatabase.target_key``.
"""
from __future__ import annotations

import collections
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from app.core.result_kinds import INTERNAL, KIND_LABELS
from app.utils.database import MonitorDatabase

WINDOW_SECONDS = 120
# A check counts towards the global ratio only after this many unknowns in a row.
GLOBAL_MIN_STREAK = 2
GLOBAL_RULE = "unknown:global"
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


@dataclass
class _OpenEvent:
    rule_key: str
    title: str
    affected: dict[str, str] = field(default_factory=dict)  # target_key -> name
    # Loaded from the database after a restart: affected keys are rebuilt by observation.
    restored: bool = False
    restored_names: frozenset[str] = frozenset()

    def snapshot(self) -> PlatformEvent:
        names = set(self.affected.values()) | self.restored_names
        return PlatformEvent(self.rule_key, self.title, tuple(sorted(names)))


def _check_type_of_key(key: str) -> str:
    return key.rsplit("|", 1)[-1].lower()


class PlatformEventEngine:
    """Thread-safe: ``observe`` runs on every monitor worker thread."""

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

    def restore(self, events: Iterable[PlatformEvent]) -> None:
        """Adopt events still open in the database so the same rule is not reopened."""
        with self._lock:
            for event in events:
                self._open.setdefault(event.rule_key, _OpenEvent(
                    event.rule_key, event.title, restored=True, restored_names=frozenset(event.affected),
                ))

    def open_events(self) -> list[PlatformEvent]:
        with self._lock:
            return [event.snapshot() for event in self._open.values()]

    def holds_device_alert(self, target: dict[str, Any]) -> bool:
        """Baseline rule (Task 10); no platform event holds device alerts yet."""
        return False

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
            self._latest[key] = kind
            streak = self._streaks.get(key, 0) + 1 if kind else 0
            self._streaks[key] = streak
            while self._window and now - self._window[0][0] > WINDOW_SECONDS:
                self._window.popleft()
            if kind:
                self._window.append((now, kind, check_type, key))
                common = self._open.get(f"common:{kind}:{check_type}")
                if common is not None:
                    common.affected[key] = name
                overall = self._open.get(GLOBAL_RULE)
                if overall is not None and streak >= GLOBAL_MIN_STREAK:
                    overall.affected[key] = name

            closed = [self._open.pop(rule).snapshot() for rule in list(self._open) if self._is_over(self._open[rule])]
            opened: list[PlatformEvent] = []
            if kind:
                # In priority order; each rule sees the events opened before it.
                for rule in (
                    lambda: self._common_due(kind, check_type),
                    lambda: self._single_due(key, name, kind, streak),
                    self._global_due,
                ):
                    event = rule()
                    if event is not None:
                        self._open[event.rule_key] = event
                        opened.append(event.snapshot())
            return opened, closed

    # ------------------------------------------------------------------ rules (called with the lock held)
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
        label = KIND_LABELS.get(kind, (kind, ""))[0]
        title = f"{label}：{len(hit)} 个 {check_type.upper()} 检查项受影响"
        return _OpenEvent(rule_key, title, {key: self._names[key] for key in hit})

    def _single_due(self, key: str, name: str, kind: str, streak: int) -> _OpenEvent | None:
        rule_key = f"unknown:{key}"
        if rule_key in self._open or streak < self._setting("unknown_escalate_cycles"):
            return None
        if any(rule.startswith("common:") and key in event.affected for rule, event in self._open.items()):
            return None
        label = KIND_LABELS.get(kind, (kind, ""))[0]
        return _OpenEvent(rule_key, f"{name} 已连续 {streak} 次无法采集（{label}）", {key: name})

    def _global_due(self) -> _OpenEvent | None:
        enabled = self._enabled or frozenset()
        if GLOBAL_RULE in self._open or not enabled:
            return None
        if any(rule.startswith("common:") for rule in self._open):
            return None
        counted = [key for key in enabled if self._streaks.get(key, 0) >= GLOBAL_MIN_STREAK]
        if len(counted) * 100 < self._setting("unknown_escalate_percent") * len(enabled):
            return None
        percent = len(counted) * 100 // len(enabled)
        return _OpenEvent(GLOBAL_RULE, f"{percent}% 的检查项无法采集", {key: self._names[key] for key in counted})

    def _is_over(self, event: _OpenEvent) -> bool:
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
