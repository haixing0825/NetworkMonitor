"""Upgrade safety guard: blocks startup when an existing install cannot be upgraded safely."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from app.utils.config import CONFIG_VERSION, CONFIG_VERSION_HINT
from app.utils.database import SCHEMA_VERSION
from app.utils.fs_retry import fsync_directory, fsync_file, replace_with_retry, unlink_with_retry
from app.utils.rollback_export import export_since, remove_unfinished
from app.utils.upgrade_identity import (
    BackupUnreadable,
    Origin,
    _changed_configs,
    _continues,
    _fmt_ver,
    _is_exactly,
    _migrated_config_sha,
    _read_config_version,
    _read_db_version,
    _sha256,
    _size,
    backup_components,
    backup_scope,
    fingerprint,
    is_config_only,
    is_no_database,
    manifest_digest,
    overwrite_problem,
    recorded_identity,
)
from app.utils.upgrade_record import (
    ASIDE_PREFIX,
    BACKUP_PREFIX,
    COMPLETED,
    COMPONENT_CONFIG,
    COMPONENT_DATABASE,
    FORMAT,
    PHASE_BACKED_UP,
    PHASE_CONFIG_MIGRATED,
    PHASE_DB_SWAPPED,
    RECORD_NAME,
    RESTORED,
    RESTORING,
    StateFileError,
    UpgradeBlocked,
    check_journal,
    is_backup_name,
    is_present,
    read_marker,
    read_record,
    read_state,
    record_backup_path,
    record_path,
    restore_marker_path,
    write_state,
)
from app.version import APP_VERSION

SPACE_FACTOR = 2.2
# With a verified backup of exactly this source already on disk (a retry after a
# crash), only the migration copy and the config still need room.
REUSE_SPACE_FACTOR = 1.2
MIGRATING_SUFFIX = ".migrating"
_BACKUP_PREFIX = BACKUP_PREFIX
_logger = logging.getLogger("network_monitor.upgrade")


@dataclass(frozen=True)
class UpgradePlan:
    config_from: int | None  # None when there is no settings.json
    db_from: int | None  # None when there is no database file or it has no tables
    needs_upgrade: bool
    required_bytes: int
    free_bytes: int
    # Our own leftovers from a killed run (path, bytes): counted as free, deleted before the backup.
    leftovers: tuple[tuple[Path, int], ...] = ()
    # A verified backup of exactly the current source, reused instead of taking another one.
    reusable_backup: Path | None = None
    data_bytes: int = 0  # database + WAL + config/*.json

    @property
    def reclaimable_bytes(self) -> int:
        return sum(size for _, size in self.leftovers)


def _fmt_mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB"


def _db_needs_migration(db_from: int | None) -> bool:
    """Only an older database is migrated (and backed up); a current one is never touched."""
    return db_from is not None and db_from < SCHEMA_VERSION


def _check_writable(directory: Path) -> None:
    try:
        with tempfile.TemporaryFile(dir=directory):
            pass
    except OSError as exc:
        raise UpgradeBlocked(
            f"目录不可写：{directory}",
            "请确认当前账户对该目录有写权限，或以管理员身份运行。",
        ) from exc


def _read_versions(root: Path) -> tuple[int | None, int | None, bool]:
    """(config_from, db_from, needs_upgrade); raises UpgradeBlocked for unreadable or newer data."""
    config_from = _read_config_version(root / "config" / "settings.json")
    try:
        db_from = _read_db_version(root / "data" / "monitor.db")
    except sqlite3.DatabaseError as exc:
        raise UpgradeBlocked(
            f"无法读取数据库：{exc}",
            "数据库文件可能已损坏，原文件未做任何修改。请从备份恢复，或将其移走后重新启动。",
        ) from exc

    if (config_from is not None and config_from > CONFIG_VERSION) or \
            (db_from is not None and db_from > SCHEMA_VERSION):
        raise UpgradeBlocked(
            f"数据来自更新版本的网哨（配置 {_fmt_ver(config_from)} / 数据库 {_fmt_ver(db_from)}），"
            f"当前程序只支持到配置 v{CONFIG_VERSION} / 数据库 v{SCHEMA_VERSION}。",
            "请安装对应的新版本，或按回退指南恢复升级前备份后再使用本版本。",
        )

    if min(config_from or 0, db_from or 0) < 0:  # no version of the app writes that
        raise UpgradeBlocked(
            f"数据的版本号无效（配置 {_fmt_ver(config_from)} / 数据库 {_fmt_ver(db_from)}）", CONFIG_VERSION_HINT
            if (config_from or 0) < 0 else "数据库文件可能已损坏，原文件未做任何修改。请从备份恢复，或将其移走后重新启动。")

    needs_upgrade = (config_from is not None and config_from < CONFIG_VERSION) or \
        (db_from is not None and db_from < SCHEMA_VERSION)
    return config_from, db_from, needs_upgrade


def inspect_upgrade(root: Path) -> UpgradePlan:
    """Read-only pre-upgrade inspection; raises UpgradeBlocked when an upgrade cannot proceed safely."""
    root = Path(root)
    config_dir = root / "config"
    data_dir = root / "data"
    db = data_dir / "monitor.db"
    config_from, db_from, needs_upgrade = _read_versions(root)

    wal_bytes = _size(db.with_name(db.name + "-wal"))
    # A database that is already current is neither copied nor migrated: it needs no room.
    total = _size(db) + wal_bytes if _db_needs_migration(db_from) else 0
    if config_dir.is_dir():
        total += sum(_size(f) for f in config_dir.glob("*.json"))
    if not needs_upgrade:
        return UpgradePlan(config_from, db_from, False, math.ceil(SPACE_FACTOR * total), 0, data_bytes=total)

    for directory in (config_dir, data_dir):
        if directory.is_dir():
            _check_writable(directory)
    leftovers = tuple(_find_leftovers(data_dir))
    reusable = _find_reusable_backup(root, config_from, db_from, wal_bytes)
    required = math.ceil((REUSE_SPACE_FACTOR if reusable else SPACE_FACTOR) * total)
    free = shutil.disk_usage(data_dir if data_dir.is_dir() else root).free
    plan = UpgradePlan(config_from, db_from, True, required, free, leftovers, reusable, total)
    if free + plan.reclaimable_bytes < required:
        raise _space_blocked(plan, data_dir)
    return plan


def _tree_size(directory: Path) -> int:
    try:
        return sum(_size(p) for p in directory.rglob("*") if p.is_file())
    except OSError:
        return 0


def _find_leftovers(data_dir: Path) -> list[tuple[Path, int]]:
    """Files only a killed upgrade leaves behind; none of them is ever authoritative.

    ``monitor.db.migrating`` becomes live only through ``os.replace`` (after which the
    name is gone), and a ``.partial`` backup directory never carries a final name.
    """
    found: list[tuple[Path, int]] = []
    for name in (JOURNAL_NAME, RECORD_NAME):
        temp = data_dir / (name + ".tmp")  # a write that never reached its rename
        if temp.is_file():
            found.append((temp, _size(temp)))
    copy = data_dir / ("monitor.db" + MIGRATING_SUFFIX)
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = copy.with_name(copy.name + suffix)
        if path.is_file():
            found.append((path, _size(path)))
    backups = data_dir / "backups"
    try:
        partials = sorted(p for p in backups.glob(f"{_BACKUP_PREFIX}*.partial") if p.is_dir())
    except OSError:
        partials = []
    found.extend((p, _tree_size(p)) for p in partials)
    return found


def _backup_dirs(data_dir: Path) -> list[tuple[Path, int]]:
    """Finished pre-upgrade backup directories with their sizes, oldest name first."""
    try:
        dirs = sorted(p for p in (data_dir / "backups").glob(f"{_BACKUP_PREFIX}*")
                      if p.is_dir() and not p.name.endswith(".partial"))
    except OSError:
        return []
    return [(p, _tree_size(p)) for p in dirs]


def _space_blocked(plan: UpgradePlan, data_dir: Path) -> UpgradeBlocked:
    available = plan.free_bytes + plan.reclaimable_bytes
    reason = f"磁盘空间不足，无法安全升级：需要 {_fmt_mb(plan.required_bytes)}，可用 {_fmt_mb(available)}"
    if plan.reclaimable_bytes:
        reason += f"（含将自动清理的上次升级残留 {_fmt_mb(plan.reclaimable_bytes)}）"
    hint = f"请清理 {data_dir} 所在磁盘后重新启动。"
    backups = _backup_dirs(data_dir)
    if backups:
        lines = []
        for path, size in backups:
            keep = "，本次升级会直接使用它，请保留" if path == plan.reusable_backup else ""
            lines.append(f"  {path}（{_fmt_mb(size)}{keep}）")
        hint += ("\n以下是以前升级时留下的备份，确认不再需要回退到对应版本后，可以手动删除以腾出空间：\n"
                 + "\n".join(lines))
    hint += "\n请勿删除 monitor.db 和 config 目录。"
    return UpgradeBlocked(reason + "。", hint)


def _light_check_backup_db(path: Path, expected_version: int | None) -> None:
    """Open a backup database read-only (no side files): version and table list only.

    The full integrity pass runs once, on the migration copy (db_migration._verify).
    """
    con = sqlite3.connect(path.resolve().as_uri() + "?immutable=1", uri=True)
    try:
        version = int(con.execute("PRAGMA user_version").fetchone()[0])
        tables = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        con.close()
    if not tables:
        raise sqlite3.DatabaseError("备份数据库中没有任何表")
    if version != expected_version:
        raise sqlite3.DatabaseError(f"备份数据库版本 v{version} 与原库 v{expected_version} 不一致")


def _find_reusable_backup(root: Path, config_from: int | None, db_from: int | None, wal_bytes: int) -> Path | None:
    """The newest verified backup taken from exactly the current source, or None.

    Matches on schema/config versions, every config file's sha256 and the source
    database's sha256 (backups are byte copies of the checkpointed source). A non-empty
    WAL may hold changes the main file lacks, so it never matches.
    """
    db_step = _db_needs_migration(db_from)
    if db_step and wal_bytes > 0:
        return None
    db = root / "data" / "monitor.db"
    config_dir = root / "config"
    configs = {f"config/{p.name}": p for p in sorted(config_dir.glob("*.json"))} if config_dir.is_dir() else {}
    config_shas: dict[str, str] | None = None
    source_sha: str | None = None
    for item in list_verified_backups(root):
        source, files = item.get("source"), item.get("files")
        if not isinstance(source, dict) or not isinstance(files, dict):
            continue  # manifests written before the source fingerprint are never reused
        if item.get("schema_version") != db_from or item.get("config_version") != config_from:
            continue
        if {rel for rel in files if rel.startswith("config/")} != set(configs):
            continue
        try:
            if config_shas is None:
                config_shas = {rel: _sha256(path) for rel, path in configs.items()}
            if any(not isinstance(files[rel], dict) or files[rel].get("sha256") != sha
                   for rel, sha in config_shas.items()):
                continue
            info = source.get("monitor.db")
            if not db_step:
                if info is not None or "monitor.db" in files:
                    continue
            else:
                if not isinstance(info, dict) or info.get("bytes") != _size(db):
                    continue
                if source_sha is None:
                    source_sha = _sha256(db)
                db_file = files.get("monitor.db")
                if info.get("sha256") != source_sha or not isinstance(db_file, dict) \
                        or db_file.get("sha256") != source_sha:
                    continue
            _verified_backup_files(item["path"])
            if db_step:
                _light_check_backup_db(item["path"] / "monitor.db", db_from)
        except (OSError, sqlite3.Error, UpgradeBlocked) as exc:
            _logger.warning("升级前备份 %s 无法复用：%s", item["path"], exc)
            continue
        return item["path"]
    return None


DEFAULT_PREVIOUS_APP_VERSION = "4.1.1"
_BACKUP_HINT = "原配置与数据未做任何修改。请检查磁盘与权限后重新启动。"


def _read_previous_app_version(db_copy: Path) -> str:
    try:
        con = sqlite3.connect(db_copy.resolve().as_uri() + "?immutable=1", uri=True)
        try:
            row = con.execute("SELECT value FROM app_state WHERE key='last_app_version'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return DEFAULT_PREVIOUS_APP_VERSION
    return str(row[0]) if row and row[0] else DEFAULT_PREVIOUS_APP_VERSION


def _checkpoint_source(db: Path) -> None:
    """Fold the WAL into ``monitor.db`` so the file alone holds every committed row.

    This rewrites pages of the live file with the content they already have logically;
    the caller holds the single-instance guard, so nothing else is writing.
    """
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA busy_timeout = 5000")
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()  # undoes a write that was cut off
        busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    finally:
        con.close()
    if busy:
        raise sqlite3.OperationalError("数据库正被其他程序占用，无法完成检查点")
    if _size(db.with_name(db.name + "-wal")) > 0:
        raise ValueError("原库的 -wal 文件在检查点后仍有内容，可能有其他程序正在使用数据库")


def _in_use(exc: Exception) -> bool:
    """Whether _checkpoint_source failed because something else uses the database."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED: sqlite3 names them from Python 3.11
    # Its own two errors, and all of SQLite's before Python 3.11.
    return isinstance(exc, ValueError) or any(word in str(exc) for word in ("占用", "locked"))


