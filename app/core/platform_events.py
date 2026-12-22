"""Platform events: persistent, widespread and common-cause unknowns (V4.2 R2.1, R2.2).

Unknown results neither open nor close device incidents, so a broken collector
would otherwise go silent. This engine turns such unknowns into platform events:

* common cause  ``common:{kind}:{check_type}`` - within 120 seconds the same
  collector error hits at least ``aggregate_min_checks`` checks of one type;
* single check  ``unknown:{target_key}`` - one check unknown for
  ``unknown_escalate_cycles`` consecutive results;
* global        ``unknown:global`` - at least ``unknown_escalate_percent`` % of the
  enabled checks have been unknown at least twice in a row.

Check identity is ``MonitorDatabase.target_key``; a cause is (error kind, check type).

One fault, one open notification. The same strategy serves all three rules:

* Priority is common > single > global. A check whose current cause an open event
  already covers (``_covered``) counts for no other rule.
* Waiting: a broader rule about to repeat a fault, or a narrower one about to be
  overtaken, waits at most WINDOW_SECONDS while a common cause can still form
  (``_hold``). This applies to the global rule and to a further single check of a fault
  already reported for another one. The first single check of a fault never waits.
* Merging: when a common cause forms, the open events that are the same fault become
  part of it (``_merge``): closed without a message, while the common event keeps their
  first occurrence, their names and the state of their notification - delivered means
  no second one, being sent means its result counts, failed means the common one is sent.
* The same fault means the same cause, and that no check that joins was seen without it
  later than WINDOW_SECONDS after the fault began. Otherwise it is new information and is
  notified: hiding a new outage behind an old single failure would be worse than two messages.
  The same holds while an old common event is still open: checks that fail that much later,
  or fail again after having worked for that long, are not covered by it. One or two are
  judged like any other check; enough of them for a common cause renew the event.
"""
from __future__ import annotations

import collections
import itertools
import threading
import time
from collections.abc import Callable, Iterable, Mapping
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
    # Set on an open: the caller sends the open notification (False: a merged event's one counts).
    needs_notice: bool = field(default=True, compare=False)
    # The rules of the events merged into this one, and their episodes when merged just now.
    merged_from: tuple[str, ...] = field(default=(), compare=False)
    merged_ids: tuple[int, ...] = field(default=(), compare=False)
    # When the first occurrence was recorded, if a merged event had recorded it.
    opened_at: str | None = field(default=None, compare=False)
    # What a restart needs besides the names: check key -> name, causes, seconds since the fault began.
    keys: Mapping[str, str] = field(default_factory=dict, compare=False)
    causes: tuple[tuple[str, str], ...] = field(default=(), compare=False)
    age_seconds: float = field(default=0.0, compare=False)
    # Set on a close: nothing recovered, its checks are no longer monitored.
    dropped: bool = field(default=False, compare=False)
    # Set on a close: affected checks that still cannot be collected (for another reason, or too few).
    remaining: tuple[str, ...] = field(default=(), compare=False)


def _common_title(kind: str, check_type: str, count: int) -> str:
    label = KIND_LABELS.get(kind, (kind, ""))[0]
    return f"{label}：{count} 个 {check_type.upper()} 检查项受影响"


