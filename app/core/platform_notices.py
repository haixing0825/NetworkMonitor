"""Which platform notification is sent next, and what its outcome means (V4.2 R2.1).

States of an open notification, kept per episode (event id) and never per rule:

    pending --claim--> sending --ok--> delivered
       ^                  |
       +---- failed ------+        an episode that ends or is merged while pending, or whose
                                   checks are all disabled: cancelled

``delivered`` is stored on the event; ``sending`` is an entry in ``_sending``; everything else
is pending. A recovery is its own notice: it waits for the opening of its episode when that is
being sent, so the two arrive in order, and it can say that the opening never arrived.

What the operator believes to be broken is kept apart from the events, in one place: ``Told``.
A delivered opening adds its checks, as does a delivered recovery those it calls still failing or not reported yet;
it takes out those it calls working,
and disabling a check takes it out as well. So nothing has to be handed over when an event
closes, is merged, or loses its recovery to a new failure: whatever is in ``Told``, works, and
is named by no open event or waiting recovery is reported by a recovery of its own (REST_RULE).

Notices are claimed one at a time right before they are sent, one per rule at a time. Delivery
is at least once: a channel that times out after accepting a message, or a process that dies
between sending and recording it, makes the same message go out again.

Nothing here locks: PlatformEventEngine calls it with its own lock held.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.platform_events import PlatformEvent

# An undelivered notification is retried at most this often per event.
NOTIFY_RETRY_SECONDS = 60
# How long, and for how many events, an undelivered recovery is worth repeating.
RECOVERY_KEEP_SECONDS = 24 * 3600
RECOVERY_LIMIT = 200
# After a restart an undelivered recovery waits this long at most for its checks to report again.
RECOVERY_CONFIRM_SECONDS = 600
# The recovery of checks that were reported as broken and that no event speaks for any more.
REST_RULE = "told:rest"


class _Entry:
    """One delivered report of a check; a later report of the same check is another entry."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.unreported_since: float | None = None  # it works, and nothing else will say so


class Told:
    """The checks the operator was told are broken, and not yet that they work again."""

    def __init__(self) -> None:
        self.entries: dict[str, _Entry] = {}
        self.changed = False

    def add(self, checks: Mapping[str, str]) -> None:
        self.entries.update({key: _Entry(name) for key, name in checks.items()})
        self.changed |= bool(checks)

    def take_out(self, entries: Mapping[str, _Entry]) -> None:
        for key, entry in entries.items():
            if self.entries.get(key) is entry:
                del self.entries[key]
                self.changed = True

    def keep_only(self, enabled: frozenset[str]) -> None:
        self.take_out({key: entry for key, entry in self.entries.items() if key not in enabled})


@dataclass(frozen=True)
class Notice:
    """One claimed notification; report its outcome with ``PlatformEventEngine.finish_notice``."""
    action: str  # "open" | "close"
    event: PlatformEvent
    stamp: str | None = None  # when it happened, for a recovery
    retry: bool = False


@dataclass(eq=False)
class Recovery:
    event: PlatformEvent
    stamp: str
    due_at: float
    expires_at: float
    # The operator was told of what is over now. Only then is it worth repeating.
    heard: bool
    waits_for: set[int] = field(default_factory=set)  # openings of this event still being sent
    attempts: int = 0
    # How long to wait for checks that have not reported since a restart.
    unseen_until: float = float("-inf")

    @property
    def rule_key(self) -> str:
        return self.event.rule_key


class NoticeQueue:
    def __init__(self) -> None:
        self._sending: dict[int, tuple[str, float]] = {}  # event id -> rule, claimed at
        self._recoveries: list[Recovery] = []  # oldest first

    # -- openings
    def is_sending(self, event_id: int) -> bool:
        return event_id in self._sending

    def busy(self, rule_key: str) -> bool:
        """Something about this rule is on its way, or has to go first."""
        return any(rule == rule_key for rule, _ in self._sending.values()) \
            or any(recovery.rule_key == rule_key for recovery in self._recoveries)

    def is_sending_rule(self, rule_key: str, event_id: int | None = None) -> bool:
        return any(rule == rule_key and event_id in (None, i) for i, (rule, _) in self._sending.items())

    def recoveries(self) -> tuple[Recovery, ...]:
        return tuple(self._recoveries)

    def start(self, event_id: int, rule_key: str, now: float) -> None:
        self._sending[event_id] = (rule_key, now)

    def finish(self, event_id: int, delivered: bool) -> float | None:
        """An opening came back; returns when it had been claimed (None: it was not)."""
        for recovery in self._recoveries:
            if event_id in recovery.waits_for:
                recovery.waits_for.discard(event_id)
                recovery.heard |= delivered
        claimed = self._sending.pop(event_id, None)
        return claimed[1] if claimed else None

    # -- recoveries
    def add_recovery(self, recovery: Recovery) -> None:
        self._recoveries.append(recovery)
        if len(self._recoveries) > RECOVERY_LIMIT:
            # One nobody waits for first, else the oldest; its checks are still in ``Told``.
            spare = [r for r in self._recoveries if not self.is_sending(r.event.event_id)]
            if spare:
                self._recoveries.remove(min(spare, key=lambda r: r.heard or bool(r.waits_for)))

    def forget(self, rule_key: str) -> list[Recovery]:
        """Take out the recoveries of a rule in favour of a newer one."""
        gone = [r for r in self._recoveries if r.rule_key == rule_key]
        self._recoveries = [r for r in self._recoveries if r.rule_key != rule_key]
        return gone

    def remove(self, recovery: Recovery) -> None:
        self._recoveries = [r for r in self._recoveries if r is not recovery]

    def drop_stale(self, now: float, state: Callable[[Recovery], str]) -> list[Recovery]:
        """Take out what is not to be sent any more: too old, or an open event speaks for its
        checks again ("reported") - except a first attempt the operator is waiting for."""
        gone = [r for r in self._recoveries if not self.is_sending(r.event.event_id) and (
            now >= r.expires_at
            or ((r.attempts or not (r.heard or r.waits_for)) and state(r) == "reported"))]
        if gone:
            self._recoveries = [r for r in self._recoveries if r not in gone]
        return gone

    def next_recovery(self, now: float, *, fresh_only: bool, state: Callable[[Recovery], str]) -> Recovery | None:
        """The next one to send. ``state`` tells what became of its checks: "clear", "unseen"
        (since a restart some have not reported yet; everything waits for that), "failing"
        (a retry waits) or "reported" (an open event speaks for them)."""
        due: Recovery | None = None
        lanes = {rule for rule, _ in self._sending.values()}
        for recovery in self._recoveries:
            if recovery.rule_key in lanes:
                continue
            lanes.add(recovery.rule_key)  # the older one of a rule goes first
            if recovery.waits_for or now < recovery.due_at or (recovery.attempts and fresh_only) \
                    or state(recovery) not in (("clear",) if recovery.attempts else ("clear", "failing", "reported")):
                continue
            if due is None or (recovery.attempts > 0, recovery.due_at) < (due.attempts > 0, due.due_at):
                due = recovery
        return due

    def recovery_done(self, event_id: int, delivered: bool) -> bool:
        """A recovery came back; returns whether it will be tried again."""
        claimed = self._sending.pop(event_id, None)
        recovery = next((r for r in self._recoveries if r.event.event_id == event_id), None)
        if recovery is None:
            return False
        recovery.attempts += 1
        if delivered or not recovery.heard:
            self._recoveries.remove(recovery)
            return False
        recovery.due_at = (claimed[1] if claimed else recovery.due_at) + NOTIFY_RETRY_SECONDS
        return True