def _copy_with_sha256(source: Path, dest: Path, *, private: bool = False) -> tuple[int, str]:
    """Sequential byte copy; returns (bytes, sha256 of the stream read from ``source``)."""
    digest = hashlib.sha256()
    copied = 0
    opener = (lambda path, flags: os.open(path, flags, 0o600)) if private else None
    with source.open("rb") as fin, open(dest, "xb", opener=opener) as fout:
        for chunk in iter(lambda: fin.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
            fout.write(chunk)
            copied += len(chunk)
        fout.flush()
        os.fsync(fout.fileno())
    return copied, digest.hexdigest()


def _write_backup(root: Path, plan: UpgradePlan, partial: Path, app_version: str) -> None:
    config_src = root / "config"
    db_src = root / "data" / "monitor.db"
    partial.mkdir(parents=True)
    files: dict[str, dict[str, int | str]] = {}
    source: dict[str, dict[str, int | str]] = {}

    if config_src.is_dir():
        (partial / "config").mkdir()
        for path in sorted(config_src.glob("*.json")):
            dest = partial / "config" / path.name
            expected = _sha256(path)
            shutil.copy2(path, dest)
            fsync_file(dest)
            # A corrupt file the app has set aside must neither block the upgrade nor get lost;
            # a corrupt live one is the user's to decide about, before anything is upgraded.
            if ".broken-" not in path.name:
                try:
                    json.loads(dest.read_text(encoding="utf-8"))
                except ValueError as exc:
                    raise ValueError(f"配置文件 {path} 已损坏（{exc}）。请修正它，或把它移到别处后重新启动，"
                                     "网哨会使用该项的默认配置") from exc
            actual = _sha256(dest)
            if actual != expected:
                raise ValueError(f"备份文件 config/{path.name} 与原文件不一致")
            files[f"config/{path.name}"] = {"bytes": dest.stat().st_size, "sha256": actual}

    components = [COMPONENT_CONFIG] if config_src.is_dir() else []
    previous = DEFAULT_PREVIOUS_APP_VERSION
    if _db_needs_migration(plan.db_from) and db_src.is_file():
        started = time.monotonic()
        _checkpoint_source(db_src)
        dest = partial / "monitor.db"
        copied, source_sha = _copy_with_sha256(db_src, dest)
        _logger.info("数据库已复制到备份：%s，耗时 %.2f 秒", _fmt_mb(copied), time.monotonic() - started)
        started = time.monotonic()
        # Verify by reading every byte back, then a light open (version and tables).
        if _sha256(dest) != source_sha:
            raise ValueError("备份数据库校验未通过：sha256 与原库不一致")
        _light_check_backup_db(dest, plan.db_from)
        _logger.info("备份校验通过（sha256 回读与只读打开），耗时 %.2f 秒", time.monotonic() - started)
        previous = _read_previous_app_version(dest)
        files["monitor.db"] = source["monitor.db"] = {"bytes": copied, "sha256": source_sha}
        components.append(COMPONENT_DATABASE)

    manifest = {
        "app_version": app_version,
        "previous_app_version": previous,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "config_version": plan.config_from,
        "schema_version": plan.db_from,
        # The scope of this backup; a config-only backup leaves the live database alone on restore.
        "components": components,
        "files": dict(sorted(files.items())),
        # The source the backup was taken from; a retry reuses the backup only on a match.
        "source": source,
    }
    (partial / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    fsync_file(partial / "manifest.json")


def create_verified_backup(root: Path, plan: UpgradePlan, *, app_version: str) -> Path:
    """Copy config JSON and the checkpointed database byte for byte into a verified pre-upgrade directory."""
    root = Path(root)
    backups = root / "data" / "backups"
    for stale in backups.glob(f"{_BACKUP_PREFIX}*.partial"):  # left behind by a crashed run
        shutil.rmtree(stale, ignore_errors=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{_BACKUP_PREFIX}{app_version}-{stamp}"
    partial: Path | None = None
    try:
        backups.mkdir(parents=True, exist_ok=True)
        final = backups / name
        counter = 1
        while final.exists():
            counter += 1
            final = backups / f"{name}-{counter}"
        partial = final.with_name(final.name + ".partial")
        if partial.exists():
            shutil.rmtree(partial)
        _write_backup(root, plan, partial, app_version)
        replace_with_retry(partial, final)
        fsync_directory(backups)
        return final
    except (OSError, sqlite3.Error, ValueError) as exc:
        if partial is not None:
            shutil.rmtree(partial, ignore_errors=True)
        raise UpgradeBlocked(f"升级前备份失败：{exc}", _BACKUP_HINT) from exc


def _remove_leftovers(plan: UpgradePlan) -> None:
    # Safe: the caller holds the single-instance guard and none of these is authoritative.
    for path, size in plan.leftovers:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            raise UpgradeBlocked(
                f"无法清理上次升级留下的临时文件：{path}（{exc}）",
                "请确认没有其他程序占用该文件后重新启动，或手动删除它。原配置与数据未做任何修改。",
            ) from exc
        _logger.info("已清理上次升级留下的临时文件：%s（%s）", path, _fmt_mb(size))


UPGRADE_MARKER = "upgrade-in-progress"
UPGRADE_NOTICE_TITLE = "网哨数据升级"
UPGRADE_NOTICE_TEXT = "正在升级数据，可能需要数分钟，请勿关闭程序。"


def upgrade_marker_path(root: Path) -> Path:
    """Present while an upgrade runs; a second launch reads it to tell the user to wait."""
    return Path(root) / "data" / UPGRADE_MARKER


def _write_marker(root: Path) -> None:
    marker = upgrade_marker_path(root)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"pid": os.getpid(), "started_at": datetime.now().isoformat(timespec="seconds")}),
                          encoding="utf-8")
    except OSError as exc:
        _logger.warning("无法写入升级进行中标记 %s：%s", marker, exc)


