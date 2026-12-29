"""The order in which this program's locks are taken (V4.4).

    L1 targets_edit_lock -> L2 ledger.db -> L3 runtime._lock -> L4 maintenance._save_lock -> L5 monitor.db

L2 is never held together with L3 to L5: what the ledger needs of the runtime is read before. L1 and L2 are
``OrderedLock``, which know their holder, so that a wrong order fails at once instead of hanging one day.
While any lock is held, no other process is called (``require_none_held``): it might be slow, or call back.
"""
from __future__ import annotations

import threading
from types import TracebackType

TARGETS_EDIT, LEDGER_DB = 1, 2
_held = threading.local()


class LockOrderError(RuntimeError):
    pass


def held() -> tuple[int, ...]:
    """The levels that this thread holds."""
    return tuple(getattr(_held, "levels", ()))


def require_none_held(action: str) -> None:
    if held():
        raise LockOrderError(f"{action} while holding L{max(held())}")


def require_not_held(level: int, action: str) -> None:
    if level in held():
        raise LockOrderError(f"{action} while holding L{level}")


class OrderedLock:
    """Used like ``threading.Lock``, released by the thread that took it."""

    def __init__(self, level: int) -> None:
        self.level = level
        self._lock = threading.Lock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if any(level >= self.level for level in held()):
            raise LockOrderError(f"L{self.level} wanted while holding L{max(held())}")
        taken = self._lock.acquire(blocking, timeout)
        if taken:
            _held.levels = (*held(), self.level)
        return taken

    def release(self) -> None:
        self._lock.release()
        _held.levels = tuple(level for level in held() if level != self.level)

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self) -> OrderedLock:
        self.acquire()
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> None:
        self.release()
