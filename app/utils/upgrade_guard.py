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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.utils.config import CONFIG_VERSION, CONFIG_VERSION_HINT, ConfigVersionError, parse_config_version
from app.utils.database import SCHEMA_VERSION
from app.utils.fs_retry import replace_with_retry, unlink_with_retry
from app.version import APP_VERSION

SPACE_FACTOR = 2.2
# With a verified backup of exactly this source already on disk (a retry after a
# crash), only the migration copy and the config still need room.
REUSE_SPACE_FACTOR = 1.2
MIGRATING_SUFFIX = ".migrating"
_BACKUP_PREFIX = "pre-upgrade-"
# What a backup holds, as declared in its manifest's "components".
COMPONENT_CONFIG = "config"
COMPONENT_DATABASE = "database"
_logger = logging.getLogger("network_monitor.upgrade")


class UpgradeBlocked(RuntimeError):
    """Startup must stop; ``reason`` says why and ``hint`` tells the user what to do."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__(reason, hint)
        self.reason = reason
        self.hint = hint

    def __str__(self) -> str:
        return self.reason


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


def _fmt_ver(v: int | None) -> str:
    return "无" if v is None else f"v{v}"


def _fmt_mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB"


def _read_config_version(settings: Path) -> int | None:
    if not settings.is_file():
        return None
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return parse_config_version(data.get("config_version"))  # exactly as ConfigManager reads it
    except ConfigVersionError as exc:
        raise UpgradeBlocked(f"配置文件 {settings} 的 {exc}", CONFIG_VERSION_HINT) from exc


def _read_db_version(db: Path) -> int | None:
    if not db.is_file():
        return None
    # Without a WAL file there is no WAL content to read; immutable=1 keeps sqlite from
    # creating -wal/-shm side files. With a WAL present, mode=ro is needed to see its content.
    wal = db.with_name(db.name + "-wal")
    mode = "mode=ro" if wal.exists() else "immutable=1"
    con = sqlite3.connect(db.resolve().as_uri() + "?" + mode, uri=True)
    try:
        has_tables = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
        if not has_tables:
            return None
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()


def _db_needs_migration(db_from: int | None) -> bool:
    """Only an older database is migrated (and backed up); a current one is never touched."""
    return db_from is not None and db_from < SCHEMA_VERSION


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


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
    journal_temp = data_dir / (JOURNAL_NAME + ".tmp")  # a journal write that never reached its rename
    if journal_temp.is_file():
        found.append((journal_temp, _size(journal_temp)))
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
        busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    finally:
        con.close()
    if busy:
        raise sqlite3.OperationalError("数据库正被其他程序占用，无法完成检查点")
    if _size(db.with_name(db.name + "-wal")) > 0:
        raise ValueError("原库的 -wal 文件在检查点后仍有内容，可能有其他程序正在使用数据库")


def _copy_with_sha256(source: Path, dest: Path) -> tuple[int, str]:
    """Sequential byte copy; returns (bytes, sha256 of the stream read from ``source``)."""
    digest = hashlib.sha256()
    copied = 0
    with source.open("rb") as fin, dest.open("xb") as fout:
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
            json.loads(dest.read_text(encoding="utf-8"))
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
PHASE_BACKED_UP = "backed_up"  # the backup exists and verifies; nothing live has changed yet
PHASE_DB_SWAPPED = "db_swapped"  # the database step is done (or was not needed)
PHASE_CONFIG_MIGRATED = "config_migrated"  # every step is done; the journal is removed next
_PHASES = (PHASE_BACKED_UP, PHASE_DB_SWAPPED, PHASE_CONFIG_MIGRATED)


def upgrade_journal_path(root: Path) -> Path:
    """Present from the verified backup until every upgrade step has completed."""
    return Path(root) / "data" / JOURNAL_NAME


def _write_journal(root: Path, journal: dict) -> None:
    """Atomic: a reader sees the previous journal or this one, never a torn file."""
    path = upgrade_journal_path(root)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as file:
        json.dump(journal, file, ensure_ascii=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    replace_with_retry(temp, path)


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
    return UpgradeBlocked(f"上次升级没有完成，无法继续：{detail}", _restore_advice(root, backup))


def _read_journal(root: Path) -> dict:
    """The journal of an interrupted upgrade; UpgradeBlocked when it cannot be trusted."""
    path = upgrade_journal_path(root)
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _journal_blocked(root, f"升级记录 {path} 无法读取（{exc}）", None) from exc

    def is_version(value: object) -> bool:
        return value is None or (isinstance(value, int) and not isinstance(value, bool))

    name = journal.get("backup") if isinstance(journal, dict) else None
    name_ok = isinstance(name, str) and name.startswith(_BACKUP_PREFIX) and Path(name).name == name \
        and not name.endswith(".partial")
    valid = (
        name_ok and journal.get("phase") in _PHASES
        and all(is_version(journal.get(key)) for key in ("schema_from", "config_from"))
        and isinstance(journal.get("source"), dict)
        and (journal.get("migrated_db") is None or isinstance(journal.get("migrated_db"), dict))
    )
    if not valid:
        backup = Path(root) / "data" / "backups" / name if name_ok else None
        raise _journal_blocked(root, f"升级记录 {path} 内容不完整或格式不正确", backup)
    return journal


def _verify_journal_backup(backup: Path, journal: dict) -> None:
    """The journal's backup still holds exactly the pre-upgrade data it was taken from."""
    if not backup.is_dir():
        raise _restore_blocked(f"备份目录不存在：{backup}")
    _verified_backup_files(backup)
    try:
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("source") != journal["source"]:
            raise _restore_blocked("备份清单与升级记录中的原库指纹不一致")
        if "monitor.db" in journal["source"]:
            _light_check_backup_db(backup / "monitor.db", journal["schema_from"])
    except (OSError, ValueError, AttributeError, sqlite3.Error) as exc:
        raise _restore_blocked(str(exc)) from exc