def _remove_marker(root: Path) -> None:
    try:
        upgrade_marker_path(root).unlink(missing_ok=True)
    except OSError as exc:
        _logger.warning("无法删除升级进行中标记：%s", exc)


# Upgrade journal: names the verified backup and the phase reached, so an upgrade
# killed at any point resumes instead of needing a second backup (and its room).
JOURNAL_NAME = "upgrade-state.json"


def upgrade_journal_path(root: Path) -> Path:
    """Present from the verified backup until every upgrade step has completed."""
    return Path(root) / "data" / JOURNAL_NAME


def _write_journal(root: Path, journal: dict) -> None:
    write_state(upgrade_journal_path(root), journal)


def _remove_journal(root: Path) -> None:
    path = upgrade_journal_path(root)
    unlink_with_retry(path)
    unlink_with_retry(path.with_name(path.name + ".tmp"))


def _drop_journal(root: Path, situation: str) -> None:
    """Remove a journal that no longer has work to describe; a lock that outlasts the retries is
    only logged, since the next start finds nothing to do for it and removes it then."""
    try:
        _remove_journal(root)
    except OSError as exc:
        _logger.warning("%s，但无法删除升级记录 %s（%s）；下次启动时会再次删除", situation, upgrade_journal_path(root), exc)


def _restore_advice(root: Path, backup: Path | None) -> str:
    if backup is not None:
        advice = (f"升级前备份：{backup}\n如需回到升级前的数据，请完全退出网哨后以 --restore-pre-upgrade \"{backup}\" "
                  "参数运行网哨（详见回退指南）。")
    else:
        found = [str(path) for path, _ in _backup_dirs(Path(root) / "data")]
        advice = ("如需回到升级前的数据，请完全退出网哨后以 --restore-pre-upgrade <备份目录> 参数运行网哨（详见回退指南）。"
                  + ("\n现有的升级前备份：\n" + "\n".join(f"  {p}" for p in found) if found else ""))
    return advice + "\n请勿删除 monitor.db、config 目录和上述备份。"


def _journal_blocked(root: Path, detail: str, backup: Path | None) -> UpgradeBlocked:
    keep = (f"\n如果确认当前的 monitor.db 和 config 就是要继续使用的数据，可以删除升级记录 {upgrade_journal_path(root)} "
            "后重新启动，网哨会把当前数据作为新的起点，重新检查、备份并升级；原来的备份仍可用上面的命令恢复。")
    return UpgradeBlocked(f"上次升级没有完成，无法继续：{detail}", _restore_advice(root, backup) + keep)


def _read_journal(root: Path) -> dict:
    """The journal of an interrupted upgrade; UpgradeBlocked when it cannot be trusted."""
    path = upgrade_journal_path(root)
    name = None
    try:
        journal = read_state(path)
        name = journal.get("backup")
        return check_journal(journal)
    except StateFileError as exc:
        backup = Path(root) / "data" / "backups" / name if is_backup_name(name) else None
        raise _journal_blocked(root, f"升级记录 {path} {exc}", backup) from exc


def _verify_journal_backup(backup: Path, journal: dict) -> None:
    """The journal's backup still holds exactly the pre-upgrade data it was taken from."""
    if not backup.is_dir():
        raise _restore_blocked(f"备份目录不存在：{backup}")
    _verified_backup_files(backup)
    try:
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("source") != journal["source"]:
            raise _restore_blocked("备份清单与升级记录中的原库指纹不一致")
        if any(journal[key] != manifest.get(of) for key, of in _MANIFEST_VERSIONS.items()):
            raise _restore_blocked("备份清单中的版本与升级记录不一致")
        if journal.get("format", 1) >= 2 and journal["components"] != backup_scope(manifest):
            raise _restore_blocked("备份清单的范围与升级记录不一致")
        if journal.get("manifest_sha256") not in (None, manifest_digest(manifest)):
            raise _restore_blocked("备份清单不是本次升级写下的那一份")
        if "monitor.db" in journal["source"]:
            if manifest["files"].get("monitor.db", {}).get("sha256") != journal["source"]["monitor.db"]["sha256"]:
                raise _restore_blocked("备份清单中没有升级记录所指的数据库")
            _light_check_backup_db(backup / "monitor.db", journal["schema_from"])
    except (OSError, ValueError, AttributeError, sqlite3.Error) as exc:
        raise _restore_blocked(str(exc)) from exc


def _config_bytes(root: Path) -> int:
    config_dir = root / "config"
    return sum(_size(f) for f in config_dir.glob("*.json")) if config_dir.is_dir() else 0


