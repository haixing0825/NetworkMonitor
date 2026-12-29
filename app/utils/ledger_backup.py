"""Backups of the ledger, in data/ledger-backups/<time>-<reason>/ (V4.4).

Of each reason the last ``KEEP`` stay, so that many imports do not push out the backup before an upgrade.
They are apart from the upgrade backups of ``app.utils.upgrade_guard``, which know nothing of the ledger.
Made with SQLite's backup API, so that they are complete while the program goes on writing.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from app.utils.fs_retry import fsync_directory, fsync_file
from app.utils.ledger_db import APPLICATION_ID, LEDGER_NAME, USER_VERSION, LedgerDatabase
from app.utils.private_files import ensure_private_file_permissions, write_private_file
from app.version import APP_VERSION

FOLDER = "ledger-backups"
MANIFEST = "manifest.json"
FORMAT = 1
KEEP = 7
UPGRADE, IMPORT, RESTORE, DAILY = "schema-upgrade", "before-import", "before-restore", "daily"
_NAME = re.compile(r"(\d{8}-\d{6})(?:-(\d+))?-(schema-upgrade|before-import|before-restore|daily)")
_one_at_a_time = threading.Lock()  # taken last, and nothing else is taken within


class BackupError(Exception):
    """The text can be shown."""


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def backups_dir(database: LedgerDatabase) -> Path:
    return database.path.parent / FOLDER


def list_backups(database: LedgerDatabase) -> list[Path]:
    """The finished ones, oldest first."""
    folder = backups_dir(database)
    if not folder.is_dir():
        return []
    return sorted((path for path in folder.iterdir() if _NAME.fullmatch(path.name) and (path / MANIFEST).is_file()), key=_age)


def _age(path: Path) -> tuple[str, int]:
    """The time in the name, and the number that tells those of one second apart."""
    found = _NAME.fullmatch(path.name)
    assert found is not None
    return found[1], int(found[2] or 1)


def _reason(path: Path) -> str:
    found = _NAME.fullmatch(path.name)
    assert found is not None
    return found[3]


def _copy(source: Path, target: Path) -> tuple[int, int]:
    """Returns the version and the number of assets of the copy."""
    with closing(sqlite3.connect(source, timeout=5.0)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
        copy.execute("PRAGMA journal_mode = DELETE")  # one file, without -wal and -shm
        if copy.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("the copy is damaged")
        return (int(copy.execute("PRAGMA user_version").fetchone()[0]),
                int(copy.execute("SELECT COUNT(*) FROM asset").fetchone()[0]))


def create_backup(database: LedgerDatabase, reason: str, logger: logging.Logger, now: datetime | None = None) -> Path:
    """Raises ``BackupError``: what the backup was for must not go on then."""
    with _one_at_a_time:  # the clean-up at the end would take the unfinished files of another one
        return _create(database, reason, logger, now or datetime.now())


def _create(database: LedgerDatabase, reason: str, logger: logging.Logger, now: datetime) -> Path:
    folder = backups_dir(database)
    unfinished = folder / f".tmp-{secrets.token_hex(6)}"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        unfinished.mkdir(mode=0o700)
        copy = unfinished / LEDGER_NAME
        version, assets = _copy(database.path, copy)
        if not ensure_private_file_permissions(copy):
            raise OSError("无法限制备份文件的权限")
        fsync_file(copy)
        manifest = {
            "format": FORMAT, "created_at": now.isoformat(timespec="seconds"), "reason": reason, "app_version": APP_VERSION,
            "application_id": APPLICATION_ID, "user_version": version, "assets": assets,
            "files": [{"name": LEDGER_NAME, "size": copy.stat().st_size, "sha256": _sha256(copy)}]}
        write_private_file(unfinished / MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
        fsync_directory(unfinished)
        stamp = f"{now:%Y%m%d-%H%M%S}"
        number = max((_age(path)[1] for path in folder.glob(f"{stamp}-*") if _NAME.fullmatch(path.name)), default=0) + 1
        final = folder / (f"{stamp}-{reason}" if number == 1 else f"{stamp}-{number}-{reason}")
        os.rename(unfinished, final)
        fsync_directory(folder)
    except (OSError, sqlite3.Error) as error:
        shutil.rmtree(unfinished, ignore_errors=True)
        logger.exception("台账备份失败")
        raise BackupError("台账备份失败，请检查磁盘空间和 data/ledger-backups 的权限。") from error
    for old in [path for path in list_backups(database) if _reason(path) == reason][:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)
    for left in folder.glob(".tmp-*"):  # of a program that was stopped
        shutil.rmtree(left, ignore_errors=True)
    return final


def daily_backup(database: LedgerDatabase, logger: logging.Logger, now: datetime | None = None) -> Path | None:
    """At the first start of a day."""
    now = now or datetime.now()
    if any(path.name.startswith(f"{now:%Y%m%d}-") and path.name.endswith(DAILY) for path in list_backups(database)):
        return None
    try:
        return create_backup(database, DAILY, logger, now)
    except BackupError:
        return None  # is in the log; the start goes on


def read_manifest(directory: Path) -> dict[str, Any]:
    """The manifest of a backup whose file is as it was written. Raises ``BackupError``."""
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
        entry = next(item for item in manifest["files"] if item["name"] == LEDGER_NAME)
        intact = manifest["format"] == FORMAT and manifest["application_id"] == APPLICATION_ID and _sha256(directory / LEDGER_NAME) == entry["sha256"]
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        raise BackupError("这个台账备份不完整，无法使用。") from error
    if not intact:
        raise BackupError("这个台账备份的内容与清单不一致，无法使用。")
    if int(manifest["user_version"]) > USER_VERSION:
        raise BackupError("这个台账备份由更新版本的网哨创建，当前版本无法使用。")
    return manifest


def restore_backup(database: LedgerDatabase, directory: Path, logger: logging.Logger) -> None:
    """The present ledger is backed up first. Raises ``BackupError``; then nothing has changed."""
    read_manifest(directory)
    if database.path.exists():
        try:
            with closing(database.connect()) as connection:
                readable = connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        except sqlite3.Error:
            readable = False
        if readable:
            # Keep the one that is restored: the new backup may push it out of the last seven of its kind.
            aside = backups_dir(database) / f".restoring-{secrets.token_hex(6)}"
            shutil.copytree(directory, aside)
            try:
                create_backup(database, RESTORE, logger)
                _restore_from(database, aside / LEDGER_NAME)
            finally:
                shutil.rmtree(aside, ignore_errors=True)
            return
        damaged = database.path.with_name(f"{LEDGER_NAME}.damaged-{datetime.now():%Y%m%d-%H%M%S}")
        for suffix in ("", "-wal", "-shm"):
            part = Path(f"{database.path}{suffix}")
            if part.exists():
                os.replace(part, f"{damaged}{suffix}")
    _restore_from(database, directory / LEDGER_NAME)


def _restore_from(database: LedgerDatabase, source: Path) -> None:
    try:
        with closing(sqlite3.connect(source)) as saved, closing(sqlite3.connect(database.path, timeout=5.0)) as live:
            saved.backup(live)
            live.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error as error:
        raise BackupError("台账恢复失败，请退出网哨后重试。") from error
    ensure_private_file_permissions(database.path)
