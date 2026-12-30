"""data/ledger.db: the asset ledger, apart from monitor.db and targets.json (V4.4).

A file of its own, so that V4.3 neither sees nor needs it: going back to V4.3 loses nothing, and coming
again to V4.4 finds the ledger as it was. No password is ever stored here.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from app.utils.lock_order import LEDGER_DB, OrderedLock
from app.utils.private_files import ensure_private_file_permissions

LEDGER_NAME = "ledger.db"
APPLICATION_ID = 0x4E4D4C47  # "NMLG"
USER_VERSION = 1

_TABLES = """
CREATE TABLE asset (
    asset_id TEXT PRIMARY KEY, name TEXT NOT NULL, group_name TEXT NOT NULL DEFAULT '', device_type TEXT NOT NULL DEFAULT 'other',
    mgmt_ip TEXT NOT NULL DEFAULT '', asset_tag TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '', warranty_until TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    frequent INTEGER NOT NULL DEFAULT 0, monitor_check_id TEXT NOT NULL DEFAULT '', sync_digest TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1, archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX idx_asset_list ON asset(archived, name, asset_id);
CREATE INDEX idx_asset_check ON asset(monitor_check_id);
CREATE TABLE login_endpoint (
    endpoint_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES asset(asset_id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, scheme TEXT NOT NULL DEFAULT '', host TEXT NOT NULL,
    port INTEGER, path TEXT NOT NULL DEFAULT '', username_hint TEXT NOT NULL DEFAULT '', is_primary INTEGER NOT NULL DEFAULT 0,
    allow_http_autofill INTEGER NOT NULL DEFAULT 0, adapter_id TEXT, sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, auto_submit INTEGER NOT NULL DEFAULT 0);
CREATE INDEX idx_endpoint_asset ON login_endpoint(asset_id, sort_order);
CREATE TABLE login_adapter (
    adapter_id TEXT PRIMARY KEY, vendor TEXT NOT NULL, model_pattern TEXT NOT NULL DEFAULT '', config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL);
CREATE TABLE round_group (
    group_id TEXT PRIMARY KEY, name TEXT NOT NULL, asset_ids_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE TABLE import_batch (
    batch_id TEXT PRIMARY KEY, filename TEXT NOT NULL DEFAULT '', total_rows INTEGER NOT NULL DEFAULT 0,
    created_count INTEGER NOT NULL DEFAULT 0, updated_count INTEGER NOT NULL DEFAULT 0, skipped_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE op_log (
    op_id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, plan_json TEXT NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE INDEX idx_op_state ON op_log(state);
CREATE TABLE migration_log (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, summary_json TEXT NOT NULL DEFAULT '{}');
"""


def _create_tables(connection: sqlite3.Connection) -> None:
    for statement in _TABLES.split(";\n"):
        if statement.strip():
            connection.execute(statement)


# What makes a file of version n - 1 one of version n, each in one transaction with the new number.
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {1: _create_tables}


def _has_auto_submit(connection: sqlite3.Connection) -> bool:
    """The one column that came after version 1. The number stays: a program that knows only version 1 opens the file as before,
    names its columns when it writes, and so leaves this one at 0."""
    return any(row["name"] == "auto_submit" for row in connection.execute("PRAGMA table_info(login_endpoint)"))


class LedgerUnavailable(Exception):
    """The ledger cannot be used; monitoring goes on without it. The text can be shown."""


class LedgerDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._write_lock = OrderedLock(LEDGER_DB)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            connection.close()
            raise
        return connection

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """One consistent view."""
        connection = self.connect()
        try:
            connection.execute("BEGIN")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """One short transaction, all or nothing (L2)."""
        with self._write_lock:
            connection = self.connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    def version(self) -> int:
        connection = self.connect()
        try:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])
        finally:
            connection.close()

    def initialize(self, now: str, before_upgrade: Callable[[], object], logger: logging.Logger) -> None:
        """Create the file or bring it up to date. ``before_upgrade`` makes the backup; without it there is
        no upgrade. Raises ``LedgerUnavailable``, and never replaces a file it does not understand."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = self.connect()
            try:
                application = int(connection.execute("PRAGMA application_id").fetchone()[0])
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                empty = connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
                if not empty and application != APPLICATION_ID:
                    raise LedgerUnavailable("data/ledger.db 不是网哨的台账文件，台账功能已停用，监控不受影响。")
                if version > USER_VERSION:
                    raise LedgerUnavailable("台账由更新版本的网哨创建，当前版本无法打开；请升级网哨，监控不受影响。")
                if (check := connection.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
                    logger.error("台账文件检查未通过：%s", check)
                    raise LedgerUnavailable("台账文件已损坏，台账功能已停用，监控不受影响。请从 data/ledger-backups 恢复。")
                connection.execute("PRAGMA journal_mode = WAL")
            finally:
                connection.close()
            if version and version < USER_VERSION:
                before_upgrade()
            for number in range(version + 1, USER_VERSION + 1):
                with self.write() as connection:
                    MIGRATIONS[number](connection)
                    connection.execute("INSERT INTO migration_log (version, applied_at) VALUES (?, ?)", (number, now))
                    connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    connection.execute(f"PRAGMA user_version = {number}")
            with self.read() as connection:
                complete = _has_auto_submit(connection)
            if not complete:
                before_upgrade()
                with self.write() as connection:
                    if not _has_auto_submit(connection):
                        connection.execute("ALTER TABLE login_endpoint ADD COLUMN auto_submit INTEGER NOT NULL DEFAULT 0")
        except (OSError, sqlite3.Error) as error:
            logger.exception("无法打开台账")
            raise LedgerUnavailable("台账文件无法打开，台账功能已停用，监控不受影响。请检查磁盘，或从 data/ledger-backups 恢复。") from error
        if not ensure_private_file_permissions(self.path):
            logger.warning("无法把台账文件设为仅当前用户可读")
