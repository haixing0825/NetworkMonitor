"""Upgrade the SQLite schema on a verified copy, then swap the copy in atomically (R1.2).

The original database's content is never changed. The only write to it is a
deliberate ``wal_checkpoint(TRUNCATE)``, which folds rows already committed in its
WAL into the main file (same logical content; the pre-upgrade backup is a byte
copy of that checkpointed file). After that, until ``os.replace`` succeeds, the
file stays byte-for-byte as it was, so a crash at any point leaves either the old
database or the fully verified new one.

The caller holds the single-instance guard: nothing else has the database open,
which is what makes the checkpoint and the removal of drained -wal/-shm files safe.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.utils.database import (
    DATABASE_IDENTITY_KEY,
    SCHEMA_VERSION,
    apply_schema,
    new_database_identity,
    schema_state,
)
from app.utils.fs_retry import fsync_directory, replace_with_retry
from app.utils.upgrade_guard import MIGRATING_SUFFIX, UpgradeBlocked, _sha256

# Tests only: called with "copied", "migrated", "verified" and "swapped" here, and by
# upgrade_guard with "backed_up", "db_swapped", "config_written" and "config_migrated".
FAULT_HOOK: Callable[[str], None] | None = None

MMAP_BYTES = 256 * 1024 * 1024
_FAILURE_HINT = "已保留升级前的数据库，程序未做修改。可重新启动重试，或按回退指南恢复。"
_logger = logging.getLogger("network_monitor.upgrade")


def _fault(point: str) -> None:
    if FAULT_HOOK is not None:
        FAULT_HOOK(point)


def table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    """Row count of every user table (SQLite's internal tables excluded)."""
    names = [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    counts = {}
    for name in names:
        quoted = '"' + name.replace('"', '""') + '"'
        counts[name] = int(connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
    return counts


def _stamp_identity(copy: sqlite3.Connection) -> str:
    """Tell the database this migration produces from every other one, also from an earlier result."""
    identity = new_database_identity()
    copy.execute("UPDATE app_state SET value = ? WHERE key = ?", (identity, DATABASE_IDENTITY_KEY))
    copy.commit()
    return identity


def _user_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _remove_copy(copy_path: Path) -> None:
    # A stale hot journal next to a fresh copy would be rolled back into it, so
    # every side file of the copy goes too.
    for suffix in ("-journal", "-wal", "-shm", ""):
        copy_path.with_name(copy_path.name + suffix).unlink(missing_ok=True)


def _verify(before: dict[str, int], source: sqlite3.Connection, copy: sqlite3.Connection) -> None:
    """Row counts against the source's (counted once, before the copy), then the one full integrity pass."""
    expected = dict(before)
    if "app_state" in expected:
        keys = {str(row[0]) for row in source.execute("SELECT key FROM app_state")}
        expected["app_state"] = len(keys | schema_state().keys() | {DATABASE_IDENTITY_KEY})
    actual = table_counts(copy)
    for table, count in expected.items():
        if actual.get(table) != count:
            raise ValueError(f"表 {table} 行数不一致：原库 {count} 行，副本 {actual.get(table)} 行")
    check = copy.execute("PRAGMA quick_check").fetchone()
    if not check or check[0] != "ok":
        raise ValueError(f"副本完整性校验未通过：{check[0] if check else '无结果'}")
    version = _user_version(copy)
    if version != SCHEMA_VERSION:
        raise ValueError(f"副本版本 v{version} 与目标 v{SCHEMA_VERSION} 不一致")


def _remove_drained_side_files(db_path: Path) -> None:
    wal = db_path.with_name(db_path.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise ValueError("原库的 -wal 文件在检查点后仍有内容，可能有其他程序正在使用数据库")
    wal.unlink(missing_ok=True)
    db_path.with_name(db_path.name + "-shm").unlink(missing_ok=True)


def migrate_database_via_copy(
    db_path: Path, *, before_swap: Callable[[dict[str, int | str]], None] | None = None,
) -> None:
    """Upgrade ``db_path`` to SCHEMA_VERSION; a no-op when it is already current.

    ``before_swap`` receives the verified copy's fingerprint (bytes, sha256,
    user_version, database identity) just before the swap, so a run killed right after it
    can tell that the new database is this upgrade's own result.
    """
    db_path = Path(db_path)
    copy_path = db_path.with_name(db_path.name + MIGRATING_SUFFIX)
    started = time.monotonic()
    source: sqlite3.Connection | None = None
    copy: sqlite3.Connection | None = None
    try:
        _remove_copy(copy_path)
        # mode=rw: never create an empty database where the old one is expected.
        source = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5.0)
        source.execute("PRAGMA busy_timeout = 5000")
        source.execute(f"PRAGMA mmap_size = {MMAP_BYTES}")
        busy = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        if busy:
            raise sqlite3.OperationalError("数据库正被其他程序占用，无法完成检查点")
        from_version = _user_version(source)
        if from_version >= SCHEMA_VERSION:
            return
        before = table_counts(source)
        total = sum(before.values())
        _logger.info("开始迁移数据库：v%d → v%d，%d 张表共 %d 行（统计耗时 %.2f 秒）",
                     from_version, SCHEMA_VERSION, len(before), total, time.monotonic() - started)

        phase = time.monotonic()
        copy = sqlite3.connect(copy_path)
        # quick_check walks b-trees in key order (random I/O); mmap makes it far cheaper.
        copy.execute(f"PRAGMA mmap_size = {MMAP_BYTES}")
        source.backup(copy)
        # Rollback journal on the copy keeps all of its content inside the one file
        # that gets renamed; MonitorDatabase switches it back to WAL on open.
        copy.execute("PRAGMA journal_mode = DELETE")
        _logger.info("已复制到迁移副本：%.1f MB，耗时 %.2f 秒",
                     copy_path.stat().st_size / (1024 * 1024), time.monotonic() - phase)
        _fault("copied")

        phase = time.monotonic()
        apply_schema(copy)
        identity = _stamp_identity(copy)
        _logger.info("副本表结构升级完成，耗时 %.2f 秒", time.monotonic() - phase)
        _fault("migrated")

        phase = time.monotonic()
        _verify(before, source, copy)
        _logger.info("副本核对通过（行数与完整性校验），耗时 %.2f 秒", time.monotonic() - phase)
        _fault("verified")

        # Windows cannot replace a file that still has an open handle.
        source.close()
        source = None
        copy.close()
        copy = None
        phase = time.monotonic()
        if before_swap is not None:
            before_swap({"bytes": copy_path.stat().st_size, "sha256": _sha256(copy_path),
                         "user_version": SCHEMA_VERSION, "identity": identity})
        _remove_drained_side_files(db_path)
        replace_with_retry(copy_path, db_path)
        fsync_directory(db_path.parent)  # before the journal says so
        _logger.info("已切换到升级后的数据库，耗时 %.2f 秒", time.monotonic() - phase)
        _fault("swapped")
    except (OSError, sqlite3.Error, ValueError) as exc:
        for connection in (source, copy):
            if connection is not None:
                connection.close()
        source = copy = None
        try:
            _remove_copy(copy_path)
        except OSError:
            pass  # the next start removes it before copying again
        raise UpgradeBlocked(f"数据库升级失败：{exc}", _FAILURE_HINT) from exc
    finally:
        for connection in (source, copy):
            if connection is not None:
                connection.close()
    _logger.info(
        "数据库迁移完成：v%d → v%d，共 %d 行，耗时 %.2f 秒",
        from_version, SCHEMA_VERSION, total, time.monotonic() - started,
    )
