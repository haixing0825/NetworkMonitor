"""Which platform notification is sent next, and what its outcome means (V4.2 R2.1).

States of an open notification, kept per episode (event id) and never per rule:

    pending --claim--> sending --ok--> delivered
       ^                  |
       +---- failed ------+        an episode that ends or is merged while pending: cancelled

``delivered`` is stored on the event; ``sending`` is an entry in ``_sending``; everything else
is pending. A recovery is its own notice: it waits for the opening of its episode when that is
being sent, so the two arrive in order, and it can say that the opening never arrived.

What the operator was told outlives the episode: when a recovery did not get through and the
fault returns or another event takes over its checks, that event *owes* the recovery. Its own
is then repeated until it arrives, even if its opening never did.

Notices are claimed one at a time right before they are sent, one per rule at a time. Delivery
is at least once: a channel that times out after accepting a message, or a process that dies
between sending and recording it, makes the same message go out again.

Nothing here locks: PlatformEventEngine calls it with its own lock held.
"""
from __future__ import annotations

from collections.abc import Callable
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
    # The operator believes something is broken that is over now: from this event's opening, or
    # from an earlier event's whose recovery never arrived. Only then is it worth repeating.
    heard: bool
    told: bool = False  # this event's own opening arrived
    waits_for: set[int] = field(default_factory=set)  # openings still being sent
    own: frozenset[int] = frozenset()  # those of them that count as this event's
    attempts: int = 0
    # After a restart: how long to wait for its checks to report before believing it.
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

    def start(self, event_id: int, rule_key: str, now: float) -> None:
        self._sending[event_id] = (rule_key, now)

    def finish(self, event_id: int, delivered: bool) -> float | None:
        """An opening came back; returns when it had been claimed (None: it was not)."""
        for recovery in self._recoveries:
            if event_id in recovery.waits_for:
                recovery.waits_for.discard(event_id)
                recovery.heard |= delivered
                recovery.told |= delivered and event_id in recovery.own
        claimed = self._sending.pop(event_id, None)
        return claimed[1] if claimed else None

    # -- recoveries
    def add_recovery(self, recovery: Recovery) -> None:
        self._recoveries.append(recovery)
        if len(self._recoveries) > RECOVERY_LIMIT:
            # One nobody waits for first, else the oldest; its row still says so after a restart.
            spare = [r for r in self._recoveries if not self.is_sending(r.event.event_id)]
            if spare:
                self._recoveries.remove(min(spare, key=lambda r: r.heard or bool(r.waits_for)))

    def forget(self, rule_key: str) -> list[Recovery]:
        """Take out the recoveries of a rule in favour of a newer one."""
        gone = [r for r in self._recoveries if r.rule_key == rule_key]
        self._recoveries = [r for r in self._recoveries if r.rule_key != rule_key]
        return gone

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
        """The next one to send. ``state`` tells what became of its checks: "clear", "failing"
        (wait and see) or "reported" (an open event speaks for them)."""
        due: Recovery | None = None
        lanes = {rule for rule, _ in self._sending.values()}
        for recovery in self._recoveries:
            if recovery.rule_key in lanes:
                continue
            lanes.add(recovery.rule_key)  # the older one of a rule goes first
            if recovery.waits_for or now < recovery.due_at or (recovery.attempts and (
                    fresh_only or state(recovery) != "clear")):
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
