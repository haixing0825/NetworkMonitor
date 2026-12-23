"""File renames and deletions that ride out a short-lived lock on Windows.

Antivirus or the search indexer briefly holds a freshly written file open; on
Windows that makes ``os.replace`` and ``os.unlink`` fail with ERROR_ACCESS_DENIED (5)
or ERROR_SHARING_VIOLATION (32). Both helpers retry those for about 4.5 s in total
and re-raise anything else at once.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

# Waits between attempts (about 4.5 s in total).
_RETRY_DELAYS = (0.1, 0.2, 0.4, 0.8, 1.0, 1.0, 1.0)
_READ_DELAYS = (0.1, 0.2, 0.4, 0.8)
_logger = logging.getLogger("network_monitor.files")


def transient_lock(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)


def _with_retry(action: Callable[[], None], what: str) -> None:
    for delay in (*_RETRY_DELAYS, None):
        try:
            action()
            return
        except OSError as exc:
            if delay is None or not transient_lock(exc):
                raise
            _logger.warning("文件被占用，%.1f 秒后重试%s：%s", delay, what, exc)
            time.sleep(delay)


def replace_with_retry(source: Path, target: Path) -> None:
    """``os.replace`` that rides out a short-lived lock on Windows before giving up."""
    _with_retry(lambda: os.replace(source, target), f"重命名 {source}")


def unlink_with_retry(path: Path) -> None:
    """``unlink(missing_ok=True)`` that rides out a short-lived lock on Windows before giving up."""
    _with_retry(lambda: Path(path).unlink(missing_ok=True), f"删除 {path}")


def read_text_with_retry(path: Path) -> str:
    """Read a small UTF-8 file that another program may hold for a moment (about 1.5 s in total)."""
    for delay in _READ_DELAYS:
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            if not transient_lock(exc):
                raise
            time.sleep(delay)
    return Path(path).read_text(encoding="utf-8")


def fsync_file(path: Path) -> None:
    """Flush a finished file to disk; a read-only file (Windows needs a writable handle) is left to the OS."""
    try:
        with open(path, "r+b") as file:
            os.fsync(file.fileno())
    except PermissionError:
        pass


def fsync_directory(directory: Path) -> None:
    """Make a rename in ``directory`` survive a power cut (POSIX; Windows has no equivalent, NTFS journals renames)."""
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # some file systems refuse it; the rename itself is still atomic
    finally:
        os.close(fd)