def _resume_plan(root: Path, journal: dict) -> tuple[Path, UpgradePlan] | None:
    """What is left of an interrupted upgrade, or None when nothing live had changed yet.

    Allowed per phase (anything else raises and changes nothing):

    * ``backed_up``: the original database, also with newer rows from the old version ->
      None; or exactly ``migrated_db`` (killed right after the swap) -> as ``db_swapped``;
    * ``db_swapped``: exactly ``migrated_db`` (an upgrade without a database step does not
      touch the database: only its version is compared), and every config file as backed
      up, or settings.json as this upgrade writes it;
    * ``config_migrated``: finished; the caller handles it without coming here.

    None means the old data is still in place exactly as the upgrade found it (the
    database swap had not committed and the config is only written after it): the
    caller starts over, reusing the journal's backup when the data still matches it.
    """
    data_dir = root / "data"
    db = data_dir / "monitor.db"
    backup = data_dir / "backups" / journal["backup"]
    try:
        config_from, db_from, _ = _read_versions(root)
    except UpgradeBlocked as exc:
        raise _journal_blocked(root, exc.reason, backup) from exc
    schema_from = journal["schema_from"]
    db_step = _db_needs_migration(schema_from)
    if journal["phase"] == PHASE_BACKED_UP:
        if not db_step:
            return None
        if db_from == schema_from:
            # Still the original, or the original the old version kept writing to: nothing was
            # changed by the upgrade, and whatever is there now is backed up before it is.
            if _continues(db, backup / "monitor.db") or _is_exactly(db, journal["source"]["monitor.db"]):
                return None
            raise _journal_blocked(root, "当前数据库不是升级开始时的那一份（其中没有升级前备份里最近的检测记录）", backup)
        if db_from != SCHEMA_VERSION or not _is_exactly(db, journal.get("migrated_db")):
            raise _journal_blocked(
                root, f"当前数据库（{_fmt_ver(db_from)}）既不是升级前的原库，也不是本次升级生成的新库", backup)
        journal["phase"] = PHASE_DB_SWAPPED  # killed between the swap and the journal update
        _logger.info("上次升级已切换到新数据库（与升级记录中的指纹一致），从配置升级继续")
    if (journal["schema_to"], journal["config_to"]) != (SCHEMA_VERSION, CONFIG_VERSION):
        raise _journal_blocked(
            root, f"它由另一个版本的网哨开始（目标为数据库 {_fmt_ver(journal['schema_to'])} / 配置 "
                  f"{_fmt_ver(journal['config_to'])}），请改用那个版本继续", backup)
    try:
        _verify_journal_backup(backup, journal)
    except UpgradeBlocked as exc:
        raise _journal_blocked(root, f"升级前备份 {backup} 校验未通过（{exc.reason}）", backup) from exc
    # Nothing opens the new database before the upgrade is finished, so it must still be
    # exactly the file that was swapped in; the version number alone proves nothing.
    if db_step and not _is_exactly(db, journal["migrated_db"]):
        raise _journal_blocked(
            root, f"当前数据库（{_fmt_ver(db_from)}）不是本次升级生成的那一份，或在升级中断后被修改过", backup)
    if not db_step and db_from != schema_from:
        raise _journal_blocked(
            root, f"当前数据库（{_fmt_ver(db_from)}）与升级记录（{_fmt_ver(schema_from)}）不一致", backup)
    try:
        changed = _changed_configs(root, backup, journal)
    except OSError as exc:
        raise _journal_blocked(root, f"无法读取配置文件（{exc}）", backup) from exc
    if changed:
        raise _journal_blocked(root, f"配置文件在升级中断后被修改过：{'、'.join(changed)}", backup)
    config_left = journal["phase"] == PHASE_DB_SWAPPED and config_from is not None and config_from < CONFIG_VERSION
    # Only the config step can be left: a temporary copy of settings.json plus its .bak.
    config_bytes = _config_bytes(root)
    required = math.ceil(SPACE_FACTOR * config_bytes) if config_left else 0
    free = shutil.disk_usage(data_dir).free
    plan = UpgradePlan(config_from, db_from, True, required, free, tuple(_find_leftovers(data_dir)), backup,
                       config_bytes)
    if free + plan.reclaimable_bytes < required:
        raise _space_blocked(plan, data_dir)
    return backup, plan


def _run_upgrade_steps(root: Path, journal: dict, backup: Path) -> None:
    """Run every step after the journal's phase, recording each one as it completes."""
    from app.utils import db_migration
    from app.utils.config import ConfigManager

    def advance(phase: str) -> None:
        journal["phase"] = phase
        try:
            _write_journal(root, journal)
        except OSError as exc:
            raise UpgradeBlocked(f"无法更新升级记录：{exc}", "请检查磁盘与权限后重新启动，升级会从中断处继续。") from exc
        db_migration._fault(phase)

    if journal["phase"] == PHASE_BACKED_UP:
        if _db_needs_migration(journal["schema_from"]):
            def record(fingerprint: dict) -> None:
                journal["migrated_db"] = fingerprint
                _write_journal(root, journal)  # before the swap: a retry can recognise the new database

            db_migration.migrate_database_via_copy(root / "data" / "monitor.db", before_swap=record)
        advance(PHASE_DB_SWAPPED)
    if journal["phase"] == PHASE_DB_SWAPPED:
        started = time.monotonic()
        try:
            expected = _migrated_config_sha(root / "config" / "settings.json")
            if expected is not None:  # before the write: a retry can recognise the new file
                journal["migrated_config"] = expected
                _write_journal(root, journal)
            migrated = ConfigManager(root).migrate_settings_file(pre_upgrade_backup=backup)
        except OSError as exc:
            raise UpgradeBlocked(f"配置升级失败：{exc}", "请检查磁盘与权限后重新启动，升级会从中断处继续。") from exc
        if migrated:
            _logger.info("配置升级完成：→ v%d，耗时 %.2f 秒", CONFIG_VERSION, time.monotonic() - started)
        db_migration._fault("config_written")
        advance(PHASE_CONFIG_MIGRATED)
    _finish_upgrade(root, journal)


def _transaction_id(journal: dict) -> str:
    return str(journal.get("transaction") or f"{journal.get('backup')}@{journal.get('started_at')}")