@dataclass
class _OpenEvent:
    rule_key: str
    title: str
    affected: dict[str, str] = field(default_factory=dict)  # target_key -> name
    # None: unknown (a row written before causes were stored).
    causes: frozenset[tuple[str, str]] | None = None
    onset: float = 0.0  # when the first of its checks began to fail
    opened_at: str | None = None
    merged_from: tuple[str, ...] = ()
    merged_ids: tuple[int, ...] = ()
    # Episodes merged into this one whose notification may still be on its way.
    answers_for: frozenset[int] = frozenset()
    # Affected checks that had worked again for a while and then failed anew: not covered.
    left: set[str] = field(default_factory=set)
    # What it covers has changed since the row was last written.
    changed: bool = False
    # Loaded from a row with names only: affected keys are rebuilt by observation.
    restored: bool = False
    restored_names: frozenset[str] = frozenset()
    # Whether the open notification was delivered; restored from the event's row after a restart.
    notified: bool = False
    last_attempt: float = 0.0
    # A thread is sending the open notification right now; nobody else may.
    sending: bool = False
    serial: int = 0
    row_id: int | None = None

    def covers(self, key: str, name: str | None, cause: tuple[str, str]) -> bool:
        member = key in self.affected or (self.restored and name in self.restored_names)
        return member and key not in self.left and (self.causes is None or cause in self.causes)

    def snapshot(self, now: float = 0.0, *, remaining: tuple[str, ...] = ()) -> PlatformEvent:
        names = tuple(sorted(set(self.affected.values()) | self.restored_names))
        title = self.title
        if self.rule_key.startswith("common:"):
            _, kind, check_type = self.rule_key.split(":", 2)
            title = _common_title(kind, check_type, len(names))
        return PlatformEvent(self.rule_key, title, names, open_notified=self.notified, event_id=self.serial,
                             row_id=self.row_id, in_flight=self.sending,
                             needs_notice=not self.notified and not self.answers_for,
                             merged_from=self.merged_from, merged_ids=self.merged_ids, opened_at=self.opened_at,
                             keys={key: name for key, name in self.affected.items() if key not in self.left}, causes=tuple(sorted(self.causes or ())),
                             age_seconds=max(0.0, now - self.onset), remaining=remaining)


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
        # The part of the streak that no open event covered.
        self._loose: dict[str, int] = {}
        # Per check: since when it fails with its latest kind, and when it was last known
        # not to (its previous report, or the time it became known).
        self._onset: dict[str, float] = {}
        self._before: dict[str, float] = {}
        # Since when a check has been without any collection failure.
        self._well_since: dict[str, float] = {}
        self._names: dict[str, str] = {}
        self._enabled: frozenset[str] | None = None
        self._open: dict[str, _OpenEvent] = {}
        # Latest status per check, and the enabled LAN baseline points (key -> name).
        self._status: dict[str, str] = {}
        self._baselines: dict[str, str] = {}
        self._baselines_known = False
        self._serials = itertools.count(1)
        # When each check last reported anything, and since when each rule has been waiting.
        self._seen: dict[str, float] = {}
        self._waiting: dict[str, float] = {}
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
            now = self._clock()
            self._enabled = enabled
            for key in enabled:
                self._before.setdefault(key, now)
            for state in (self._latest, self._streaks, self._loose, self._names, self._status, self._seen,
                          self._onset, self._before, self._well_since):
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
                known = bool(event.keys)
                self._open[event.rule_key] = _OpenEvent(
                    event.rule_key, event.title, dict(event.keys), causes=frozenset(event.causes) or None,
                    onset=now - event.age_seconds, opened_at=event.opened_at, merged_from=event.merged_from,
                    restored=not known, restored_names=frozenset() if known else frozenset(event.affected),
                    notified=event.open_notified, last_attempt=now, serial=next(self._serials), row_id=event.row_id,
                )

    def due_notifications(self, limit: int | None = None) -> list[PlatformEvent]:
        """Open events whose open notification is still undelivered and due for a retry.

        Each returned event counts as attempted now and is the caller's to send: report
        the outcome with ``mark_notified`` or ``release_notification``.
        """
        with self._lock:
            now = self._clock()
            due = []
            for event in self._open.values():
                if limit is not None and len(due) >= limit:
                    break
                if not event.notified and not event.sending and now - event.last_attempt >= NOTIFY_RETRY_SECONDS:
                    event.last_attempt, event.sending = now, True
                    due.append(event.snapshot(now))
            return due

    def _find(self, event_id: int) -> _OpenEvent | None:
        """The open episode ``event_id``, or the one it was merged into with its notification pending."""
        return next((event for event in self._open.values()
                     if event.serial == event_id or event_id in event.answers_for), None)

    def attach_row(self, event_id: int, row_id: int, opened_at: str) -> None:
        """Remember the database row of an open episode."""
        with self._lock:
            event = next((event for event in self._open.values() if event.serial == event_id), None)
            if event is not None:
                event.row_id, event.opened_at = row_id, opened_at

    def take_changed(self) -> list[PlatformEvent]:
        """Open events that checks have joined since the last call; their rows are out of date."""
        with self._lock:
            changed = [event for event in self._open.values() if event.changed]
            for event in changed:
                event.changed = False
            return [event.snapshot(self._clock()) for event in changed]

    def mark_notified(self, event_id: int) -> int | None:
        """The open notification of episode ``event_id`` got through; returns the episode it counts for.

        That is the episode itself or the one it was merged into. Matched by episode, not
        by rule: a late result for an episode that has since closed never marks a newer
        episode of the same rule as delivered.
        """
        with self._lock:
            event = self._find(event_id)
            if event is None:
                return None
            event.notified, event.sending, event.answers_for = True, False, frozenset()
            return event.serial

    def release_notification(self, event_id: int) -> None:
        """The open notification of episode ``event_id`` did not get through; it may be retried."""
        with self._lock:
            event = self._find(event_id)
            if event is not None:
                event.answers_for -= {event_id}
                event.sending = bool(event.answers_for)

    def restart_wait(self) -> None:
        """Monitoring stood still (sleep, pause): that time is no waiting, and results from
        before it no longer count towards the global rule until the check has reported again."""
        with self._lock:
            self._waiting.clear()
            self._fresh_since = self._clock()

    def tick(self) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Judge the rules without a new result; return (events opened now, events closed now)."""
        with self._lock:
            now = self._clock()
            self._forget_old_records(now)
            return self._judge(now, None)

    def _forget_old_records(self, now: float) -> None:
        while self._window and now - self._window[0][0] > WINDOW_SECONDS:
            self._window.popleft()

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
            if kind and self._latest.get(key) != kind:
                self._before[key] = self._seen.get(key, self._before.get(key, float("-inf")))
                self._onset[key] = now
                well = self._well_since.pop(key, None)
                if well is not None and self._before[key] - well > WINDOW_SECONDS:
                    self._leave_open_events(key)
            elif not kind:
                self._well_since.setdefault(key, now)
            single = self._open.get(f"unknown:{key}")
            if kind and single is not None:
                label = KIND_LABELS.get(kind, (kind, ""))[0]
                if f"（{label}）" not in single.title:  # still the same event: it cannot be collected
                    single.title, single.changed = f"{name} 持续无法采集（{label}）", True
            self._names[key] = name
            self._seen[key] = now
            self._status[key] = str(result.get("status", ""))
            self._latest[key] = kind
            self._streaks[key] = self._streaks.get(key, 0) + 1 if kind else 0
            self._forget_old_records(now)
            if kind:
                self._window.append((now, kind, check_type, key))
                self._join_open_events(key, name, (kind, check_type))
            self._loose[key] = self._loose.get(key, 0) + 1 if kind and not self._covered(key) else 0
            return self._judge(now, (kind, check_type) if kind else None)

    def _leave_open_events(self, key: str) -> None:
        """It had recovered from what these events are about; its new failure is another matter."""
        for rule, event in self._open.items():
            if (rule == GLOBAL_RULE or rule.startswith("common:")) and key in event.affected and key not in event.left:
                event.left.add(key)
                event.changed = True

    def _join_open_events(self, key: str, name: str, cause: tuple[str, str]) -> None:
        rules = [f"common:{cause[0]}:{cause[1]}"]
        if self._streaks[key] >= GLOBAL_MIN_STREAK:
            rules.append(GLOBAL_RULE)
        for event in (self._open.get(rule) for rule in rules):
            if event is not None and key not in event.affected and (
                    event.causes is None or (cause in event.causes and self._same_fault({key}, event))):
                event.affected[key] = name
                event.changed = True

    # ------------------------------------------------------------------ rules (called with the lock held)
    def _judge(
        self, now: float, cause: tuple[str, str] | None,
    ) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Close what is over, then open what is due, in priority order: each rule sees the
        events opened before it. ``cause`` is that of the new result, if there is one."""
        closed: list[PlatformEvent] = []
        for rule in [rule for rule, event in self._open.items() if self._is_over(event)]:
            event = self._open.pop(rule)
            closed.append(replace(event.snapshot(now, remaining=self._remaining(event)), dropped=self._dropped(event)))
        opened: list[PlatformEvent] = []

        def add(event: _OpenEvent | None) -> None:
            if event is None:
                return
            event.last_attempt = event.last_attempt or now
            event.sending = not event.notified  # by the caller, or by the merged event's sender
            event.serial = next(self._serials)
            self._open[event.rule_key] = event
            opened.append(event.snapshot(now))

        if cause is not None:
            common = self._common_due(*cause)
            if common is not None:
                closed.extend(self._merge(common, now))
                add(common)
        closed.extend(self._superseded(now))
        due = [key for key, count in self._loose.items() if count >= self._setting("unknown_escalate_cycles")]
        for rule in set(self._waiting) - {GLOBAL_RULE, *(f"unknown:{key}" for key in due)}:
            del self._waiting[rule]  # what it was waiting about is gone
        for key in due:
            add(self._single_due(key, now))
        add(self._global_due(now))
        add(self._baseline_due())
        return opened, closed

    def _cause(self, key: str) -> tuple[str, str] | None:
        kind = self._latest.get(key)
        return (kind, _check_type_of_key(key)) if kind else None

    def _covered(self, key: str) -> bool:
        """An open event already stands for what is wrong with this check now."""
        cause = self._cause(key)
        if cause is None:
            return False
        if f"unknown:{key}" in self._open:
            return True
        return any(event.covers(key, self._names.get(key), cause) for rule, event in self._open.items()
                   if rule == GLOBAL_RULE or rule.startswith("common:"))

    def _same_fault(self, keys: Iterable[str], event: _OpenEvent) -> bool:
        """None of ``keys`` is known to have been without this failure well after the event's fault began."""
        return all(self._before.get(key, float("-inf")) <= event.onset + WINDOW_SECONDS for key in keys)

    def _hold(self, rule_key: str, now: float, forming: bool) -> bool:
        """True while ``rule_key`` still waits for a common cause; at most WINDOW_SECONDS in a row."""
        if not forming:
            self._waiting.pop(rule_key, None)
            return False
        if now - self._waiting.setdefault(rule_key, now) < WINDOW_SECONDS:
            return True
        del self._waiting[rule_key]
        return False

    def _dropped(self, event: _OpenEvent) -> bool:
        """None of its checks is monitored any more: they were disabled, removed or renamed."""
        if event.rule_key == BASELINE_RULE:
            return not any(key in self._status and self._status[key] != "down" for key in self._baselines)
        return self._enabled is not None and bool(event.affected) and not set(event.affected) & self._enabled

    def _remaining(self, event: _OpenEvent) -> tuple[str, ...]:
        if event.rule_key == BASELINE_RULE:
            return ()
        return tuple(sorted(name for key, name in event.affected.items() if self._latest.get(key)))

    def _merge(self, common: _OpenEvent, now: float) -> list[PlatformEvent]:
        """Take the open events of this cause into ``common``; returns them as closed.

        Only those that are the same fault pass on their notification and its beginning.
        """
        cause = next(iter(common.causes or ()))
        parts = [event for rule, event in self._open.items() if event.causes == common.causes and (
            rule in (GLOBAL_RULE, common.rule_key)
            or (rule.startswith("unknown:") and self._cause(rule[len("unknown:"):]) == cause))]
        # A global event may have members that have moved on to another cause: it stays for them.
        parts = [event for event in parts if event.rule_key != GLOBAL_RULE
                 or all(self._cause(key) in (None, cause) for key in event.affected)]
        known = {key for event in parts for key in event.affected if key not in event.left}
        fresh = set(common.affected) - known
        for event in parts:
            common.affected.update({key: name for key, name in event.affected.items() if self._cause(key) == cause})
        same = [event for event in parts if self._same_fault(fresh, event)]
        if any(event.notified for event in same):
            common.notified = True
        else:
            sending = [event for event in same if event.sending]
            common.answers_for = frozenset(e.serial for e in sending).union(*(e.answers_for for e in sending))
            common.last_attempt = max((event.last_attempt for event in sending), default=0.0)
        common.onset = min([common.onset, *(event.onset for event in same)])
        common.opened_at = min((event.opened_at for event in parts if event.opened_at), default=None)
        common.merged_from = tuple(dict.fromkeys(
            rule for event in parts for rule in (*event.merged_from, event.rule_key)))
        common.merged_ids = tuple(event.serial for event in parts)
        for event in parts:
            del self._open[event.rule_key]
        return [replace(event.snapshot(now), superseded_by=common.rule_key) for event in parts]

    def _superseded(self, now: float) -> list[PlatformEvent]:
        """Open single and global events that open common-cause events have come to cover completely."""
        commons = [event for rule, event in self._open.items() if rule.startswith("common:")]
        gone: list[PlatformEvent] = []
        for rule, event in list(self._open.items()) if commons else ():
            if rule == GLOBAL_RULE:
                members = self._members(event)
                if members is None:
                    continue  # restored: wait until every check has reported again
                left = {key for key in members if self._latest.get(key)}
            elif rule.startswith("unknown:") and event.causes in (None, frozenset({self._cause(rule[8:])})):
                left = {rule[8:]}
            else:
                continue
            covering = {key: [common for common in commons if (cause := self._cause(key))
                              and common.covers(key, self._names.get(key), cause)] for key in left}
            by = list({common.serial: common for found in covering.values() for common in found}.values())
            if not left or not all(covering.values()):
                continue
            del self._open[rule]
            for common in by:
                common.merged_from = tuple(dict.fromkeys((*common.merged_from, *event.merged_from, rule)))
                common.changed = True
            gone.append(replace(event.snapshot(now), superseded_by=", ".join(sorted(c.rule_key for c in by))))
        return gone

    def _members(self, event: _OpenEvent) -> set[str] | None:
        """Enabled checks of the event; None while one that matters has not reported since the restart."""
        enabled = self._enabled or frozenset()
        if event.restored:
            if any(key not in self._latest for key in enabled):
                return None
            return {key for key in enabled if key in event.affected or self._names.get(key) in event.restored_names}
        members = set(event.affected) & enabled
        return None if any(key not in self._latest for key in members) else members

    def _baseline_due(self) -> _OpenEvent | None:
        if BASELINE_RULE in self._open or not self._baselines_all_down():
            return None
        return _OpenEvent(
            BASELINE_RULE, f"全部内网基准点异常：{len(self._baselines)} 个基准点无响应", dict(self._baselines))

    def _common_due(self, kind: str, check_type: str) -> _OpenEvent | None:
        """A common cause among checks that an open event of the same rule does not cover."""
        rule_key = f"common:{kind}:{check_type}"
        current = self._open.get(rule_key)
        hit = {
            key for _, item_kind, item_type, key in self._window
            if item_kind == kind and item_type == check_type and self._latest.get(key) == kind
            and not (current and current.covers(key, self._names.get(key), (kind, check_type)))
        }
        if len(hit) < self._setting("aggregate_min_checks"):
            return None
        return _OpenEvent(rule_key, _common_title(kind, check_type, len(hit)), {key: self._names[key] for key in hit},
                          causes=frozenset({(kind, check_type)}), onset=min(self._onset[key] for key in hit))

    def _single_due(self, key: str, now: float) -> _OpenEvent | None:
        rule_key, cause = f"unknown:{key}", self._cause(key)
        if rule_key in self._open or cause is None or self._covered(key) \
                or (self._enabled is not None and key not in self._enabled):
            self._waiting.pop(rule_key, None)
            return None
        if self._hold(rule_key, now, self._reported_by_a_sibling(key) and self._common_cause_forming({key})):
            return None
        label = KIND_LABELS.get(cause[0], (cause[0], ""))[0]
        return _OpenEvent(rule_key, f"{self._names[key]} 已连续 {self._streaks[key]} 次无法采集（{label}）",
                          {key: self._names[key]}, causes=frozenset({cause}), onset=self._onset[key])

    def _reported_by_a_sibling(self, key: str) -> bool:
        """The same fault is already open as the single event of another check."""
        cause = self._cause(key)
        return any(rule.startswith("unknown:") and rule != GLOBAL_RULE and event.causes == {cause}
                   and self._same_fault({key}, event) for rule, event in self._open.items())

    def _global_due(self, now: float) -> _OpenEvent | None:
        enabled = self._enabled or frozenset()
        if GLOBAL_RULE in self._open or not enabled:
            return None
        counted = [key for key in enabled if self._loose.get(key, 0) >= GLOBAL_MIN_STREAK
                   and self._seen.get(key, float("-inf")) >= self._fresh_since
                   and not self._covered(key) and not self._reported_by_a_sibling(key)]
        if not counted or len(counted) * 100 < self._setting("unknown_escalate_percent") * len(enabled):
            self._waiting.pop(GLOBAL_RULE, None)
            return None
        if self._hold(GLOBAL_RULE, now, self._common_cause_forming(set(counted))):
            return None
        percent = len(counted) * 100 // len(enabled)
        return _OpenEvent(GLOBAL_RULE, f"{percent}% 的检查项无法采集", {key: self._names[key] for key in counted},
                          causes=frozenset(cause for key in counted if (cause := self._cause(key))),
                          onset=min(self._onset[key] for key in counted))

    def _common_cause_forming(self, counted: set[str]) -> bool:
        """Can a common-cause event still form that would cover some of ``counted``?

        True when a (kind, check type) group in the window that includes a counted
        check has fewer than ``aggregate_min_checks`` checks, but enough checks of that
        type have not reported since the group's first record to still reach it.
        """
        need = self._setting("aggregate_min_checks")
        groups: dict[tuple[str, str], tuple[float, set[str]]] = {}
        for at, kind, check_type, key in self._window:  # oldest first
            current = self._open.get(f"common:{kind}:{check_type}")
            if self._latest.get(key) == kind and not (
                    current and current.covers(key, self._names.get(key), (kind, check_type))):
                groups.setdefault((kind, check_type), (at, set()))[1].add(key)
        for (_, check_type), (start, keys) in groups.items():
            if len(keys) >= need or not keys & counted:
                continue
            silent = sum(1 for key in self._enabled or () if _check_type_of_key(key) == check_type
                         and key not in keys and self._seen.get(key, float("-inf")) < start)
            if len(keys) + silent >= need:
                return True
        return False

    def _is_over(self, event: _OpenEvent) -> bool:
        if event.rule_key == BASELINE_RULE:
            if not self._baselines_known:
                return False  # restored before the target list was loaded
            known = [self._status[key] for key in self._baselines if key in self._status]
            if len(self._baselines) >= 2 and all(status == "down" for status in known):
                return False  # also while one has not reported yet (after a restart)
            return True
        if event.rule_key == GLOBAL_RULE:
            enabled = self._enabled or frozenset()
            members = self._members(event)
            if self._enabled is None or members is None:
                return False
            unknown = sum(1 for key in members if self._latest.get(key))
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
                if self._enabled is None:
                    return False
                candidates |= {key for key in self._enabled or () if _check_type_of_key(key) == check_type}
            if self._enabled is not None:
                candidates &= self._enabled
            if any(key not in self._latest for key in candidates):
                return False
            return all(self._latest[key] != kind for key in candidates)
        return False
