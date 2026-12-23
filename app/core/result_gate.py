"""Decides whether a check result still says something about now (V4.2 R2.1).

Every check gets a ``Ticket`` when it begins. It becomes worthless when monitoring stood still
since (pause, resume, stop, start, sleep) or when its target was removed, disabled or is now
checked in another way. Whoever lets a result take effect asks the ticket at that very moment,
inside its own critical section:

    with self._lock, held(ticket) as valid:
        if not valid: return
        ...change state in memory...

While the block runs, monitoring cannot begin a new stretch, so there is no gap between asking
and acting. The gate's lock is the innermost one: in the block take no other lock, and do no I/O.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Hashable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from app.utils.database import MonitorDatabase

_NEVER = -1  # the generation of a check that was asked for something no longer configured


def _what_is_checked(target: dict[str, Any]) -> str:
    """Everything that decides what a result means. Names of parents, intervals or alert switches do not."""
    check_type = str(target.get("check_type", "")).lower()
    return repr(sorted((key, str(value)) for key, value in target.items()
                       if key.startswith(f"{check_type}_") or (key == "device_role" and check_type == "snmp")))


class ResultGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._epoch = 0
        self._generations = 0
        # target key -> generation, what is checked under that key, and the ids of these checks
        self._targets: dict[str, tuple[int, frozenset[str], frozenset[str]]] = {}
        # Gives something that identifies a sleep nobody has reported yet, else None.
        self.asleep: Callable[[], Hashable | None] = lambda: None
        self._known_sleep: Hashable | None = None

    @property
    def epoch(self) -> int:
        """Identifies the current stretch of monitoring."""
        return self._epoch

    def advance(self) -> None:
        """Monitoring stood still, or is about to: what was collected before no longer counts."""
        with self._lock:
            self._epoch += 1

    def set_targets(self, targets: Iterable[dict[str, Any]]) -> None:
        """Declare the enabled targets. One that comes back, or changed, is a new one."""
        wanted: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        for target in targets:
            if target.get("enabled", True) and all(field in target for field in ("name", "address", "check_type")):
                key = MonitorDatabase.target_key(target)
                checked, ids = wanted.get(key, (frozenset(), frozenset()))
                wanted[key] = checked | {_what_is_checked(target)}, ids | {str(target.get("check_id") or "")}
        with self._lock:
            targets_now = {}
            for key, declared in wanted.items():
                known = self._targets.get(key)
                # Getting an id for the first time does not make it another check.
                if known is None or known[1] != declared[0] or known[2] != declared[1] and known[2] != {""}:
                    self._generations += 1
                    targets_now[key] = (self._generations, *declared)
                else:
                    targets_now[key] = (known[0], *declared)
            self._targets = targets_now

    def issue(self, target: dict[str, Any], *, epoch: int | None = None, listed: bool = False) -> Ticket:
        """A ticket for a check of ``target`` that begins now (or began in ``epoch``).

        ``listed``: the target was taken from the configuration, so it has to be there still.
        """
        key, checked, check = MonitorDatabase.target_key(target), _what_is_checked(target), target.get("check_id")
        with self._lock:
            self._notice_sleep()
            known = self._targets.get(key)
            if known is None:
                generation = _NEVER if listed else None
            else:
                generation = known[0] if checked in known[1] and (not check or check in known[2]) else _NEVER
            return Ticket(self, key, generation, self._epoch if epoch is None else epoch)

    def _notice_sleep(self) -> None:
        sleep = self.asleep()
        if sleep is not None and sleep != self._known_sleep:
            self._known_sleep = sleep
            self._epoch += 1


class Ticket:
    __slots__ = ("_epoch", "_gate", "_generation", "_key")

    def __init__(self, gate: ResultGate, key: str, generation: int | None, epoch: int) -> None:
        self._gate, self._key, self._generation, self._epoch = gate, key, generation, epoch

    def begin(self) -> Ticket:
        """For a check that was queued: it begins only now, but is still about the same target."""
        gate = self._gate
        with gate._lock:
            gate._notice_sleep()
            return Ticket(gate, self._key, self._generation, gate._epoch)

    @contextmanager
    def hold(self) -> Iterator[bool]:
        """Whether the result counts; that cannot change before the block ends."""
        gate = self._gate
        with gate._lock:
            gate._notice_sleep()
            known = gate._targets.get(self._key)
            yield self._epoch == gate._epoch and self._generation == (known[0] if known else None)

    def is_current(self) -> bool:
        with self.hold() as valid:
            return valid


@contextmanager
def held(ticket: Ticket | None) -> Iterator[bool]:
    """``ticket.hold()``; a result without a ticket always counts."""
    if ticket is None:
        yield True
        return
    with ticket.hold() as valid:
        yield valid
