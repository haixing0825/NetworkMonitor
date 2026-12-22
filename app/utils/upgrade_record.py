"""Durable JSON state files of the upgrade guard, and the record of the last upgrade.

``data/upgrade-state.json`` (the journal, owned by upgrade_guard) describes an upgrade
that is still running. ``data/upgrade-last.json`` (this record) describes what happened
last once nothing is running, so a default restore undoes exactly that:

* ``completed``  - an upgrade finished; ``backup`` is the one it used, new or reused;
* ``restoring``  - a restore of ``backup`` started replacing files and has not finished;
* ``restored``   - the data is as ``backup`` left it; no upgrade has run since.

``data/restore-in-progress.json`` (the marker) exists exactly while a restore is replacing
files. It repeats what the record says then, so losing either of them hides nothing.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from app.utils.fs_retry import fsync_directory, read_text_with_retry, replace_with_retry

RECORD_NAME = "upgrade-last.json"
MARKER_NAME = "restore-in-progress.json"
BACKUP_PREFIX = "pre-upgrade-"
COMPLETED = "completed"
RESTORING = "restoring"
RESTORED = "restored"
_STATES = (COMPLETED, RESTORING, RESTORED)


class UpgradeBlocked(RuntimeError):
    """Startup must stop; ``reason`` says why and ``hint`` tells the user what to do."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__(reason, hint)
        self.reason = reason
        self.hint = hint

    def __str__(self) -> str:
        return self.reason


class StateFileError(ValueError):
    """The file exists but cannot be read or does not hold what it should."""


def write_state(path: Path, data: dict[str, Any]) -> None:
    """Atomic and durable: after a power cut a reader finds the previous file or this one, never a torn one."""
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    replace_with_retry(temp, path)
    fsync_directory(path.parent)


def is_present(path: Path) -> bool:
    """False only when the file certainly does not exist (``Path.exists`` also says so without access)."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    return True


def read_state(path: Path) -> dict[str, Any]:
    """The JSON object in ``path``; a file another program holds for a moment is tried again."""
    try:
        data = json.loads(read_text_with_retry(path))
    except PermissionError as exc:
        raise StateFileError(f"正被其他程序占用或没有读取权限（{exc}）") from exc
    except OSError as exc:
        raise StateFileError(f"无法读取（{exc}）") from exc
    except (ValueError, RecursionError) as exc:
        raise StateFileError(f"内容已损坏，无法读取（{exc}）") from exc
    if not isinstance(data, dict):
        raise StateFileError("格式不正确")
    return data


def is_backup_name(value: object) -> bool:
    """A finished backup directory's plain name: never a path, never a ``.partial``."""
    return isinstance(value, str) and value.startswith(BACKUP_PREFIX) and Path(value).name == value \
        and not value.endswith(".partial")


def record_path(root: Path) -> Path:
    return Path(root) / "data" / RECORD_NAME


def restore_marker_path(root: Path) -> Path:
    return Path(root) / "data" / MARKER_NAME


def read_record(root: Path) -> dict[str, Any] | None:
    """The record, None when there is none; StateFileError when it cannot be trusted."""
    path = record_path(root)
    return _valid(read_state(path)) if is_present(path) else None


def read_marker(root: Path) -> dict[str, Any]:
    """What restore is under way; StateFileError when that cannot be told."""
    marker = _valid(read_state(restore_marker_path(root)))
    if marker["state"] != RESTORING:
        raise StateFileError("内容不完整或格式不正确")
    return marker


def _valid(record: dict[str, Any]) -> dict[str, Any]:
    backup = record.get("backup")
    # A restore may name a backup outside data/backups by its absolute path.
    named = is_backup_name(backup) or (
        record.get("state") in (RESTORING, RESTORED) and isinstance(backup, str) and Path(backup).is_absolute())
    if record.get("state") not in _STATES or not named or not isinstance(record.get("source"), dict) \
            or not isinstance(record.get("manifest_sha256"), (str, type(None))):
        raise StateFileError("内容不完整或格式不正确")
    return record


def record_backup_path(root: Path, record: dict[str, Any]) -> Path:
    return Path(root) / "data" / "backups" / record["backup"]  # an absolute path stays as it is