def _finish_upgrade(root: Path, journal: dict) -> None:
    """Record which backup this upgrade used, then drop the journal.

    While the record cannot be written the finished journal stays: it names the same
    backup, a default restore reads it first, and the next start finishes the job.
    """
    identity = recorded_identity(journal)
    # Begun by a development version that did not mark the database: the record says so.
    fmt = {"format": journal.get("format", 1), **({"database_identity": identity} if "format" in journal else {})}
    record = {
        **fmt, "state": COMPLETED, "transaction": _transaction_id(journal), "backup": journal["backup"],
        "components": journal.get("components"), "source": journal["source"],
        "manifest_sha256": journal.get("manifest_sha256"),
        **{key: journal.get(key) for key in ("schema_from", "schema_to", "config_from", "config_to", "started_at")},
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        write_state(record_path(root), record)
    except OSError as exc:
        _logger.warning("升级已完成，但无法写入 %s（%s）；保留升级记录 %s，下次启动时会再次写入",
                        record_path(root), exc, upgrade_journal_path(root))
        return
    _drop_journal(root, "升级已完成")


def _start_upgrade(root: Path, started: float) -> Path:
    from app.utils import db_migration

    plan = inspect_upgrade(root)
    _logger.info(
        "升级前检查：配置 %s → v%d，数据库 %s → v%d；数据 %s，需要 %s，可用 %s，可清理残留 %s；%s；耗时 %.2f 秒",
        _fmt_ver(plan.config_from), CONFIG_VERSION, _fmt_ver(plan.db_from), SCHEMA_VERSION,
        _fmt_mb(plan.data_bytes), _fmt_mb(plan.required_bytes), _fmt_mb(plan.free_bytes),
        _fmt_mb(plan.reclaimable_bytes),
        f"复用已校验的备份 {plan.reusable_backup}" if plan.reusable_backup else "需要新建备份",
        time.monotonic() - started,
    )
    _remove_leftovers(plan)
    if plan.reusable_backup is not None:
        backup = plan.reusable_backup
    else:
        phase = time.monotonic()
        _logger.info("开始升级前备份：数据 %s", _fmt_mb(plan.data_bytes))
        backup = create_verified_backup(root, plan, app_version=APP_VERSION)
        _logger.info("升级前备份完成：%s，耗时 %.2f 秒", backup, time.monotonic() - phase)
    try:
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        journal = {
            "format": FORMAT, "transaction": uuid.uuid4().hex, "backup": backup.name, "phase": PHASE_BACKED_UP,
            "source": manifest.get("source") or {}, "components": backup_scope(manifest),
            "manifest_sha256": manifest_digest(manifest),
            "schema_from": plan.db_from, "schema_to": SCHEMA_VERSION,
            "config_from": plan.config_from, "config_to": CONFIG_VERSION,
            "migrated_db": None, "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        _write_journal(root, journal)
    except (OSError, ValueError, AttributeError) as exc:
        raise UpgradeBlocked(f"无法写入升级记录：{exc}", _BACKUP_HINT) from exc
    db_migration._fault("backed_up")
    _run_upgrade_steps(root, journal, backup)
    return backup


def _last_resort(root: Path, backup: Path | None) -> str:
    """For a half-done restore whose backup is lost, or was not the one named now."""
    unfinished = _unfinished_restore(root)
    own = unfinished.backup(root) if unfinished is not None else None
    first = ""
    if own is not None and backup is not None and own.is_dir() and own.resolve() != backup.resolve():
        first = f"\n上次中断的恢复使用的备份还在：{own}\n请先用它重新恢复：--restore-pre-upgrade \"{own}\""
    records = [restore_marker_path(root), record_path(root)]
    if is_present(upgrade_journal_path(root)):
        records.append(upgrade_journal_path(root))
    return (first + _candidates_text(root, backup)
            + f"\n如果该备份已经找不回来、也没有其他可用的备份：删除 {'、'.join(map(str, records))} 后，"
              "网哨会直接使用现有的数据启动。现有数据可能不完整，删除前请先把 data 和 config 目录另存一份。")


@dataclass(frozen=True)
class _Unfinished:
    """A restore that has started and is not known to have finished; ``info`` is None when what
    describes it cannot be read."""
    info: dict | None
    detail: str = ""

    def backup(self, root: Path) -> Path | None:
        return record_backup_path(root, self.info) if self.info else None

    def may_miss_database(self) -> bool:
        return self.info is None or self.info.get("components") != [COMPONENT_CONFIG]


def _unfinished_restore(root: Path) -> _Unfinished | None:
    """Whether a restore was cut short: the one place that decides it.

    The marker (``data/restore-in-progress.json``) is on disk before the first live file is
    replaced and is removed after the last one has been verified and the restore recorded, so
    without a marker no restore is under way, whatever state the record is in. With one, only a
    readable record that says this very restore finished proves the opposite.
    """
    detail = ""
    try:
        record = read_record(root)
    except StateFileError as exc:
        record, detail = None, f"{record_path(root)} {exc}"
    restoring = record if record is not None and record["state"] == RESTORING else None
    if not is_present(restore_marker_path(root)):
        return _Unfinished(restoring) if restoring else None  # written before there was a marker
    try:
        marker = read_marker(root)
    except StateFileError as exc:
        return _Unfinished(restoring, f"{restore_marker_path(root)} {exc}")
    if record is not None and record["state"] == RESTORED and record.get("restore") == marker.get("restore"):
        return None
    return _Unfinished(marker, detail)


def _unfinished_blocked(root: Path, unfinished: _Unfinished) -> UpgradeBlocked:
    backup = unfinished.backup(root)
    named = f"（备份 {backup}）" if backup else ""
    # Without a directory: that checks first that nothing has changed since.
    again = "请完全退出网哨后重新执行一次恢复：--restore-pre-upgrade" if backup else \
        "请完全退出网哨后，明确指定一份包含数据库的备份重新恢复：--restore-pre-upgrade <备份目录>"
    return UpgradeBlocked(
        f"上次恢复没有完成，数据可能一部分是恢复后的、一部分是恢复前的{named}"
        + (f"；{unfinished.detail}" if unfinished.detail else ""),
        f"{again}\n恢复完成后即可正常启动。恢复状态记录在 {restore_marker_path(root)} 和 {record_path(root)}。\n"
        f"请勿删除 monitor.db、config 目录、{Path(root) / 'data' / 'backups'} 中的备份和上述记录文件。"
        + ("" if backup is not None and backup.is_dir() else _last_resort(root, backup)))


def _remove_staged_restore(root: Path) -> None:
    """Copies a restore had staged when it was killed, before it replaced anything."""
    for path in (root / "data" / "monitor.db.restoring", *(root / "config").glob("*.json.restoring")):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _logger.warning("无法删除残留文件 %s：%s", path, exc)
    remove_unfinished(root)


def _remove_restore_marker(root: Path) -> None:
    """Only once the record says the restore finished; a marker that stays is recognised by that."""
    try:
        unlink_with_retry(restore_marker_path(root))
        fsync_directory(restore_marker_path(root).parent)
    except OSError as exc:
        _logger.warning("恢复已完成，但无法删除 %s（%s）；下次启动时会再次删除", restore_marker_path(root), exc)


def _settle_last_restore(root: Path) -> None:
    """Before anything else at startup: a half-done restore blocks, an undone upgrade's journal goes."""
    unfinished = _unfinished_restore(root)
    if unfinished is not None:
        raise _unfinished_blocked(root, unfinished)
    _remove_staged_restore(root)
    if is_present(restore_marker_path(root)):
        _remove_restore_marker(root)
        if is_present(restore_marker_path(root)) and (
                is_present(upgrade_journal_path(root)) or _read_versions(root)[2]):
            # The upgrade's record would replace the one that proves the restore finished.
            raise UpgradeBlocked(
                f"上次恢复已经完成，但它的标记文件 {restore_marker_path(root)} 无法删除，暂时不能升级",
                "请关闭占用该文件的程序（例如杀毒或同步软件）后重新启动网哨。数据是完整的，不需要重新恢复。")
    try:
        record = read_record(root)
    except StateFileError as exc:
        # No restore is under way, but an upgrade would replace what the record says.
        if is_present(upgrade_journal_path(root)) or _read_versions(root)[2]:
            raise UpgradeBlocked(
                f"升级结果记录 {record_path(root)} {exc}，无法确认上一次升级或恢复的结果，不能自动升级",
                "如果文件正被其他程序占用，请稍后重新启动。\n如果文件已损坏，并且确认当前的 monitor.db 和 config "
                f"就是要继续使用的数据：把 {record_path(root)} 移到别处后重新启动，网哨会重新检查、备份并升级。"
                + _candidates_text(root)
                + "\n请勿删除 monitor.db、config 目录和升级前备份。") from exc
        _logger.warning("升级结果记录 %s %s", record_path(root), exc)
        return
    if record is not None and record["state"] == RESTORED and record.get("voids") \
            and is_present(upgrade_journal_path(root)):
        try:
            undone = _transaction_id(read_state(upgrade_journal_path(root))) == record["voids"]
        except StateFileError:
            return
        if undone:
            _drop_journal(root, "上次升级已被恢复撤销")


def ensure_upgrade_safe(root: Path, *, show_notice: bool = False) -> Path | None:
    """Inspect the install and, when an upgrade is needed, run it behind a verified backup.

    The upgrade journal (``data/upgrade-state.json``) is written once the backup has
    verified and before anything live changes; each step records its phase there. A
    start that finds a journal resumes from that phase without another backup, or
    blocks with restore advice when the journal or its backup can no longer be trusted.
    The database is migrated on a verified copy and swapped in; settings.json is then
    migrated here as well. The caller must hold the single-instance guard.
    ``show_notice`` shows a non-blocking native notice while an upgrade actually runs.
    """
    from app.utils import fatal_notice

    root = Path(root)
    _remove_marker(root)  # the guard is held: a marker here is left by a killed run
    _settle_last_restore(root)
    resuming = is_present(upgrade_journal_path(root))
    if not resuming and not _read_versions(root)[2]:
        return None
    started = time.monotonic()
    notice = fatal_notice.show_progress_notice(UPGRADE_NOTICE_TITLE, UPGRADE_NOTICE_TEXT) if show_notice else None
    _write_marker(root)
    try:
        if resuming:
            journal = _read_journal(root)
            if journal["phase"] == PHASE_CONFIG_MIGRATED:
                # Every step was done; only the bookkeeping is left. The app may have run on
                # this data since, so nothing about it is compared with the journal.
                _finish_upgrade(root, journal)
                if not _read_versions(root)[2]:
                    return root / "data" / "backups" / journal["backup"]
                resumed = None
            else:
                resumed = _resume_plan(root, journal)
            if journal["phase"] == PHASE_CONFIG_MIGRATED:
                _logger.info("上次升级已完成；当前数据又需要升级，重新开始")
            elif resumed is None:
                _logger.info("上次升级在改动任何数据之前中断（升级前备份 %s），按当前数据重新开始", journal["backup"])
                _drop_journal(root, "上次升级没有改动任何数据")
                if not _read_versions(root)[2]:
                    return None
            else:
                backup, plan = resumed
                _logger.info("继续上次中断的升级：阶段 %s，升级前备份 %s；剩余步骤需要 %s，可用 %s",
                             journal["phase"], backup, _fmt_mb(plan.required_bytes), _fmt_mb(plan.free_bytes))
                _remove_leftovers(plan)
                _run_upgrade_steps(root, journal, backup)
                _logger.info("数据升级完成，总耗时 %.2f 秒", time.monotonic() - started)
                return backup
        backup = _start_upgrade(root, started)
        _logger.info("数据升级完成，总耗时 %.2f 秒", time.monotonic() - started)
        return backup
    except UpgradeBlocked:
        raise
    except Exception as exc:  # never leave without a message: the windowed build has no console
        _logger.exception("升级时出现意外错误")
        raise UpgradeBlocked(f"升级时出现意外错误：{type(exc).__name__}: {exc}", _restore_advice(root, None)) from exc
    finally:
        _remove_marker(root)
        if notice is not None:
            notice.close()


def list_verified_backups(root: Path) -> list[dict]:
    """Backups whose manifest parses, newest first; each item is the manifest plus ``path``."""
    backups = Path(root) / "data" / "backups"
    found: list[dict] = []
    if not backups.is_dir():
        return found
    try:
        directories = list(backups.iterdir())
    except OSError as exc:
        _logger.warning("无法读取备份目录 %s：%s", backups, exc)
        return found
    for directory in directories:
        if not directory.is_dir() or not directory.name.startswith(_BACKUP_PREFIX) \
                or directory.name.endswith(".partial"):
            continue
        try:
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict):
            found.append({**manifest, "path": directory})
    found.sort(key=lambda item: (str(item.get("created_at", "")), item["path"].name), reverse=True)
    return found


_VERIFY_FAILED = "备份校验失败"


def _restore_blocked(detail: str) -> UpgradeBlocked:
    return UpgradeBlocked(f"{_VERIFY_FAILED}：{detail}", "请换一份备份，或重新从升级前的备份副本中复制。当前数据未做任何修改。")


def _verified_backup_files(backup_dir: Path) -> dict[str, Path]:
    """Relative name -> path of every manifest file, after checking presence and sha256."""
    try:
        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _restore_blocked(f"无法读取 {backup_dir / 'manifest.json'}（{exc}）") from exc
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict):
        raise _restore_blocked("manifest.json 格式不正确")
    verified: dict[str, Path] = {}
    for rel, info in files.items():
        parts = Path(rel).parts
        allowed = rel == "monitor.db" or (len(parts) == 2 and parts[0] == "config" and rel.endswith(".json"))
        if not allowed or not isinstance(info, dict):
            raise _restore_blocked(f"清单中包含不认识的文件 {rel}")
        path = backup_dir / rel
        try:
            ok = path.is_file() and _sha256(path) == info.get("sha256")
        except OSError as exc:
            raise _restore_blocked(f"无法读取 {rel}（{exc}）") from exc
        if not ok:
            raise _restore_blocked(f"{rel} 缺失或内容与清单不一致")
        verified[rel] = path
    return verified


