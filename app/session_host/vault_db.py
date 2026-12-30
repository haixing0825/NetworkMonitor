"""data/vault.db: a file of its own, which V4.3 neither sees nor needs. No password is in it as plain text."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from app.session_host.errors import HostApiError
from app.utils.fs_retry import fsync_directory, fsync_file
from app.utils.private_files import ensure_private_file_permissions, write_private_file

VAULT_NAME = "vault.db"
APPLICATION_ID = 0x4E4D5654  # "NMVT"
USER_VERSION = 1
UNFINISHED = ".vault-tmp-"
BACKUPS, KEEP = "ledger-backups", 7  # the same folder as the ledger's, under names that the ledger leaves alone

# A pending row came with an import that is not finished; it is of the operation ``op_id`` and not in use yet.
_TABLES = """
CREATE TABLE vault (
    id INTEGER PRIMARY KEY CHECK (id = 1), vault_id TEXT NOT NULL, kdf_json TEXT NOT NULL, salt BLOB NOT NULL, key_nonce BLOB NOT NULL,
    wrapped_key BLOB NOT NULL, dpapi_enabled INTEGER NOT NULL DEFAULT 0, dpapi_blob BLOB, backup_exported INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE credential_set (
    set_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL, endpoint_id TEXT, label TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '',
    active_slot TEXT NOT NULL DEFAULT 'unknown' CHECK (active_slot IN ('A', 'B', 'unknown')),
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'pending')), op_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX idx_set_asset ON credential_set(asset_id);
CREATE TABLE credential_slot (
    set_id TEXT NOT NULL REFERENCES credential_set(set_id) ON DELETE CASCADE, slot TEXT NOT NULL CHECK (slot IN ('A', 'B')),
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'pending')), op_id TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL, nonce BLOB NOT NULL, ciphertext BLOB NOT NULL, changed_at TEXT NOT NULL, expires_at TEXT, expiry_policy TEXT,
    last_success_at TEXT, PRIMARY KEY (set_id, slot, state, op_id));
CREATE INDEX idx_slot_op ON credential_slot(op_id);
CREATE TABLE credential_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, set_id TEXT NOT NULL REFERENCES credential_set(set_id) ON DELETE CASCADE, action TEXT NOT NULL,
    slot TEXT, at TEXT NOT NULL, detail TEXT, note TEXT);
CREATE INDEX idx_history_set ON credential_history(set_id, id);
CREATE TABLE host_op (op_id TEXT PRIMARY KEY, state TEXT NOT NULL, import_id TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
"""
# Added in phase 2 without a new USER_VERSION: phase 1 opens such a file as before and leaves these alone.
_TRUST_TABLES = (
    """CREATE TABLE IF NOT EXISTS ssh_host_key (
    host_port TEXT PRIMARY KEY, key_type TEXT NOT NULL, sha256_fingerprint TEXT NOT NULL, first_seen_at TEXT NOT NULL, trusted_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS cert_pin (
    host_port TEXT PRIMARY KEY, sha256_fingerprint TEXT NOT NULL, subject_cn TEXT NOT NULL DEFAULT '', pinned_at TEXT NOT NULL, note TEXT NOT NULL DEFAULT '')""")


def add_trust_tables(connection: sqlite3.Connection) -> None:
    for statement in _TRUST_TABLES:
        connection.execute(statement)


def unavailable(message: str) -> HostApiError:
    return HostApiError(503, "VAULT_UNAVAILABLE", message)


class VaultDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        # rw: a file that was taken away must not come back empty.
        connection = sqlite3.connect(f"{self.path.absolute().as_uri()}?mode=rw", uri=True, timeout=5.0, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            for pragma in ("busy_timeout = 5000", "synchronous = FULL", "foreign_keys = ON", "secure_delete = ON"):
                connection.execute(f"PRAGMA {pragma}")
        except BaseException:
            connection.close()
            raise
        return connection

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """One transaction, all or nothing."""
        with closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            yield connection

    def check(self) -> bool:
        """Is there a vault? Raises ``HostApiError`` for a file that is not understood, which stays as it is."""
        if not self.path.exists() or not self.path.stat().st_size:
            return False
        try:
            with closing(sqlite3.connect(f"{self.path.absolute().as_uri()}?mode=ro", uri=True, timeout=5.0)) as connection:
                application, version = (connection.execute(f"PRAGMA {name}").fetchone()[0] for name in ("application_id", "user_version"))
                empty = connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
                if empty and not application:
                    return False
                if application != APPLICATION_ID:
                    raise unavailable("data/vault.db 不是网哨的保险箱文件，保险箱已停用，文件保持原样；监控不受影响。")
                if version > USER_VERSION:
                    raise unavailable("保险箱由更新版本的网哨创建，当前版本无法打开；请升级网哨，监控不受影响。")
                if connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    raise unavailable("保险箱文件已损坏，请从 data/ledger-backups 或 .nmvault 备份恢复；监控不受影响。")
                return connection.execute("SELECT COUNT(*) FROM vault").fetchone()[0] == 1
        except (OSError, sqlite3.Error):
            raise unavailable("保险箱文件无法打开，请检查磁盘和文件权限；监控不受影响。") from None

    def create(self) -> None:
        """The empty tables. The file belongs to this user only before anything is in it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            write_private_file(self.path, "")
        if not ensure_private_file_permissions(self.path):
            raise unavailable("无法把保险箱文件设为仅当前用户可读，没有创建保险箱；请检查 data 目录的权限。")
        with closing(self.connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
        with self.write() as connection:
            if connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]:
                return
            for statement in _TABLES.split(";\n"):
                if statement.strip():
                    connection.execute(statement)
            add_trust_tables(connection)
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {USER_VERSION}")


def remove_unfinished(database: VaultDatabase) -> None:
    """What a copy left behind that was killed on its way. One host has one vault, and copies under its lock."""
    try:
        for left in (database.path.parent / BACKUPS).glob(UNFINISHED + "*"):
            shutil.rmtree(left, ignore_errors=True)
    except OSError:
        pass


def save_copy(database: VaultDatabase, app_version: str) -> Path:
    """data/ledger-backups/vault-<time>-before-restore/vault.db, still encrypted. Raises ``OSError`` or ``sqlite3.Error``."""
    folder = database.path.parent / BACKUPS
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    remove_unfinished(database)
    unfinished = folder / f"{UNFINISHED}{secrets.token_hex(6)}"
    unfinished.mkdir(mode=0o700)
    try:
        copy = unfinished / VAULT_NAME
        write_private_file(copy, "")
        with closing(database.connect()) as live, closing(sqlite3.connect(copy)) as target:
            live.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")
            if target.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("the copy is damaged")
        if not ensure_private_file_permissions(copy):
            raise OSError("cannot protect the copy")
        fsync_file(copy)
        now = datetime.now()
        write_private_file(unfinished / "manifest.json", json.dumps(
            {"format": 1, "kind": "vault", "created_at": now.isoformat(timespec="seconds"), "reason": "before-restore", "app_version": app_version}))
        final = folder / f"vault-{now:%Y%m%d-%H%M%S-%f}-before-restore"
        os.rename(unfinished, final)
        fsync_directory(folder)
    except BaseException:
        shutil.rmtree(unfinished, ignore_errors=True)
        raise
    for old in sorted(folder.glob("vault-*-before-restore"))[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)
    return final