def _is_migrated_db(db: Path, fingerprint: dict | None) -> bool:
    """True when ``db`` is byte for byte the copy this upgrade verified and swapped in."""
    if not fingerprint or _size(db.with_name(db.name + "-wal")) > 0:
        return False
    return _size(db) == fingerprint.get("bytes") and _sha256(db) == fingerprint.get("sha256")


def _config_bytes(root: Path) -> int:
    config_dir = root / "config"
    return sum(_size(f) for f in config_dir.glob("*.json")) if config_dir.is_dir() else 0


def _resume_plan(root: Path, journal: dict) -> tuple[Path, UpgradePlan] | None:
    """What is left of an interrupted upgrade, or None when nothing live had changed yet.

    None means the old data is still in place exactly as the upgrade found it (the
    database swap had not committed and the config is only written after it): the
    caller starts over, reusing the journal's backup when the data still matches it.
    """
    data_dir = root / "data"
    db = data_dir / "monitor.db"
    backup = data_dir / "backups" / journal["backup"]
    config_from, db_from, _ = _read_versions(root)
    schema_from = journal["schema_from"]
    db_step = _db_needs_migration(schema_from)
    if journal["phase"] == PHASE_BACKED_UP:
        if db_step and db_from == SCHEMA_VERSION and _is_migrated_db(db, journal.get("migrated_db")):
            journal["phase"] = PHASE_DB_SWAPPED  # killed between the swap and the journal update
            _logger.info("上次升级已切换到新数据库（与升级记录中的指纹一致），从配置升级继续")
        elif not db_step or db_from == schema_from:
            return None
        else:
            raise _journal_blocked(
                root, f"当前数据库（{_fmt_ver(db_from)}）既不是升级前的原库，也不是本次升级生成的新库", backup)
    try:
        _verify_journal_backup(backup, journal)
    except UpgradeBlocked as exc:
        raise _journal_blocked(root, f"升级前备份 {backup} 校验未通过（{exc.reason}）", backup) from exc
    if db_step and db_from != SCHEMA_VERSION:
        raise _journal_blocked(root, f"升级记录显示数据库已升级，但当前数据库为 {_fmt_ver(db_from)}", backup)
    if config_from not in (journal["config_from"], CONFIG_VERSION):
        raise _journal_blocked(
            root, f"当前配置版本 {_fmt_ver(config_from)} 与升级记录（{_fmt_ver(journal['config_from'])}）不一致", backup)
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
            migrated = ConfigManager(root).migrate_settings_file(pre_upgrade_backup=backup)
        except OSError as exc:
            raise UpgradeBlocked(f"配置升级失败：{exc}", "请检查磁盘与权限后重新启动，升级会从中断处继续。") from exc
        if migrated:
            _logger.info("配置升级完成：→ v%d，耗时 %.2f 秒", CONFIG_VERSION, time.monotonic() - started)
        db_migration._fault("config_written")
        advance(PHASE_CONFIG_MIGRATED)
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
        source = json.loads((backup / "manifest.json").read_text(encoding="utf-8")).get("source") or {}
        journal = {
            "backup": backup.name, "phase": PHASE_BACKED_UP, "source": source,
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
    resuming = upgrade_journal_path(root).exists()
    if not resuming and not _read_versions(root)[2]:
        return None
    started = time.monotonic()
    notice = fatal_notice.show_progress_notice(UPGRADE_NOTICE_TITLE, UPGRADE_NOTICE_TEXT) if show_notice else None
    _write_marker(root)
    try:
        if resuming:
            journal = _read_journal(root)
            resumed = _resume_plan(root, journal)
            if resumed is None:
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


def _restore_blocked(detail: str) -> UpgradeBlocked:
    return UpgradeBlocked(f"备份校验失败：{detail}", "请换一份备份，或重新从升级前的备份副本中复制。当前数据未做任何修改。")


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


def backup_components(manifest: dict) -> list[str] | None:
    """The declared scope of a backup manifest, or None when it declares none (older manifests)."""
    components = manifest.get("components")
    return list(components) if isinstance(components, list) else None


def is_config_only(manifest: dict) -> bool:
    return backup_components(manifest) == [COMPONENT_CONFIG]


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


def restore_backup(root: Path, backup_dir: Path) -> None:
    """Put a verified pre-upgrade backup back in place of the current config and database.

    The caller must hold the single-instance guard. Everything is verified and staged
    before the first live file is replaced; config files absent from the backup are kept.
    A config-only backup (``"components": ["config"]``) restores the config files and
    leaves the live database as it is.
    """
    root = Path(root)
    backup_dir = Path(backup_dir)
    files = _verified_backup_files(backup_dir)
    if not files:
        raise _restore_blocked("清单中没有任何文件")
    _check_scope(root, backup_dir, files)
    targets = {rel: root / "data" / rel if rel == "monitor.db" else root / rel for rel in files}
    staged: dict[str, Path] = {}
    try:
        try:
            for rel, source in files.items():
                target = targets[rel]
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_name(target.name + ".restoring")
                shutil.copyfile(source, temp)
                staged[rel] = temp
            db_target = targets.get("monitor.db")  # in data/, unlike config/*.json
            for rel, temp in staged.items():
                if targets[rel] == db_target:
                    for suffix in ("-wal", "-shm"):
                        db_target.with_name(db_target.name + suffix).unlink(missing_ok=True)
                replace_with_retry(temp, targets[rel])
        except OSError as exc:
            raise UpgradeBlocked(f"恢复失败：{exc}", "部分文件可能已恢复，请直接重新执行恢复命令。备份目录未被改动。") from exc
    finally:
        for temp in staged.values():
            temp.unlink(missing_ok=True)
    try:
        # The pre-upgrade state is back: an interrupted upgrade's journal no longer applies.
        _remove_journal(root)
    except OSError as exc:
        raise UpgradeBlocked(
            f"数据已恢复，但无法删除升级记录 {upgrade_journal_path(root)}：{exc}",
            "请手动删除该文件后再启动网哨。",
        ) from exc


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


def pick_restore_backup(root: Path) -> dict | None:
    """The backup ``--restore-pre-upgrade`` uses by default, as a manifest item.

    The newest backup (by created_at, then name) among those that would roll something
    back: an older database schema or an older config version. Taking an older full
    backup over a newer config-only one would replace the live database with much older
    data, so the newest always wins; ``older_full_backup`` names the full one for the
    user. With no such backup, the newest one. The health page names the same backup.
    """
    backups = list_verified_backups(root)  # newest first
    return next((item for item in backups if _rolls_back(item)), backups[0] if backups else None)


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
    if directory:
        return Path(directory).resolve()
    item = pick_restore_backup(root)
    return item["path"] if item else None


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


def run_restore_command(root: Path, directory: str | None) -> int:
    """CLI body of ``--restore-pre-upgrade``; the caller already holds the single-instance guard."""
    root = Path(root)
    try:
        backup = _pick_backup(root, directory)
        if backup is None:
            report_restore(f"未找到升级前备份（{root}/data/backups）。", error=True)
            return 1
        restore_backup(root, backup)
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
                   f"请安装 v{previous} 后再启动；若直接启动当前版本，会重新执行升级。", error=False)
    return 0