def _check_scope(root: Path, backup_dir: Path, files: dict[str, Path]) -> None:
    """The files must be exactly what the manifest declares it holds."""
    try:
        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _restore_blocked(f"无法读取 {backup_dir / 'manifest.json'}（{exc}）") from exc
    components = backup_components(manifest)
    if components is None:
        if manifest.get("components") is not None:
            raise _restore_blocked("清单中的 components 格式不正确")
        # No declared scope: a backup without the database cannot replace a live one.
        if "monitor.db" not in files and (root / "data" / "monitor.db").exists():
            raise _restore_blocked("清单中没有 monitor.db，无法替换当前数据库")
        return
    if not components or not set(components) <= {COMPONENT_CONFIG, COMPONENT_DATABASE}:
        raise _restore_blocked(f"清单中的 components 包含不认识的内容：{components}")
    if (COMPONENT_DATABASE in components) != ("monitor.db" in files):
        raise _restore_blocked("清单声明的备份范围与其中的文件不一致")


def restore_backup(root: Path, backup_dir: Path, *, manifest_sha: str | None = None) -> Path | None:
    """Put a verified pre-upgrade backup back in place of the current config and database.

    The caller must hold the single-instance guard. Everything is verified and staged
    before the first live file is replaced; config files absent from the backup are kept.
    A config-only backup (``"components": ["config"]``) restores the config files and
    leaves the live database as it is. ``manifest_sha`` is the manifest the caller chose the
    backup by. A cut at any point after the marker was written is found at the next start.
    Returns what the database that was replaced is kept as, if it could not be read completely.
    """
    root = Path(root)
    backup_dir = Path(backup_dir)
    files = _verified_backup_files(backup_dir)
    if not files:
        raise _restore_blocked("清单中没有任何文件")
    _check_scope(root, backup_dir, files)
    record = _restore_record(root, backup_dir)
    if manifest_sha not in (None, record["manifest_sha256"]):
        raise _restore_blocked("备份清单不是升级时写下的那一份")
    unfinished = _unfinished_restore(root)
    if "monitor.db" not in files and unfinished is not None and unfinished.may_miss_database():
        raise UpgradeBlocked(
            "上次恢复没有完成，数据库可能不完整，而这份备份只包含配置",
            "请重新执行上次的恢复，或指定一份包含数据库的备份。当前数据未做任何修改。")
    manifest_files = read_state(backup_dir / "manifest.json")["files"]
    targets = {rel: root / "data" / rel if rel == "monitor.db" else root / rel for rel in files}
    staged: dict[str, Path] = {}
    fresh: Path | None = None
    try:
        try:
            for rel, source in files.items():
                target = targets[rel]
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_name(target.name + ".restoring")
                temp.unlink(missing_ok=True)
                staged[rel] = temp
                # Config files hold secrets; the app itself writes them for the owner only.
                _, sha = _copy_with_sha256(source, temp, private=rel != "monitor.db")
                if sha != manifest_files[rel].get("sha256"):
                    raise OSError(f"备份中的 {rel} 在恢复过程中发生了变化")
            record_path(root).parent.mkdir(parents=True, exist_ok=True)
            db_target = targets.get("monitor.db")  # in data/, unlike config/*.json
            set_aside = db_target is not None and (not _fold_wal(db_target) or is_no_database(db_target))
            before = {rel: fingerprint(target) for rel, target in targets.items()}
            # A retry goes on with the name of the first try: the parts of a database stay together.
            aside = unfinished.info.get("aside") if unfinished is not None and unfinished.info else None
            tried = unfinished.info if unfinished is not None and unfinished.info else {}
            if tried.get("export_failed"):
                record["export_failed"] = True
            record["exports"] = [name for name in tried.get("exports") or []
                                 if isinstance(name, str) and (root / "data" / name).is_dir()]
            # The export of the first try is enough only for the database that it was made from.
            exported = bool(record["exports"]) and tried.get("manifest_sha256") == record["manifest_sha256"] \
                and (tried.get("before") or {}).get("monitor.db") == before.get("monitor.db")
            if db_target is not None and not set_aside and not exported:
                try:
                    fresh = export_since(root, files["monitor.db"])
                    if fresh is not None:
                        record["exports"].append(fresh.name)
                except Exception:  # whatever it was: nothing may be lost that is not saved elsewhere
                    _logger.exception("无法导出升级后的记录，将另存原来的数据库")
                    record["export_failed"] = set_aside = True
            if set_aside and (aside is None or db_target.exists()):
                aside = f"{ASIDE_PREFIX}{datetime.now():%Y%m%d-%H%M%S}"
            if aside is not None:
                record["aside"] = aside
            write_state(restore_marker_path(root), {**record, "state": RESTORING, "before": before})
            fresh = None  # from now on it is on record
            # From here to the "restored" record a cut leaves a mix: startup refuses it until
            # the restore has been run again.
            write_state(record_path(root), {**record, "state": RESTORING, "before": before})
            for rel, temp in staged.items():
                if targets[rel] == db_target:
                    if set_aside:
                        _set_aside(db_target, aside)
                    # Left behind, a -journal would be "undone" in the restored database.
                    for suffix in ("-journal", "-wal", "-shm"):
                        unlink_with_retry(db_target.with_name(db_target.name + suffix))
                replace_with_retry(temp, targets[rel])
                fsync_directory(targets[rel].parent)
            for rel, target in targets.items():
                if _sha256(target) != manifest_files[rel].get("sha256"):
                    raise OSError(f"恢复后的 {target} 与备份不一致")
            write_state(record_path(root), {**record, "state": RESTORED})
        except OSError as exc:
            raise UpgradeBlocked(f"恢复失败：{exc}", "部分文件可能已恢复，请直接重新执行恢复命令。备份目录未被改动。") from exc
    finally:
        if fresh is not None:  # nothing was replaced; the next try makes it again
            shutil.rmtree(fresh, ignore_errors=True)
        for temp in staged.values():
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
    _remove_restore_marker(root)
    try:
        # The pre-upgrade state is back: an interrupted upgrade's journal no longer applies.
        _remove_journal(root)
    except OSError as exc:
        raise UpgradeBlocked(
            f"数据已恢复，但无法删除升级记录 {upgrade_journal_path(root)}：{exc}",
            "请手动删除该文件后再启动网哨。",
        ) from exc
    kept = root / "data" / aside if aside is not None else None
    return kept if kept is not None and kept.is_file() else None


