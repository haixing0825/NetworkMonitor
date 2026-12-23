"""Durable JSON state files of the upgrade guard, and the record of the last upgrade.

``data/upgrade-state.json`` (the journal, owned by upgrade_guard) describes an upgrade
that is still running. ``data/upgrade-last.json`` (this record) describes what happened
last once nothing is running, so a default restore undoes exactly that:

* ``completed``  - an upgrade finished; ``backup`` is the one it used, new or reused;
* ``restoring``  - a restore of ``backup`` started replacing files and has not finished;
* ``restored``   - the data is as ``backup`` left it; no upgrade has run since.

``data/restore-in-progress.json`` (the marker) exists exactly while a restore is replacing
files. It repeats what the record says then, so losing either of them hides nothing, and holds
the fingerprint of every live file it is about to replace (``before``).

What each file must hold depends on its format and state and is checked in one place (``_valid``,
``check_journal``). A field that is missing or odd makes the file unusable; it never means that
there is nothing to check.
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
ASIDE_PREFIX = "monitor.db.damaged-"
COMPLETED = "completed"
RESTORING = "restoring"
RESTORED = "restored"
_STATES = (COMPLETED, RESTORING, RESTORED)
# The format this version writes. Format 1 comes from development versions: it has no database identity.
FORMAT = 2
# What a backup holds, as declared in its manifest's "components".
COMPONENT_CONFIG = "config"
COMPONENT_DATABASE = "database"
# The phases of an upgrade under way.
PHASE_BACKED_UP = "backed_up"  # the backup exists and verifies; nothing live has changed yet
PHASE_DB_SWAPPED = "db_swapped"  # the database step is done (or was not needed)
PHASE_CONFIG_MIGRATED = "config_migrated"  # every step is done; the journal is removed next
PHASES = (PHASE_BACKED_UP, PHASE_DB_SWAPPED, PHASE_CONFIG_MIGRATED)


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
    """The record or marker, checked against what its format and state must hold."""
    state, fmt = record.get("state"), _format_of(record, "database_identity", "before")
    restore = state in (RESTORING, RESTORED)
    _require(state in _STATES, "state")
    backup = record.get("backup")
    # A restore may name a backup outside data/backups by its absolute path.
    _require(is_backup_name(backup) or (restore and isinstance(backup, str) and Path(backup).is_absolute()), "backup")
    _require(isinstance(record.get("source"), dict), "source")
    if state == COMPLETED:
        _check_upgrade(record, fmt)
        if fmt >= 2:
            has_database = COMPONENT_DATABASE in record["components"]
            identity = record.get("database_identity", "")
            _require(is_identity(identity) if has_database else identity is None, "database_identity")
        return record
    aside = record.get("aside")
    _require(aside is None or (isinstance(aside, str) and aside.startswith(ASIDE_PREFIX) and Path(aside).name == aside),
             "aside")
    if fmt < 2:
        _require(isinstance(record.get("manifest_sha256"), (str, type(None))), "manifest_sha256")
        return record
    _require(_is_hex(record.get("manifest_sha256"), 64), "manifest_sha256")
    _require(_is_hex(record.get("restore"), 32), "restore")
    _require(is_scope(record.get("components")), "components")
    _require("voids" in record and isinstance(record["voids"], (str, type(None))), "voids")
    if state == RESTORING:
        before = record.get("before")
        _require(isinstance(before, dict) and all(
            isinstance(rel, str) and (rel == "monitor.db" or rel.startswith("config/"))
            and (value is None or (is_fingerprint(value) and (value.get("wal") is None or is_fingerprint(value["wal"]))))
            for rel, value in before.items()), "before")
        _require(("monitor.db" in before) == (COMPONENT_DATABASE in record["components"]), "before")
    return record


def check_journal(journal: dict[str, Any]) -> dict[str, Any]:
    """The journal of an upgrade under way, checked like the records; it had no ``format`` before 2."""
    migrated = journal.get("migrated_db")
    has_identity = isinstance(migrated, dict) and "identity" in migrated
    fmt = _format_of({"format": 1, **journal}, *(("migrated_db",) if has_identity else ()))
    _require("format" not in journal or fmt >= 2, "format")
    _require(journal.get("phase") in PHASES, "phase")
    _require(is_backup_name(journal.get("backup")), "backup")
    _require(isinstance(journal.get("source"), dict), "source")
    _check_upgrade(journal, fmt)
    _require(journal.get("migrated_config") is None or _is_hex(journal["migrated_config"], 64), "migrated_config")
    if migrated is not None or (_steps(journal)[0] and journal["phase"] != PHASE_BACKED_UP):
        # The new database's fingerprint is written before it is swapped in.
        _require(is_fingerprint(migrated) and migrated.get("user_version") == journal["schema_to"]
                 and (fmt < 2 or is_identity(migrated.get("identity"))), "migrated_db")
    return journal


def _require(condition: object, field: str) -> None:
    if not condition:
        raise StateFileError(f"内容不完整或格式不正确（{field}）")


def _format_of(state: dict[str, Any], *newer_fields: str) -> int:
    """1: written by a development version, less strict; 2: the current one. A damaged or edited
    current file must not pass for an old one, so fields that came with 2 rule out 1."""
    fmt = state.get("format")
    _require(type(fmt) is int and fmt >= 1, "format")
    if fmt > FORMAT:
        raise StateFileError(f"由更新版本的网哨写入（记录格式 {fmt}），当前版本无法识别")
    _require(fmt >= 2 or not any(field in state for field in newer_fields), "format")
    return fmt


def _check_upgrade(state: dict[str, Any], fmt: int) -> None:
    """What the journal and the record of a finished upgrade have in common."""
    for field in ("schema_from", "config_from"):
        _require(field in state and (state[field] is None or _is_version(state[field])), field)
    for field in ("schema_to", "config_to"):
        _require(_is_version(state.get(field)) and state[field] > 0, field)
    database, config = _steps(state)
    _require((state["schema_from"] or 0) <= state["schema_to"], "schema_from")
    _require((state["config_from"] or 0) <= state["config_to"], "config_from")
    source = state["source"]
    if database:
        _require(is_fingerprint(source.get("monitor.db")), "source")
    if fmt < 2:
        _require(isinstance(state.get("manifest_sha256"), (str, type(None))), "manifest_sha256")
        return
    _require(database or config, "schema_from")
    _require(is_scope(state.get("components")) and (COMPONENT_DATABASE in state["components"]) == database, "components")
    _require(set(source) == ({"monitor.db"} if database else set()), "source")
    _require(_is_hex(state.get("manifest_sha256"), 64), "manifest_sha256")
    _require(isinstance(state.get("transaction"), str) and state["transaction"], "transaction")


def _steps(state: dict[str, Any]) -> tuple[bool, bool]:
    """Whether the upgrade has a database step and a config step (None: there was no such file)."""
    schema, config = state["schema_from"], state["config_from"]
    return schema is not None and schema < state["schema_to"], config is not None and config < state["config_to"]


def _is_version(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and not set(value) - set("0123456789abcdef")


def is_identity(value: object) -> bool:
    return _is_hex(value, 32)


def is_fingerprint(value: object) -> bool:
    return isinstance(value, dict) and _is_version(value.get("bytes")) and _is_hex(value.get("sha256"), 64)


def is_scope(value: object) -> bool:
    return isinstance(value, list) and value in ([COMPONENT_CONFIG], [COMPONENT_DATABASE],
                                                 [COMPONENT_CONFIG, COMPONENT_DATABASE])


def record_backup_path(root: Path, record: dict[str, Any]) -> Path:
    return Path(root) / "data" / "backups" / record["backup"]  # an absolute path stays as it is
