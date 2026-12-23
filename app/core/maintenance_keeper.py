"""Follows maintenance as time goes by: what is running, what ended, what still has to be told (V4.2 R3.2).

When the maintenance of a target ends, the target is checked at once and given a grace period to come
back, ``max(grace_seconds, one check cycle)``. After that it is checked again, and the first failing
result from then on is told, whatever the failure threshold is; a good result settles the matter
silently. So an old result is never the reason for a notice.

``phase`` is the one answer for the webhook and for the local alarm:
    active  in maintenance: nobody is disturbed, failures are not counted
    grace   over, but the target may still be on its way back
    due     a failing result has to be told now
    None    no maintenance to consider

Changes are stored by ``tick`` alone, outside the lock, so the other methods never wait for the disk.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from app.core.desktop_alert import as_bool
from app.core.maintenance import Calendar, Hit, Window, parse_utc, target_ref, to_utc_text

CONSUMERS = ("webhook", "desktop")
NO_END = "9999-12-31T23:59:59Z"
# Look again at least this often: the time zone of the computer may have been changed.
_LOOK_AT_LEAST = timedelta(hours=1)
_RETRY_AFTER = timedelta(seconds=30)


class MaintenanceStore(Protocol):
    def save_maintenance(self, spans: list[tuple[str, str, str, bool]], follow_ups: list[tuple[str, str, str]],
                         done: list[str]) -> None: ...
    def load_running_maintenance(self) -> dict[str, tuple[str, str]]: ...
    def load_maintenance_follow_ups(self) -> dict[str, tuple[str, str]]: ...


@dataclass(frozen=True)
class Phase:
    name: str
    until: datetime | None  # active, grace: when that is over (None: no end in sight)
    episode: str = ""  # grace, due: which maintenance this is about


@dataclass
class _FollowUp:
    ended: str
    due: datetime
    waiting: set[str] = field(default_factory=lambda: set(CONSUMERS))
    asked: bool = False  # the check at the end of the grace period has been requested


class MaintenanceKeeper:
    def __init__(self, store: MaintenanceStore, logger: logging.Logger,
                 *, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._store, self._logger, self._now = store, logger, now
        self.recheck: Callable[[list[str]], None] = lambda keys: None  # set by whoever owns the scheduler
        # Where writes to the database are done; the caller's thread unless somebody has a better one.
        self.run_save: Callable[[Callable[[], None]], None] = lambda job: job()
        self._save_lock = threading.Lock()  # one write at a time, in order
        self._save_asked = False
        self._lock = threading.Lock()
        self._targets: dict[str, dict[str, Any]] = {}
        self._calendar = Calendar([])
        self._grace_seconds = 0
        self._running: dict[str, tuple[str, datetime | None]] = {}  # start, planned end
        self._follow_ups: dict[str, _FollowUp] = {}
        self._looked: datetime | None = None
        self._changed = True  # look at everything with the next tick
        self._look_next = self._due_next = datetime.max.replace(tzinfo=timezone.utc)
        self._rebase = False
        self._unsaved_spans: dict[tuple[str, str], tuple[str, str, str, bool]] = {}
        self._unsaved_follow_ups: set[str] = set()  # the current state of these keys is not stored
        self._retry_at: datetime | None = None
        self._configured = False
        self._quiet: tuple[datetime, datetime, frozenset[str]] | None = None  # from, to: ``quiet_keys``
        self._quiet_before: frozenset[str] = frozenset()
        try:
            running, follow_ups = store.load_running_maintenance(), store.load_maintenance_follow_ups()
        except Exception:
            logger.exception("读取维护状态失败，从当前时刻重新开始")
            return
        self._running = {key: (start, parse_utc(end)) for key, (start, end) in running.items()}
        for key, (ended, due) in follow_ups.items():
            self._follow_ups[key] = _FollowUp(ended, parse_utc(due) or now())
        self._rebase = bool(self._follow_ups)  # nobody knows how the targets are now

    def saves_held(self) -> threading.Lock:
        """While it is held nothing is written here: the stored state is getting other keys."""
        return self._save_lock

    def configure(self, targets: list[dict[str, Any]], windows: list[Window], grace_seconds: int,
                  *, renames: dict[str, str] | None = None) -> None:
        """``renames``: old key -> new key of targets with a new name or address."""
        with self._lock:
            if renames:
                self._rename_keys(renames)
            self._targets = {target_ref(target): target for target in targets if as_bool(target.get("enabled", True))}
            self._calendar = Calendar(windows)
            self._grace_seconds = max(0, int(grace_seconds))
            self._changed = self._configured = True
            self._quiet = None

    def _rename_keys(self, renames: dict[str, str]) -> None:
        left = {*renames.values()} - {*renames}  # what an earlier target with such a key left behind

        def now(key: str) -> str:
            return renames.get(key, key)
        self._running = {now(key): value for key, value in self._running.items() if key not in left}
        self._follow_ups = {now(key): value for key, value in self._follow_ups.items() if key not in left}
        self._unsaved_spans = {(now(key), start): (now(key), *row[1:])
                               for (key, start), row in self._unsaved_spans.items() if key not in left}
        self._unsaved_follow_ups = {now(key) for key in self._unsaved_follow_ups} | {*renames, *renames.values()}

    def rebase(self) -> None:
        """Checks stood still for a while: the grace periods begin anew with the next tick."""
        self._rebase = True

    def hit(self, target: dict[str, Any], now: datetime | None = None) -> Hit | None:
        """The maintenance a target is in, by the windows alone."""
        return self._calendar.hit(target, now or self._now())

    def phase(self, target: dict[str, Any], consumer: str = "webhook") -> Phase | None:
        key, now = target_ref(target), self._now()
        with self._lock:
            running = self._running.get(key)
            if not self._changed and self._looked is not None and self._looked <= now < self._look_next:
                if running is not None:
                    return Phase("active", running[1])
            elif (hit := self._calendar.hit(target, now)) is not None:
                return Phase("active", hit.until)
            elif running is not None:  # the next tick will see that it is over
                ended = min(running[1] or now, now)
                return Phase("grace", now + self._grace(key), to_utc_text(ended))
            follow_up = self._follow_ups.get(key)
            if follow_up is None or consumer not in follow_up.waiting:
                return None
            return Phase("grace" if self._rebase or now < follow_up.due else "due", follow_up.due, follow_up.ended)

    def quiet_keys(self) -> frozenset[str]:
        """The targets in maintenance or in its grace period; the same object while nothing changes."""
        now = self._now()
        with self._lock:
            if not self._configured:
                return frozenset()
            if self._quiet is not None and self._quiet[0] <= now < self._quiet[1]:
                return self._quiet[2]
            if not self._changed and self._looked is not None and self._looked <= now < self._look_next:
                until, keys = self._look_next, set(self._running)
            else:  # the next tick is still to come; whatever was running is over at most since now
                until = min(self._calendar.next_change(now) or now + _LOOK_AT_LEAST, now + _LOOK_AT_LEAST)
                keys = {key for key, target in self._targets.items()
                        if key in self._running or self._calendar.hit(target, now) is not None}
            for key, follow_up in self._follow_ups.items():
                if (self._rebase or now < follow_up.due) and CONSUMERS[0] in follow_up.waiting:
                    keys.add(key)
                    until = min(until, follow_up.due)
            if keys != self._quiet_before:
                self._quiet_before = frozenset(keys)
            self._quiet = now, until, self._quiet_before
            return self._quiet_before

    def settle(self, key: str, consumer: str | None = None) -> None:
        """The follow-up was told to one consumer, or (None) the target works again."""
        with self._lock:
            follow_up = self._follow_ups.get(key)
            if follow_up is None:
                return
            stored = CONSUMERS[0] in follow_up.waiting
            follow_up.waiting -= {consumer} if consumer else set(CONSUMERS)
            self._quiet = None
            if stored and CONSUMERS[0] not in follow_up.waiting:
                self._unsaved_follow_ups.add(key)
            if not follow_up.waiting:
                del self._follow_ups[key]

    def tick(self) -> None:
        """Called often by the scheduler; does something only when a moment has come."""
        now = self._now()
        ask: set[str] = set()
        with self._lock:
            if not self._configured:
                return
            back = self._looked is not None and now < self._looked
            if self._rebase or back:
                self._postpone(now, all_of_them=self._rebase)
                self._rebase = False
            if self._changed or back or now >= self._look_next:
                ask |= self._look(now)
            self._looked, self._changed = now, False
            if now >= self._due_next:
                for key, follow_up in self._follow_ups.items():
                    if not follow_up.asked and follow_up.due <= now:
                        follow_up.asked = True
                        ask.add(key)
                self._plan_due()
            save = not self._save_asked and bool(self._unsaved_spans or self._unsaved_follow_ups) and not (
                self._retry_at is not None and self._retry_at - _RETRY_AFTER <= now < self._retry_at)
            self._save_asked = self._save_asked or save
        if save:
            self.run_save(self._save)
        if ask:
            self.recheck(sorted(ask))

    def flush(self) -> None:
        """Store what is not stored yet, now (the program ends)."""
        self._save()

    def _grace(self, key: str) -> timedelta:
        try:
            interval = float(self._targets.get(key, {}).get("interval") or 0)
        except (TypeError, ValueError):
            interval = 0.0
        return timedelta(seconds=max(self._grace_seconds, interval))

    def _plan_due(self) -> None:
        self._due_next = min((follow_up.due for follow_up in self._follow_ups.values() if not follow_up.asked),
                             default=datetime.max.replace(tzinfo=timezone.utc))

    def _postpone(self, now: datetime, *, all_of_them: bool) -> None:
        """After a standstill every grace period begins anew. After the clock was set back, none
        may last longer than a whole one."""
        self._quiet = None
        for key, follow_up in self._follow_ups.items():
            due = now + self._grace(key)
            if all_of_them or follow_up.due > due:
                follow_up.due, follow_up.asked = due, False
                self._unsaved_follow_ups.add(key)
        self._plan_due()

    def _look(self, now: datetime) -> set[str]:
        """Compare the windows with what is running; returns the targets whose maintenance ended."""
        self._quiet = None
        ended: set[str] = set()
        for key in [key for key in (*self._running, *self._follow_ups) if key not in self._targets]:
            self._end(key, now)
            if self._follow_ups.pop(key, None) is not None:
                self._unsaved_follow_ups.add(key)
        for key, target in self._targets.items():
            hit, running = self._calendar.hit(target, now), self._running.get(key)
            if hit is not None:
                start = running[0] if running is not None else to_utc_text(now)
                if running is None or running[1] != hit.until:
                    self._running[key] = (start, hit.until)
                    self._note_span(key, start, hit.until, running=True)
                if self._follow_ups.pop(key, None) is not None:
                    self._unsaved_follow_ups.add(key)
            elif running is not None:
                self._follow_ups[key] = _FollowUp(self._end(key, now), now + self._grace(key))
                self._unsaved_follow_ups.add(key)
                ended.add(key)
        self._look_next = min(self._calendar.next_change(now) or now + _LOOK_AT_LEAST, now + _LOOK_AT_LEAST)
        self._plan_due()
        return ended

    def _end(self, key: str, now: datetime) -> str:
        if key not in self._running:
            return ""
        start, planned = self._running.pop(key)
        end = max(start, to_utc_text(min(planned or now, now)))
        self._note_span(key, start, parse_utc(end), running=False)
        return end

    def _note_span(self, key: str, start: str, end: datetime | None, *, running: bool) -> None:
        self._unsaved_spans[key, start] = (key, start, to_utc_text(end) if end is not None else NO_END, running)

    def _save(self) -> None:
        with self._save_lock:
            self._save_changes()

    def _save_changes(self) -> None:
        with self._lock:
            self._save_asked = False
            if not self._unsaved_spans and not self._unsaved_follow_ups:
                return
            spans, keys = self._unsaved_spans, self._unsaved_follow_ups
            self._unsaved_spans, self._unsaved_follow_ups = {}, set()
            waiting = {key: self._follow_ups[key] for key in keys
                       if key in self._follow_ups and CONSUMERS[0] in self._follow_ups[key].waiting}
            follow_ups = [(key, item.ended, to_utc_text(item.due)) for key, item in waiting.items()]
        try:
            self._store.save_maintenance(list(spans.values()), follow_ups, [key for key in keys if key not in waiting])
            self._retry_at = None
        except Exception:
            self._logger.exception("保存维护状态失败，稍后重试")
            with self._lock:
                self._retry_at = self._now() + _RETRY_AFTER
                self._unsaved_spans = {**spans, **self._unsaved_spans}  # what came since is newer
                self._unsaved_follow_ups |= keys