def _fold_wal(db: Path) -> bool:
    """Committed rows that are only in the WAL go into the database, so that a restore cut between
    removing the one and replacing the other loses none of them; a write that was cut off is undone
    from its -journal for the same reason. False if that is not possible (damage, a full disk):
    then the files must be kept."""
    if not any(_size(db.with_name(db.name + suffix)) for suffix in ("-wal", "-journal")):
        return True
    if not db.is_file():
        return False  # a restore was cut while it set the files aside
    try:
        _checkpoint_source(db)
    except (sqlite3.DatabaseError, ValueError) as exc:
        if _in_use(exc):
            raise UpgradeBlocked(f"恢复失败：当前数据库正被占用（{exc}）",
                                 "请确认网哨和其他使用该数据库的程序都已退出，再重新执行恢复。当前数据未做任何修改。") from exc
        _logger.warning("无法合并数据库的 -wal 或 -journal 文件，将另存原来的数据库：%s", exc)
        return False
    return True


def _set_aside(db: Path, name: str) -> None:
    """Keep a database that cannot be read, or not completely, under another name."""
    for suffix in ("", "-wal", "-journal"):  # the database first: what is left then belongs to it
        source = db.with_name(db.name + suffix)
        if _size(source) > 0:
            replace_with_retry(source, db.with_name(name + suffix))
    _logger.warning("原来的 %s 无法完整读取，已另存为 %s", db, name)


def _restore_record(root: Path, backup_dir: Path) -> dict:
    """What upgrade-last.json says about this restore; ``voids`` is the interrupted upgrade it undoes."""
    manifest = read_state(backup_dir / "manifest.json")
    resolved = backup_dir.resolve()
    inside = resolved.parent == (root / "data" / "backups").resolve() and is_backup_name(resolved.name)
    voids = None
    if is_present(upgrade_journal_path(root)):
        try:
            voids = _transaction_id(read_state(upgrade_journal_path(root)))
        except StateFileError:
            pass
    source = manifest.get("source")
    return {
        "format": FORMAT, "backup": resolved.name if inside else str(resolved), "components": backup_scope(manifest),
        "source": source if isinstance(source, dict) else {}, "voids": voids,
        "manifest_sha256": manifest_digest(manifest), "restore": uuid.uuid4().hex,
        "at": datetime.now().isoformat(timespec="seconds"),
    }


