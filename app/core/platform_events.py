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
* What the operator was told and what an event covers are two things: checks an event leaves
  behind when it is merged or taken over are reported from ``Told`` (platform_notices).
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

A check of an open common or global event is, for that event, in one of these states:

* affected   - in ``affected``: it failed with the event's cause;
* recovering - also in ``recovering``: it works again, but may only be flapping. The time is
  what was observed, first to last working result, summed over restarts. Time in which the
  app was off, paused or asleep proves nothing and does not count;
* left       - also in ``left``: it worked for more than WINDOW_SECONDS. This is decided and stored when it happens. A new failure is another matter;
  so is a failure for another reason, once it has replaced the event's for that long;
* a failure while recovering makes it affected again, silently.

A check that is no longer monitored is no member of anything (``set_enabled_checks``). An event
without members is cancelled: nothing is sent about it any more, neither opening nor recovery.
Only a message already handed to the channel cannot be called back; its outcome is recorded for
the event it was about, never for one that opens after the check has come back.

Freshness: a result collected before monitoring stood still, or for a target that has changed
since, is not recorded at all (``result_gate``). Only results since monitoring last began or
resumed (``_fresh``) can open an event or hold one back; events that are open stay open until a new result says otherwise.
"""
from __future__ import annotations

import collections
import itertools
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from app.core.platform_notices import (
    NOTIFY_RETRY_SECONDS,
    RECOVERY_CONFIRM_SECONDS,
    RECOVERY_KEEP_SECONDS,
    REST_RULE,
    Notice,
    NoticeQueue,
    Recovery,
    Told,
)
from app.core.result_gate import Ticket, held
from app.core.result_kinds import INTERNAL, KIND_LABELS
from app.utils.database import MonitorDatabase

WINDOW_SECONDS = 120
# A check counts towards the global ratio only after this many unknowns in a row.
GLOBAL_MIN_STREAK = 2
GLOBAL_RULE = "unknown:global"
BASELINE_RULE = "baseline:all"
# How often the row of an open event is rewritten at most: when checks joined or left it, and
# when a recovery has merely progressed.
_STORE_SECONDS = 5
_PROGRESS_SECONDS = 30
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
    # Checks that have left the event (key -> name), and seconds of working results of those recovering.
    left: Mapping[str, str] = field(default_factory=dict, compare=False)
    recovering: Mapping[str, float] = field(default_factory=dict, compare=False)
    # Affected names whose check key is unknown (from a row without keys).
    unkeyed: tuple[str, ...] = field(default=(), compare=False)
    # Set on a close: nothing recovered, its checks are no longer monitored.
    dropped: bool = field(default=False, compare=False)
    # Set on a close: affected checks that still cannot be collected (for another reason, or too few).
    remaining: tuple[str, ...] = field(default=(), compare=False)
    # Set on a recovery that is sent: checks that have not reported since the app started.
    unseen: tuple[str, ...] = field(default=(), compare=False)
    # On an open event: its notification arrived, but every check it named is no longer monitored.
    unheard: bool = field(default=False, compare=False)


def _name_of_key(key: str) -> str:
    return key.rsplit("|", 2)[0]


def _baseline_title(count: int) -> str:
    return f"全部内网基准点异常：{count} 个基准点无响应"


def _common_title(kind: str, check_type: str, count: int) -> str:
    label = KIND_LABELS.get(kind, (kind, ""))[0]
    return f"{label}：{count} 个 {check_type.upper()} 检查项受影响"


@dataclass
class _Clear:
    """Working results of a check of an open event, not yet long enough to be a recovery."""
    earlier: float = 0.0  # seconds observed before the last restart or pause
    first: float | None = None  # first and last working result since
    last: float = 0.0

    def seconds(self) -> float:
        return self.earlier + (self.last - self.first if self.first is not None else 0.0)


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
    # Affected checks that have worked again for a while or are no longer monitored: not covered.
    left: set[str] = field(default_factory=set)
    recovering: dict[str, _Clear] = field(default_factory=dict)
    # What a restart needs has changed since the row was last written: checks, or only progress.
    changed: bool = False
    progressed: bool = False
    stored_at: float = float("-inf")
    aged: bool = False  # the end of the time in which checks may join is stored
    # Loaded from a row with names only: affected keys are rebuilt by observation.
    restored: bool = False
    restored_names: frozenset[str] = frozenset()
    # Names from a row without their keys, only to be shown: those checks had left.
    former_names: frozenset[str] = frozenset()
    # Whether the open notification was delivered; restored from the event's row after a restart.
    notified: bool = False
    # While it is not: when to send it, and whether that has been tried before.
    due_at: float = 0.0
    attempted: bool = False
    serial: int = 0
    row_id: int | None = None
    # None of its checks is monitored any more: it closes without a word, and covers nothing.
    cancelled: bool = False
    unheard: bool = False

    def covers(self, key: str, name: str | None, cause: tuple[str, str]) -> bool:
        return self.has(key, name) and (self.causes is None or cause in self.causes)

    def has(self, key: str, name: str | None) -> bool:
        return not self.cancelled and key not in self.left \
            and (key in self.affected or (self.restored and name in self.restored_names))

    def is_failure(self, cause: tuple[str, str] | None) -> bool:
        """A check that reports ``cause`` has what this event is about."""
        if cause is None or not self.rule_key.startswith("common:"):
            return cause is not None
        return self.rule_key == f"common:{cause[0]}:{cause[1]}"

    def names(self) -> frozenset[str]:
        return self.restored_names | self.former_names | frozenset(self.affected.values())

    def forget(self, gone: Callable[[str], bool], names: frozenset[str]) -> bool:
        """Take out the checks that are ``gone``, and names without a key other than ``names``.
        If nobody is left the event is cancelled, and keeps its names for the record."""
        keys = {key for key in self.affected if gone(key)}
        unkeyed = self.restored_names | self.former_names
        if self.cancelled or not (keys or unkeyed - names):
            return False
        self.changed, self.stored_at = True, float("-inf")
        if len(keys) == len(self.affected) and not unkeyed & names:
            self.cancelled = True
            return True
        for key in keys:
            del self.affected[key]
            self.recovering.pop(key, None)
        self.left -= keys
        self.restored_names &= names
        self.former_names &= names
        self.restored = self.restored and bool(self.restored_names)
        return True

    def leave(self, key: str, name: str) -> None:
        self.recovering.pop(key, None)
        self.affected.setdefault(key, name)
        self.left.add(key)
        self.changed = True

    def snapshot(self, now: float = 0.0, *, sending: bool = False, remaining: tuple[str, ...] = ()) -> PlatformEvent:
        names = tuple(sorted(self.names()))
        title = self.title
        if self.rule_key.startswith("common:"):
            _, kind, check_type = self.rule_key.split(":", 2)
            title = _common_title(kind, check_type, len(names))
        return PlatformEvent(self.rule_key, title, names, open_notified=self.notified, event_id=self.serial,
                             row_id=self.row_id, in_flight=sending,
                             needs_notice=not self.notified and not self.answers_for,
                             merged_from=self.merged_from, merged_ids=self.merged_ids, opened_at=self.opened_at,
                             keys={key: name for key, name in self.affected.items() if key not in self.left},
                             left={key: self.affected[key] for key in self.left},
                             recovering={key: clear.seconds() for key, clear in self.recovering.items()},
                             unkeyed=tuple(sorted(self.restored_names)),
                             causes=tuple(sorted(self.causes or ())),
                             age_seconds=max(0.0, now - self.onset), remaining=remaining,
                             unheard=self.unheard)


def _check_type_of_key(key: str) -> str:
    return key.rsplit("|", 1)[-1].lower()


class PlatformEventEngine:
    """Thread-safe: ``observe`` runs on every monitor worker thread, ``tick`` on a timer.

    ``observe`` records one result and judges the rules; ``tick`` only judges them, so
    whatever depends on time alone (the end of a wait, a notification retry) happens on
    time even when no result arrives. ``claim_notice`` hands out one notification at a
    time, decided at that moment; the caller sends it and reports to ``finish_notice``.
    """

    def __init__(
        self, settings: dict[str, Any], *, clock: Callable[[], float] = time.monotonic,
        stamp: Callable[[], str] = lambda: datetime.now().isoformat(timespec="seconds"),
    ) -> None:
        self.settings = settings
        self._clock = clock
        self._stamp = stamp
        self._quiet: frozenset[str] = frozenset()  # monitored, but in maintenance
        self._worked: dict[str, float] = {}  # when a quiet check was last seen working
        self._notices = NoticeQueue()
        self._told = Told()
        # What a notice being sent says: checks not called working, and entries of those that are.
        self._claimed: dict[int, tuple[dict[str, str], dict[str, Any]]] = {}
        # Openings being sent whose checks have all been disabled since: they inform nobody.
        self._void: set[int] = set()
        self._rest_asked, self._rest_due_at = False, float("-inf")
        self._settled: list[PlatformEvent] = []  # closed events whose recovery is not sent any more
        self._shrunk: dict[int, PlatformEvent] = {}  # closed events whose recovery is about fewer checks now
        self._stopped = False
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
        # Checks that have reported since monitoring last began or resumed, and when that was.
        self._fresh: set[str] = set()
        self._fresh_since = float("-inf")

    def _setting(self, name: str) -> int:
        default, low, high = _SETTING_LIMITS[name]
        try:
            value = int(self.settings.get(name, default))
        except (TypeError, ValueError):
            value = default
        return min(high, max(low, value))

    def set_enabled_checks(self, keys: Iterable[str], quiet: frozenset[str] = frozenset()) -> None:
        """Declare what is monitored. A check that is not (disabled, deleted, or replaced under
        another key) is taken out of everything at once: what waits to be sent, what is being
        sent and the open events. If it comes back it starts anew.

        The same goes for the ``quiet`` ones, which are in maintenance. But what the operator was told
        about them stays known, so that they are reported as working again when that is over; and one
        that still fails then may join a fault that began meanwhile, unless ``saw_working`` says no."""
        monitored = frozenset(keys)
        enabled = monitored - quiet
        with self._lock:
            now = self._clock()
            for key in self._quiet & enabled:
                self._before[key] = self._worked.pop(key, float("-inf"))
            self._quiet = quiet & monitored
            self._worked = {key: when for key, when in self._worked.items() if key in self._quiet}
            self._enabled = enabled
            for key in enabled:
                self._before.setdefault(key, now)
            for state in (self._latest, self._streaks, self._loose, self._names, self._status, self._seen,
                          self._onset, self._before):
                for key in [key for key in state if key not in enabled]:
                    del state[key]
            self._fresh &= enabled
            self._told.keep_only(monitored)
            self._window = collections.deque(record for record in self._window if record[3] in enabled)
            names = frozenset(map(_name_of_key, enabled))
            self._forget_sending(monitored)
            for event in self._open.values():
                if event.rule_key.startswith("unknown:") and event.rule_key != GLOBAL_RULE:
                    if event.rule_key[len("unknown:"):] not in enabled:
                        event.cancelled = True
                elif event.rule_key != BASELINE_RULE and event.forget(lambda key: key not in enabled, names):
                    self._after_forgetting(event, now)
            for recovery in self._notices.recoveries():
                self._shrink_recovery(recovery, enabled, names)

    def saw_working(self, key: str) -> None:
        """A good result of a quiet check."""
        with self._lock:
            if key in self._quiet:
                self._worked[key] = self._clock()

    def _forget_sending(self, enabled: frozenset[str]) -> None:
        for event_id, claimed in self._claimed.items():
            had = bool(claimed[0])
            for checks in claimed:
                for key in [key for key in checks if key not in enabled]:
                    del checks[key]
            if had and not claimed[0]:
                self._void.add(event_id)

    def _after_forgetting(self, event: _OpenEvent, now: float) -> None:
        """The event goes on with fewer checks; what still has to be said about it is about them."""
        if event.cancelled:
            return
        event.answers_for -= self._void
        members = [key for key in event.affected if key not in event.left]
        if event.notified and members and not event.restored \
                and not any(key in self._told.entries for key in members):
            # They had joined without a message because another check had been reported. Whether
            # one of them still fails is asked when the message is due, not now: that can change.
            event.notified, event.unheard = False, True
            event.due_at, event.attempted = now, False
        if event.rule_key == GLOBAL_RULE and not event.notified and members and self._enabled:
            event.title = self._global_title(len(members))

    def _still_failing(self, event: _OpenEvent) -> bool:
        """Some check of the event does not work, or has not reported since the app started. Else
        the event is over, which may not have been judged yet (monitoring is paused)."""
        if event.rule_key == BASELINE_RULE or event.restored:
            return True
        return any(self._latest.get(key) or key not in self._latest for key in event.affected if key not in event.left)

    def _global_title(self, count: int) -> str:
        return f"{count * 100 // len(self._enabled or (1,))}% 的检查项无法采集"

    def _shrink_recovery(self, recovery: Recovery, enabled: frozenset[str], names: frozenset[str]) -> None:
        event = recovery.event
        known = self._keys_of(event)
        gone = {key for key in known if key not in enabled}
        stay = {name for key, name in known.items() if key not in gone}
        affected = tuple(name for name in event.affected
                         if name in stay or (name in names and name not in known.values()))
        if not gone and affected == event.affected:
            return
        self._shrunk.pop(event.event_id, None)
        if not affected:
            self._notices.remove(recovery)
            self._settled.append(event)
            return
        title = event.title
        if event.rule_key == BASELINE_RULE:
            title = _baseline_title(len(affected))
        elif event.rule_key.startswith("common:"):
            title = _common_title(*event.rule_key.split(":", 2)[1:], len(affected))
        recovery.event = self._shrunk[event.event_id] = replace(
            event, title=title, affected=affected,
            keys={key: name for key, name in event.keys.items() if key not in gone},
            left={key: name for key, name in event.left.items() if key not in gone},
            remaining=tuple(name for name in event.remaining if name in affected))

    def drop_unmonitored(self) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Close the events none of whose checks is monitored any more. Judges nothing else, so
        it may run while monitoring is paused. Returns (events opened, events closed) like ``tick``."""
        with self._lock:
            now, closed = self._clock(), []
            for rule in [rule for rule, event in self._open.items() if event.cancelled]:
                closed.append(replace(self._snapshot(self._open.pop(rule), now), dropped=True))
            return [], closed

    def has_unmonitored(self) -> bool:
        """Something about checks that are no longer monitored has to be stored."""
        with self._lock:
            return bool(self._settled or self._shrunk or self._told.changed) or any(
                event.changed or event.cancelled for event in self._open.values())

    def set_baselines(self, baselines: dict[str, str]) -> None:
        """Declare the enabled LAN baseline points (check key -> name)."""
        with self._lock:
            self._baselines = dict(baselines)
            self._baselines_known = True
            event = self._open.get(BASELINE_RULE)
            if event is not None:
                if len(baselines) < 2:
                    event.cancelled = True
                elif event.forget(lambda key: key not in baselines, frozenset(baselines.values())) \
                        and not event.cancelled:
                    event.title = _baseline_title(len(event.names()))

    def restore_told(self, checks: Mapping[str, str]) -> None:
        """Adopt what ``take_told`` gave before the restart."""
        with self._lock:
            self._told.add(checks)
            self._told.changed = False

    def take_told(self) -> dict[str, str] | None:
        """The checks the operator believes to be broken (key -> name), if that has changed."""
        with self._lock:
            if not self._told.changed:
                return None
            self._told.changed = False
            return {key: entry.name for key, entry in self._told.entries.items()}

    def restore(self, events: Iterable[PlatformEvent]) -> None:
        """Adopt events still open in the database so the same rule is not reopened.

        An event whose open notification was never delivered is retried, the first
        time a full retry interval after the restart. Without stored member states every
        check of the event counts as still affected: that can delay the news of a new
        outage until they have recovered, but repeats nothing.
        """
        with self._lock:
            now = self._clock()
            for event in events:
                if event.rule_key in self._open:
                    continue
                known = bool(event.keys or event.left)
                names = frozenset(event.unkeyed if known else event.affected)
                members = {**event.keys, **event.left}
                self._open[event.rule_key] = _OpenEvent(
                    event.rule_key, event.title, members, causes=self._stored_causes(event),
                    left=set(event.left), recovering={
                        key: _Clear(earlier=seconds) for key, seconds in event.recovering.items() if key in event.keys},
                    aged=event.age_seconds > WINDOW_SECONDS,
                    onset=now - event.age_seconds, opened_at=event.opened_at, merged_from=event.merged_from,
                    restored=bool(names) or not known, restored_names=names,
                    former_names=frozenset(event.affected) - names - set(members.values()),
                    unheard=event.unheard, notified=event.open_notified, due_at=now + NOTIFY_RETRY_SECONDS, attempted=True,
                    serial=next(self._serials), row_id=event.row_id,
                )

    def restore_recovery(self, event: PlatformEvent, stamp: str, age_seconds: float) -> int:
        """Adopt a recovery that was not delivered before the restart; returns its event id."""
        with self._lock:
            now, serial = self._clock(), next(self._serials)
            for older in self._notices.forget(event.rule_key):
                self._settled.append(older.event)
            self._notices.add_recovery(Recovery(
                replace(event, event_id=serial), stamp, now + NOTIFY_RETRY_SECONDS,
                now + RECOVERY_KEEP_SECONDS - age_seconds, heard=True, attempts=1,
                unseen_until=now + RECOVERY_CONFIRM_SECONDS))
            self._drop_recoveries(now)  # open again: that event speaks for it
            return serial

    @staticmethod
    def _stored_causes(event: PlatformEvent) -> frozenset[tuple[str, str]] | None:
        if not event.causes and event.rule_key.startswith("common:"):
            _, kind, check_type = event.rule_key.split(":", 2)
            return frozenset({(kind, check_type)})
        return frozenset(event.causes) or None

    def _drop_recoveries(self, now: float) -> None:
        for recovery in self._notices.drop_stale(now, self._recovery_state):
            self._settled.append(recovery.event)
            if now >= recovery.expires_at:
                self._told.take_out(self._entries_of(recovery.event))

    def take_shrunk(self) -> list[PlatformEvent]:
        """Closed events whose waiting recovery is about fewer checks since the last call."""
        with self._lock:
            shrunk, self._shrunk = list(self._shrunk.values()), {}
            return shrunk

    def take_settled(self) -> list[PlatformEvent]:
        """Closed events whose recovery was dropped since the last call."""
        with self._lock:
            settled, self._settled = self._settled, []
            return settled

    def stop(self) -> None:
        """The app exits: hand out no more notices. What is undelivered is stored as such."""
        with self._lock:
            self._stopped = True

    def claim_notice(self, *, fresh_only: bool = False) -> Notice | None:
        """The notification to send now, if any; ``fresh_only`` leaves out retries.

        Decided at this moment, so an event that closed, was merged or was delivered in the
        meantime is not handed out. First attempts go before retries, then the oldest.
        """
        with self._lock:
            found = self._next_notice(fresh_only)
            if found is None:
                return None
            now = self._clock()
            if isinstance(found, Recovery):
                event, retry = found.event, found.attempts > 0
                reported = self._entries_of(event)
                found.heard |= bool(reported)
                keys = self._keys_of(event)
                failing = {key: name for key, name in keys.items() if self._latest.get(key)}
                now_known = {name for key, name in keys.items() if key in self._latest}
                unseen = {key: name for key, name in keys.items() if self._is_unseen(key)}
                failing.update({key: name for key, name in unseen.items() if self._was_failing(key, name)})
                event = replace(event, remaining=tuple(sorted({*event.remaining} - now_known | {*failing.values()})),
                                unseen=tuple(sorted(unseen[key] for key in unseen.keys() - failing.keys())))
                self._notices.start(event.event_id, event.rule_key, now)
                self._claimed[event.event_id] = {**unseen, **failing}, {
                    key: entry for key, entry in reported.items()
                    if entry.name not in event.remaining and key not in unseen}
                return Notice("close", replace(event, open_notified=found.heard, in_flight=False), found.stamp, retry)
            self._notices.start(found.serial, found.rule_key, now)
            retry, found.attempted = found.attempted, True
            self._claimed[found.serial] = dict(found.affected) if found.rule_key != BASELINE_RULE else {}, {}
            return Notice("open", self._snapshot(found, now), retry=retry)

    @staticmethod
    def _keys_of(event: PlatformEvent) -> dict[str, str]:
        return {**event.left, **event.keys}

    def _entries_of(self, event: PlatformEvent) -> dict[str, Any]:
        """What the operator was told about the checks of a closed event."""
        if event.rule_key == BASELINE_RULE:
            return {}
        keys = self._keys_of(event)
        names = set(event.affected) - set(keys.values())  # from a row without their keys
        return {key: entry for key, entry in self._told.entries.items() if key in keys or entry.name in names}

    def _named_by_an_open_event(self, key: str, name: str) -> bool:
        return any(key in event.affected or name in event.restored_names | event.former_names
                   for rule, event in self._open.items() if rule != BASELINE_RULE)

    def _rest(self, now: float) -> Recovery | None:
        """The recovery of checks that work, were reported as broken, and that nothing else will report."""
        if now < self._rest_due_at or self._notices.is_sending_rule(REST_RULE):
            return None
        waiting = [recovery.event for recovery in self._notices.recoveries()]
        spoken_for = {key for event in waiting for key in self._entries_of(event)}
        rest: dict[str, str] = {}
        for key, entry in list(self._told.entries.items()):
            if key not in self._fresh or self._latest.get(key) is not None or key in spoken_for \
                    or self._named_by_an_open_event(key, entry.name):
                entry.unreported_since = None
                continue
            if entry.unreported_since is None:
                entry.unreported_since = now
            if now - entry.unreported_since >= RECOVERY_KEEP_SECONDS:
                self._told.take_out({key: entry})
            elif not self._could_join_silently(key):
                rest[key] = entry.name
        if not rest:
            return None
        event = PlatformEvent(REST_RULE, f"此前报告的 {len(rest)} 个检查项已恢复采集", tuple(sorted(rest.values())),
                              event_id=next(self._serials), keys=rest)
        return Recovery(event, self._stamp(), now, now + RECOVERY_KEEP_SECONDS, heard=True)

    def notice_due(self, *, fresh_only: bool = False) -> bool:
        with self._lock:
            return self._next_notice(fresh_only) is not None

    def _next_notice(self, fresh_only: bool) -> _OpenEvent | Recovery | None:
        if self._stopped:
            return None
        now = self._clock()
        self._drop_recoveries(now)
        best: _OpenEvent | None = None
        for event in self._open.values():
            if event.cancelled or event.notified or now < event.due_at or (fresh_only and event.attempted) or self._is_sending(event) \
                    or (best is not None and (best.attempted, best.due_at) <= (event.attempted, event.due_at)) \
                    or self._notices.busy(event.rule_key) or not self._still_failing(event):
                continue
            best = event
        recovery = self._notices.next_recovery(now, fresh_only=fresh_only, state=self._recovery_state)
        if best is None and recovery is None and self._rest_asked:
            recovery = self._rest(now)
            self._rest_asked = recovery is not None
        if best is None or (recovery is not None
                            and (recovery.attempts > 0, recovery.due_at) <= (best.attempted, best.due_at)):
            return recovery
        return best

    def _recovery_state(self, recovery: Recovery) -> str:
        event = recovery.event
        failing = [key for key in event.keys if self._latest.get(key)]
        if len(failing) < len(event.keys):  # those that fail for another reason are named as such
            failing = [key for key in failing if not event.causes or self._cause(key) in event.causes]
        if event.rule_key in self._open or any(self._covered(key) for key in failing):
            return "reported"
        if self._clock() < recovery.unseen_until and any(
                self._is_unseen(key) and not self._was_failing(key, name)
                for key, name in self._keys_of(event).items()):
            return "unseen"
        return "failing" if failing else "clear"

    def _was_failing(self, key: str, name: str) -> bool:
        """For an unseen check: before the restart it failed in an event that is still open."""
        return any(event.has(key, name) for rule, event in self._open.items() if rule != BASELINE_RULE)

    def _is_unseen(self, key: str) -> bool:
        """The check is monitored, but has not reported since the app started."""
        return key not in self._latest and (self._enabled is None or key in self._enabled)

    def _is_sending(self, event: _OpenEvent) -> bool:
        return bool(event.answers_for) or self._notices.is_sending(event.serial)

    def _snapshot(self, event: _OpenEvent, now: float, remaining: tuple[str, ...] = ()) -> PlatformEvent:
        return event.snapshot(now, sending=self._is_sending(event), remaining=remaining)

    def finish_notice(self, action: str, event_id: int, delivered: bool) -> int | None:
        """Report a claimed notice. For a delivered opening returns the episode it counts for:
        itself or the one it was merged into. For a recovery: its id if it will be tried again.

        Matched by episode, not by rule: a late result for an episode that has since closed
        never changes a newer episode of the same rule.
        """
        with self._lock:
            broken, working = self._claimed.pop(event_id, ({}, {}))
            void = event_id in self._void
            self._void.discard(event_id)
            if delivered:
                self._told.take_out(working)
                self._told.add({key: name for key, name in broken.items()
                                if self._enabled is None or key in self._enabled or key in self._quiet})
            if action == "close":
                if self._notices.is_sending_rule(REST_RULE, event_id):
                    self._rest_due_at = float("-inf") if delivered else self._clock() + NOTIFY_RETRY_SECONDS
                again = self._notices.recovery_done(event_id, delivered)
                return event_id if again else None
            claimed_at = self._notices.finish(event_id, delivered)
            found = self._find(event_id)
            if found is None:
                return None
            if delivered and not void:
                found.changed |= found.unheard  # stored as unheard until now
                found.notified, found.answers_for, found.unheard = True, frozenset(), False
                return found.serial
            found.answers_for -= {event_id}
            if void:  # those who have joined meanwhile are still to be reported
                found.due_at, found.attempted = self._clock(), False
                if delivered:  # the row will say so: also store that it informed nobody
                    found.unheard, found.changed, found.stored_at = True, True, float("-inf")
                return None
            found.attempted = True
            found.due_at = (self._clock() if claimed_at is None else claimed_at) + NOTIFY_RETRY_SECONDS
            return None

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

    def take_changed(self, *, progress: bool = False, everything: bool = False) -> list[PlatformEvent]:
        """Open events whose rows are out of date and due to be rewritten.

        Rate limited per event, unless ``everything``: a crash then loses a few seconds,
        while a mass failure or recovery costs a few writes, not one per result.
        Recovery progress is only stored with ``progress`` (the timed check), which sees a
        whole round of results rather than the first of them.
        """
        with self._lock:
            now, due = self._clock(), []
            for event in self._open.values():
                if not event.aged and now - event.onset > WINDOW_SECONDS and event.rule_key != BASELINE_RULE:
                    event.aged = event.changed = True  # known after a restart, whatever the clock says then
                waited = now - event.stored_at
                if (event.changed and (everything or waited >= _STORE_SECONDS)) \
                        or (event.progressed and (everything or (progress and waited >= _PROGRESS_SECONDS))):
                    event.changed = event.progressed = False
                    event.stored_at = now
                    due.append(self._snapshot(event, now))
            return due

    def restart_wait(self) -> None:
        """Monitoring stood still (sleep, pause): that time is neither waiting nor recovery, and
        results from before it open nothing until the check has reported again."""
        with self._lock:
            self._waiting.clear()
            self._window.clear()
            self._fresh.clear()
            self._fresh_since = self._clock()
            for event in self._open.values():
                for clear in event.recovering.values():
                    clear.earlier, clear.first = clear.seconds(), None

    def tick(self) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Judge the rules without a new result; return (events opened now, events closed now)."""
        with self._lock:
            now = self._clock()
            self._forget_old_records(now)
            self._rest_asked = bool(self._told.entries)
            return self._judge(now, None)

    def _forget_old_records(self, now: float) -> None:
        while self._window and now - self._window[0][0] > WINDOW_SECONDS:
            self._window.popleft()

    def open_events(self) -> list[PlatformEvent]:
        with self._lock:
            return [self._snapshot(event, 0.0) for event in self._open.values()]

    def holds_device_alert(self, target: dict[str, Any]) -> bool:
        """True while all baseline points are down and this non-baseline check is down."""
        key = MonitorDatabase.target_key(target)
        with self._lock:
            if BASELINE_RULE not in self._open or target.get("baseline") or key in self._baselines:
                return False
            return self._status.get(key) == "down"

    def _baselines_all_down(self) -> bool:
        # An unknown or not-yet-seen baseline counts as neither up nor down: the rule stays off.
        return len(self._baselines) >= 2 and all(
            self._status.get(key) == "down" and key in self._fresh for key in self._baselines)

    def observe(
        self, target: dict[str, Any], result: dict[str, Any], *, ticket: Ticket | None = None,
    ) -> tuple[list[PlatformEvent], list[PlatformEvent]]:
        """Record one result, if its ticket is still good; return (events opened now, events closed now)."""
        key = MonitorDatabase.target_key(target)
        name = str(target.get("name", ""))
        check_type = str(target.get("check_type", "")).lower()
        kind = str(result.get("error_kind") or INTERNAL) if result.get("status") == "unknown" else None
        with self._lock, held(ticket) as valid:
            if not valid:
                return [], []
            now = self._clock()
            if kind and self._latest.get(key) != kind:
                self._before[key] = max(self._fresh_since, self._seen.get(key, self._before.get(key, float("-inf"))))
                self._onset[key] = now
            single = self._open.get(f"unknown:{key}")
            if kind and single is not None:
                label = KIND_LABELS.get(kind, (kind, ""))[0]
                if f"（{label}）" not in single.title:  # still the same event: it cannot be collected
                    single.title, single.changed = f"{name} 持续无法采集（{label}）", True
            self._names[key] = name
            self._seen[key] = now
            self._fresh.add(key)
            self._status[key] = str(result.get("status", ""))
            self._latest[key] = kind
            self._streaks[key] = self._streaks.get(key, 0) + 1 if kind else 0
            self._forget_old_records(now)
            self._follow_members(key, name, (kind, check_type) if kind else None, now)
            if kind:
                self._window.append((now, kind, check_type, key))
                self._join_open_events(key, name, (kind, check_type))
            self._loose[key] = self._loose.get(key, 0) + 1 if kind and not self._covered(key) else 0
            return self._judge(now, (kind, check_type) if kind else None)

    def _shared_events(self) -> list[_OpenEvent]:
        """Open events with several checks whose recovery is followed one by one."""
        return [event for rule, event in self._open.items() if rule == GLOBAL_RULE or rule.startswith("common:")]

    def _follow_members(self, key: str, name: str, cause: tuple[str, str] | None, now: float) -> None:
        """Move the check on in the events it belongs to (see the module text)."""
        for event in self._shared_events():
            if not event.has(key, name):
                continue
            if event.is_failure(cause):
                event.progressed |= event.recovering.pop(key, None) is not None
                continue
            clear = event.recovering.setdefault(key, _Clear())
            clear.first = now if clear.first is None else clear.first
            clear.last = now
            event.progressed = True
            if clear.seconds() > WINDOW_SECONDS:
                event.leave(key, name)

    def _join_open_events(self, key: str, name: str, cause: tuple[str, str]) -> None:
        rules = [f"common:{cause[0]}:{cause[1]}"]
        if self._streaks[key] >= GLOBAL_MIN_STREAK:
            rules.append(GLOBAL_RULE)
        for event in (self._open.get(rule) for rule in rules):
            if event is not None and key not in event.affected and (event.has(key, name) or (
                    (event.causes is None or cause in event.causes) and self._same_fault({key}, event))):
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
            gone = replace(self._snapshot(event, now, self._remaining(event)), dropped=self._dropped(event))
            closed.append(gone)
            if not gone.dropped:
                self._notices.add_recovery(Recovery(
                    gone, self._stamp(), now, now + RECOVERY_KEEP_SECONDS, heard=event.notified,
                    unseen_until=now + RECOVERY_CONFIRM_SECONDS,
                    waits_for={i for i in (event.serial, *event.answers_for) if self._notices.is_sending(i)}))
        opened: list[PlatformEvent] = []

        def add(event: _OpenEvent | None) -> None:
            if event is None:
                return
            event.due_at = event.stored_at = now
            event.serial = next(self._serials)
            self._open[event.rule_key] = event
            for key in event.affected:
                if self._covered(key):
                    self._loose[key] = 0  # these failures are reported now
            self._drop_recoveries(now)
            opened.append(self._snapshot(event, now))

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
        shared = (self._open.get(rule) for rule in (f"common:{cause[0]}:{cause[1]}", GLOBAL_RULE))
        single = self._open.get(f"unknown:{key}")
        return (single is not None and not single.cancelled) or any(
            event is not None and event.covers(key, self._names.get(key), cause) for event in shared)

    def _same_fault(self, keys: Iterable[str], event: _OpenEvent) -> bool:
        """None of ``keys`` is known to have been without this failure well after the event's fault began."""
        return all(key not in event.left and self._before.get(key, float("-inf")) <= event.onset + WINDOW_SECONDS
                   for key in keys)

    def _could_join_silently(self, key: str) -> bool:
        """If this working check failed next, an open event might take it in without a word."""
        return any(self._seen[key] <= event.onset + WINDOW_SECONDS for event in self._shared_events()
                   if event.rule_key == GLOBAL_RULE or event.rule_key.endswith(f":{_check_type_of_key(key)}"))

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
        if event.cancelled:
            return True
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
        parts = [event for rule, event in self._open.items() if rule == common.rule_key or (
            event.causes == common.causes and (rule == GLOBAL_RULE
                                                or self._cause(rule[len("unknown:"):]) == cause))]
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
            common.answers_for = frozenset(
                i for event in same for i in (event.serial, *event.answers_for) if self._notices.is_sending(i))
        common.onset = min([common.onset, *(event.onset for event in same)])
        common.opened_at = min((event.opened_at for event in parts if event.opened_at), default=None)
        common.merged_from = tuple(dict.fromkeys(
            rule for event in parts for rule in (*event.merged_from, event.rule_key)))
        common.merged_ids = tuple(event.serial for event in parts)
        for event in parts:
            del self._open[event.rule_key]
        return [replace(self._snapshot(event, now), superseded_by=common.rule_key) for event in parts]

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
            gone.append(replace(self._snapshot(event, now), superseded_by=", ".join(sorted(c.rule_key for c in by))))
        return gone

    def _members(self, event: _OpenEvent) -> set[str] | None:
        """Enabled checks of the event; None while one that matters has not reported since the restart."""
        enabled = self._enabled or frozenset()
        if event.restored:
            if any(key not in self._latest for key in enabled):
                return None
            return {key for key in enabled if event.has(key, self._names.get(key))}
        members = (set(event.affected) & enabled) - event.left
        return None if any(key not in self._latest for key in members) else members

    def _baseline_due(self) -> _OpenEvent | None:
        if BASELINE_RULE in self._open or not self._baselines_all_down():
            return None
        return _OpenEvent(
            BASELINE_RULE, _baseline_title(len(self._baselines)), dict(self._baselines))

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
        # A check that had been failing long before the others were last seen working is part of
        # the event, but did not begin it: those that fail next belong to what the others began.
        latest_working = max(self._before.get(key, float("-inf")) for key in hit)
        onset = min(self._onset[key] for key in hit if self._onset[key] + WINDOW_SECONDS >= latest_working)
        return _OpenEvent(rule_key, _common_title(kind, check_type, len(hit)), {key: self._names[key] for key in hit},
                          causes=frozenset({(kind, check_type)}), onset=onset)

    def _single_due(self, key: str, now: float) -> _OpenEvent | None:
        rule_key, cause = f"unknown:{key}", self._cause(key)
        if rule_key in self._open or cause is None or self._covered(key) or key not in self._fresh \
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
                   and key in self._fresh
                   and not self._covered(key) and not self._reported_by_a_sibling(key)]
        if not counted or len(counted) * 100 < self._setting("unknown_escalate_percent") * len(enabled):
            self._waiting.pop(GLOBAL_RULE, None)
            return None
        if self._hold(GLOBAL_RULE, now, self._common_cause_forming(set(counted))):
            return None
        return _OpenEvent(GLOBAL_RULE, self._global_title(len(counted)), {key: self._names[key] for key in counted},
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
        if event.cancelled:
            return True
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
            candidates -= event.left
            if any(key not in self._latest for key in candidates):
                return False
            # Failing for another reason now is no recovery; it may be the same trouble in turns.
            # A check for which that lasts leaves the event (_follow_members).
            return all(self._latest[key] is None for key in candidates)
        return False