def _older(value: object, current: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value < current


def _rolls_back(item: dict) -> bool:
    """Restoring this backup would take the database or the config back to an older version."""
    return _older(item.get("schema_version"), SCHEMA_VERSION) or _older(item.get("config_version"), CONFIG_VERSION)


def _holds_database(item: dict) -> bool:
    components = backup_components(item)
    files = item.get("files")
    return COMPONENT_DATABASE in components if components is not None else \
        isinstance(files, dict) and "monitor.db" in files


@dataclass(frozen=True)
class RestoreChoice:
    """What ``--restore-pre-upgrade`` without a directory does right now."""
    path: Path | None = None
    manifest: dict | None = None  # None when the backup's manifest cannot be read
    blocked: UpgradeBlocked | None = None  # why it would refuse
    manifest_sha: str | None = None  # what the restore has to find there
    done: bool = False  # already restored and nothing upgraded since: it would change nothing


def _same_place(one: Path, other: Path) -> bool:
    """Also when one is written with a short name (Windows) or goes through a link."""
    return one == other or os.path.realpath(one) == os.path.realpath(other)


def _candidates_text(root: Path, unless: Path | None = None) -> str:
    paths = [path for path, _ in _backup_dirs(Path(root) / "data") if unless is None or not _same_place(path, unless)]
    if not paths:
        return ""
    return ("\n其他升级前备份不会被自动选用。确认要恢复到哪一份后，可以明确指定它的目录"
            "（包含数据库的备份会覆盖当前数据库）：\n"
            + "\n".join(f"  --restore-pre-upgrade \"{path}\"" for path in paths))


def _choice_blocked(root: Path, detail: str, backup: Path | None = None) -> UpgradeBlocked:
    return UpgradeBlocked(f"无法确定应恢复哪一份备份：{detail}", "当前数据未做任何修改。" + _candidates_text(root, backup))


_MANIFEST_VERSIONS = {"schema_from": "schema_version", "config_from": "config_version"}


def _backup_for(root: Path, backup: Path, state: dict) -> RestoreChoice:
    """The backup a journal, record or marker names, if it is still the one it named.

    ``manifest_sha256`` binds the whole manifest, and that the content of every file. This
    detects a mix-up or damage; it is no protection against somebody who forges the record
    too. The database is only checked by size here (restore_backup reads every byte).
    """
    def refuse(detail: str) -> RestoreChoice:
        return RestoreChoice(backup, manifest, _choice_blocked(root, f"上次升级使用的备份 {backup} {detail}", backup))

    manifest: dict | None = None
    if not backup.is_dir():
        return refuse("不存在")
    try:
        manifest = read_state(backup / "manifest.json")
    except StateFileError as exc:
        return refuse(f"的清单 manifest.json {exc}")
    files, digest = manifest.get("files"), state.get("manifest_sha256")
    if not isinstance(files, dict) or (manifest.get("source") or {}) != state["source"] \
            or digest not in (None, manifest_digest(manifest)) \
            or (state.get("before") is not None and set(state["before"]) != set(files)):
        return refuse("的清单与升级记录不一致，可能被替换过")
    if state.get("format", 1) >= 2 and state["components"] != backup_scope(manifest):
        return refuse("的范围与升级记录不一致")
    if any(key in state and state[key] != manifest.get(of) for key, of in _MANIFEST_VERSIONS.items()):
        return refuse("的版本与升级记录不一致")
    for rel, info in files.items():
        path = backup / rel
        if not isinstance(info, dict) or not path.is_file() or _size(path) != info.get("bytes"):
            return refuse(f"中的 {rel} 缺失或大小不对")
        try:
            if rel != "monitor.db" and _sha256(path) != info.get("sha256"):
                return refuse(f"中的 {rel} 内容与清单不一致")
        except OSError as exc:
            return refuse(f"中的 {rel} 无法读取（{exc}）")
    if digest is None and not state["source"]:
        return RestoreChoice(backup, manifest, UpgradeBlocked(
            f"升级记录由较早的开发版本写入，无法确认备份 {backup} 就是上次升级使用的那一份",
            f"当前数据未做任何修改。确认后可以明确指定目录：--restore-pre-upgrade \"{backup}\""))
    return RestoreChoice(backup, manifest, manifest_sha=digest)


def _other_ways(root: Path, backup: Path) -> str:
    """What is left to do when ``backup`` turns out to be unusable."""
    unfinished = _unfinished_restore(root) is not None
    return "当前数据未做任何修改。" + (_last_resort if unfinished else _candidates_text)(root, backup)


def _judged(root: Path, choice: RestoreChoice, origin: Origin) -> RestoreChoice:
    """``choice``, blocked when it would replace data that ``origin`` does not account for."""
    if choice.blocked is not None or choice.path is None or choice.manifest is None:
        return choice
    try:
        problem = overwrite_problem(root, choice.path, choice.manifest, origin)
    except BackupUnreadable as exc:
        return replace(choice, blocked=UpgradeBlocked(
            f"备份 {choice.path} 中的数据库无法读取（{exc}），这份备份可能已损坏", _other_ways(root, choice.path)))
    if problem is None:
        return choice
    if origin.restoring:
        try:  # the app does not run now, so reading the whole backup holds nothing up
            _verified_backup_files(choice.path)
        except UpgradeBlocked as exc:
            return replace(choice, blocked=UpgradeBlocked(f"{problem}；{exc.reason}", _other_ways(root, choice.path)))
        advice = "上次恢复没有完成，在重新恢复之前网哨不会启动；如果这些数据要保留，请先另存 data 和 config 目录。"
    elif not origin.finished:
        advice = "上次升级没有完成；如果这些数据要保留，请先另存 data 和 config 目录。"
    else:
        advice = ("如果这些数据要保留，请不要恢复；如果是放回了旧版本的数据，可以直接使用对应的旧版本，"
                  "或重新启动当前版本再次升级。")
    return replace(choice, blocked=UpgradeBlocked(
        f"{problem}，恢复可能覆盖不属于上次升级的数据",
        f"当前数据未做任何修改。{advice}\n如仍要恢复到备份时的数据（会覆盖当前数据），请明确指定目录：--restore-pre-upgrade \"{choice.path}\""))


def _unfinished_choice(root: Path) -> RestoreChoice:
    try:
        journal = _read_journal(root)
    except UpgradeBlocked as exc:
        return RestoreChoice(blocked=_choice_blocked(root, exc.reason))
    choice = _backup_for(root, root / "data" / "backups" / journal["backup"], journal)
    # Every step done, only the journal not yet gone: as good as completed, the app may have run since.
    return _judged(root, choice, Origin.of_upgrade(journal, finished=journal["phase"] == PHASE_CONFIG_MIGRATED))


def _choice_without_record(root: Path) -> RestoreChoice:
    """Backups from before upgrade-last.json existed.

    The newest one that rolls something back, as before; but which one the last upgrade
    used is unknown, so it is taken automatically only when it leaves the database alone
    or is the only candidate.
    """
    backups = list_verified_backups(root)  # newest first
    rolling = [item for item in backups if _rolls_back(item)]
    if not backups:
        return RestoreChoice()
    pick = rolling[0] if rolling else backups[0]
    choice = RestoreChoice(pick["path"], pick)
    if _holds_database(pick):
        unreadable = [path for path, _ in _backup_dirs(Path(root) / "data") if path not in {i["path"] for i in backups}]
        if len(rolling) > 1 or unreadable:
            return RestoreChoice(pick["path"], pick, _choice_blocked(
                root, f"没有 {RECORD_NAME}，而存在多份备份，自动选择可能用错误的备份覆盖当前数据库"))
    return _judged(root, choice, Origin(finished=True, schema_to=SCHEMA_VERSION, config_to=CONFIG_VERSION))


def default_restore(root: Path) -> RestoreChoice:
    """The one decision behind a default restore; the health page shows the same.

    1. a restore that was cut short - the same backup again;
    2. an unfinished upgrade (the journal) - its backup;
    3. the record of the last finished upgrade - the backup it used, new or reused; nothing
       to do when the last thing that happened was a completed restore;
    4. none of these - see ``_choice_without_record``.
    In every case the data about to be replaced must be what that upgrade or restore left
    behind (``overwrite_problem``); anything else takes naming the directory. A named backup that is gone or damaged is reported, never replaced by another one.
    """
    root = Path(root)
    unfinished = _unfinished_restore(root)
    if unfinished is not None:
        if unfinished.info is None:
            return RestoreChoice(blocked=_unfinished_blocked(root, unfinished))
        choice = _backup_for(root, unfinished.backup(root), unfinished.info)
        if choice.blocked is not None:
            return replace(choice, blocked=UpgradeBlocked(
                choice.blocked.reason, "上次恢复没有完成。" + _last_resort(root, choice.path)))
        return _judged(root, choice, Origin.of_restore(unfinished.info))
    try:
        record, unreadable = read_record(root), None
    except StateFileError as exc:
        record, unreadable = None, _choice_blocked(root, f"升级结果记录 {record_path(root)} {exc}")
    if is_present(upgrade_journal_path(root)):
        undone = False
        if record is not None and record["state"] == RESTORED and record.get("voids"):
            try:
                undone = _transaction_id(read_state(upgrade_journal_path(root))) == record["voids"]
            except StateFileError:
                pass
        if not undone:
            return _unfinished_choice(root)
    if unreadable is not None:
        return RestoreChoice(blocked=unreadable)
    if record is None:
        return _choice_without_record(root)
    if record["state"] == RESTORED:
        return RestoreChoice(record_backup_path(root, record), done=True)
    choice = _backup_for(root, record_backup_path(root, record), record)
    return _judged(root, choice, Origin.of_upgrade(record, finished=True))


def pick_restore_backup(root: Path) -> dict | None:
    """The backup a default restore would use, as a manifest item; None when it would use none."""
    choice = default_restore(root)
    if choice.blocked is not None or choice.done or choice.path is None:
        return None
    return {**(choice.manifest or {}), "path": choice.path}


def older_full_backup(root: Path, chosen: Path) -> Path | None:
    """The newest backup older than ``chosen`` that holds a database and rolls it back, or None."""
    backups = list_verified_backups(root)
    names = [item["path"].resolve() for item in backups]
    if Path(chosen).resolve() not in names:
        return None
    later = backups[names.index(Path(chosen).resolve()) + 1:]
    return next((item["path"] for item in later
                 if _holds_database(item) and _older(item.get("schema_version"), SCHEMA_VERSION)), None)


def _pick_backup(root: Path, directory: str | None) -> Path | None:
    return _pick(root, directory)[0]


def _pick(root: Path, directory: str | None) -> tuple[Path | None, str | None]:
    """(backup, digest its manifest must have) for the restore command."""
    if directory:
        return Path(directory).resolve(), None
    choice = default_restore(root)
    if choice.blocked is not None:
        raise choice.blocked
    return choice.path, choice.manifest_sha


RESTORE_TITLE = "网哨数据恢复"


def report_restore(message: str, *, error: bool) -> None:
    """Print to the console when there is one; windowed builds (no stdout) get a dialog instead."""
    stream = sys.stderr if error else sys.stdout
    if stream is not None:
        try:
            print(message, file=stream)
        except Exception:
            pass
    if sys.stdout is None:
        from app.utils.fatal_notice import show_message

        show_message(RESTORE_TITLE, message, error=error)


def _record_of(root: Path) -> dict[str, Any]:
    try:
        return read_state(record_path(root)) or {}
    except (OSError, ValueError):
        return {}


def _exported(root: Path) -> str:
    names = _record_of(root).get("exports")
    folders = [str(Path(root) / "data" / name) for name in names if (Path(root) / "data" / name).is_dir()] if isinstance(names, list) else []
    return (f"\n升级之后的记录在旧版本中看不到，已导出到 {'、'.join(folders)}（CSV 文件，其中的“说明.txt”写明了时段）。" if folders else "")


def run_restore_command(root: Path, directory: str | None) -> int:
    """CLI body of ``--restore-pre-upgrade``; the caller already holds the single-instance guard."""
    root = Path(root)
    try:
        if not directory and (choice := default_restore(root)).done:
            report_restore(f"上次升级已经恢复过（{choice.path}），之后没有新的升级，无需再次恢复。当前数据未做任何修改。\n"
                           "如需重新覆盖为某份备份的内容，请在 --restore-pre-upgrade 后明确指定备份目录。", error=False)
            return 0
        backup, manifest_sha = _pick(root, directory)
        if backup is None:
            report_restore(f"未找到升级前备份（{root}/data/backups）。", error=True)
            return 1
        try:
            kept = restore_backup(root, backup, manifest_sha=manifest_sha)
        except UpgradeBlocked as exc:
            if not exc.reason.startswith(_VERIFY_FAILED) or (directory and _unfinished_restore(root) is None):
                raise
            what = "指定的备份" if directory else "上次升级使用的备份"
            raise UpgradeBlocked(f"{what} {backup} 无法使用。{exc.reason}", _other_ways(root, backup)) from exc
        previous = DEFAULT_PREVIOUS_APP_VERSION
        config_only = False
        try:
            manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
            previous = str(manifest.get("previous_app_version") or previous)
            config_only = is_config_only(manifest)
        except (OSError, ValueError, AttributeError):
            pass
    except UpgradeBlocked as exc:
        report_restore(f"{exc.reason}\n{exc.hint}", error=True)
        return 3
    except Exception as exc:  # never leave without a message: the windowed build has no console
        _logger.exception("恢复时出现意外错误")
        report_restore(f"恢复时出现意外错误：{type(exc).__name__}: {exc}\n请重新执行一次恢复；备份目录未被改动。", error=True)
        return 3
    if config_only:
        message = (f"已恢复升级前的配置（{backup}），数据库保持不变。\n"
                   "若直接启动当前版本，会重新执行配置升级。")
        full = older_full_backup(root, backup)
        if full is not None:
            message += (f"\n另有一份更早的、包含数据库的升级前备份：{full}\n"
                        "如需把数据库也恢复到那次升级之前（之后写入的数据会丢失），请完全退出网哨后以 "
                        f"--restore-pre-upgrade \"{full}\" 参数运行网哨。")
        report_restore(message, error=False)
        return 0
    report_restore(f"已恢复到升级前的数据（{backup}）。\n"
                   f"请安装 v{previous} 后再启动；若直接启动当前版本，会重新执行升级。"
                   + _exported(root)
                   + (f"\n恢复前的数据库{'未能导出' if _record_of(root).get('export_failed') else '无法完整读取'}，已另存为 {kept}（如有同名的 -wal、-journal 文件，请与它放在一起）；"
                      "确认不需要其中的数据后可以删除。" if kept is not None else ""), error=False)
    return 0
