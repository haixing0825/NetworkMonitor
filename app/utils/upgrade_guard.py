"""Upgrade safety guard: blocks startup when an existing install cannot be upgraded safely."""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION
from app.version import APP_VERSION

SPACE_FACTOR = 2.2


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
    version = data.get("config_version", 1)
    # bool is an int subclass; treat it as unparseable like any non-integer
    return version if isinstance(version, int) and not isinstance(version, bool) else 1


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


def inspect_upgrade(root: Path) -> UpgradePlan:
    """Read-only pre-upgrade inspection; raises UpgradeBlocked when an upgrade cannot proceed safely."""
    root = Path(root)
    config_dir = root / "config"
    data_dir = root / "data"
    db = data_dir / "monitor.db"

    config_from = _read_config_version(config_dir / "settings.json")
    try:
        db_from = _read_db_version(db)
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

    total = _size(db) + _size(db.with_name(db.name + "-wal"))
    if config_dir.is_dir():
        total += sum(_size(f) for f in config_dir.glob("*.json"))
    required = math.ceil(SPACE_FACTOR * total)
    free = shutil.disk_usage(data_dir if data_dir.is_dir() else root).free if needs_upgrade else 0

    if needs_upgrade:
        for directory in (config_dir, data_dir):
            if directory.is_dir():
                _check_writable(directory)
        if free < required:
            raise UpgradeBlocked(
                f"磁盘空间不足，无法安全升级：需要 {_fmt_mb(required)}，可用 {_fmt_mb(free)}。",
                f"请清理 {data_dir} 所在磁盘后重新启动。",
            )

    return UpgradePlan(config_from, db_from, needs_upgrade, required, free)


DEFAULT_PREVIOUS_APP_VERSION = "4.1.1"
_BACKUP_PREFIX = "pre-upgrade-"
_BACKUP_HINT = "原配置与数据未做任何修改。请检查磁盘与权限后重新启动。"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_previous_app_version(db_copy: Path) -> str:
    try:
        con = sqlite3.connect(db_copy)
        try:
            row = con.execute("SELECT value FROM app_state WHERE key='last_app_version'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return DEFAULT_PREVIOUS_APP_VERSION
    return str(row[0]) if row and row[0] else DEFAULT_PREVIOUS_APP_VERSION


def _write_backup(root: Path, plan: UpgradePlan, partial: Path, app_version: str) -> None:
    config_src = root / "config"
    db_src = root / "data" / "monitor.db"
    partial.mkdir(parents=True)

    if config_src.is_dir():
        (partial / "config").mkdir()
        for source in sorted(config_src.glob("*.json")):
            shutil.copy2(source, partial / "config" / source.name)

    previous = DEFAULT_PREVIOUS_APP_VERSION
    if plan.db_from is not None and db_src.is_file():
        dest = partial / "monitor.db"
        src_con = sqlite3.connect(db_src)
        try:
            dst_con = sqlite3.connect(dest)
            try:
                src_con.backup(dst_con)
            finally:
                dst_con.close()
        finally:
            src_con.close()
        check = sqlite3.connect(dest)
        try:
            result = check.execute("PRAGMA quick_check").fetchone()
            version = int(check.execute("PRAGMA user_version").fetchone()[0])
        finally:
            check.close()
        if not result or result[0] != "ok":
            raise sqlite3.DatabaseError(f"备份数据库校验未通过：{result[0] if result else '无结果'}")
        if version != plan.db_from:
            raise sqlite3.DatabaseError(f"备份数据库版本 v{version} 与原库 v{plan.db_from} 不一致")
        previous = _read_previous_app_version(dest)

    files: dict[str, dict[str, int | str]] = {}
    for path in sorted(p for p in partial.rglob("*") if p.is_file()):
        if path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
        files[path.relative_to(partial).as_posix()] = {"bytes": path.stat().st_size, "sha256": _sha256(path)}

    manifest = {
        "app_version": app_version,
        "previous_app_version": previous,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "config_version": plan.config_from,
        "schema_version": plan.db_from,
        "files": files,
    }
    (partial / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def create_verified_backup(root: Path, plan: UpgradePlan, *, app_version: str) -> Path:
    """Copy config JSON and the database (SQLite backup API) into a verified pre-upgrade directory."""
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
        os.replace(partial, final)
        return final
    except (OSError, sqlite3.Error, ValueError) as exc:
        if partial is not None:
            shutil.rmtree(partial, ignore_errors=True)
        raise UpgradeBlocked(f"升级前备份失败：{exc}", _BACKUP_HINT) from exc


def ensure_upgrade_safe(root: Path) -> Path | None:
    """Inspect the install and, when an upgrade is needed, take a verified backup first.

    An older database is then migrated on a verified copy; config migration happens
    later in ``ConfigManager.load_settings``.
    """
    # Imported here: db_migration imports UpgradeBlocked from this module.
    from app.utils.db_migration import migrate_database_via_copy

    root = Path(root)
    plan = inspect_upgrade(root)
    if not plan.needs_upgrade:
        return None
    backup = create_verified_backup(root, plan, app_version=APP_VERSION)
    if plan.db_from is not None and plan.db_from < SCHEMA_VERSION:
        migrate_database_via_copy(root / "data" / "monitor.db")
    return backup


def list_verified_backups(root: Path) -> list[dict]:
    """Backups whose manifest parses, newest first; each item is the manifest plus ``path``."""
    backups = Path(root) / "data" / "backups"
    found: list[dict] = []
    if not backups.is_dir():
        return found
    for directory in backups.iterdir():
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


def restore_backup(root: Path, backup_dir: Path) -> None:
    """Put a verified pre-upgrade backup back in place of the current config and database.

    The caller must hold the single-instance guard. Everything is verified and staged
    before the first live file is replaced; config files absent from the backup are kept.
    """
    root = Path(root)
    backup_dir = Path(backup_dir)
    files = _verified_backup_files(backup_dir)
    if not files:
        raise _restore_blocked("清单中没有任何文件")
    if "monitor.db" not in files and (root / "data" / "monitor.db").exists():
        raise _restore_blocked("清单中没有 monitor.db，无法替换当前数据库")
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
                os.replace(temp, targets[rel])
        except OSError as exc:
            raise UpgradeBlocked(f"恢复失败：{exc}", "部分文件可能已恢复，请直接重新执行恢复命令。备份目录未被改动。") from exc
    finally:
        for temp in staged.values():
            temp.unlink(missing_ok=True)


def _pick_backup(root: Path, directory: str | None) -> Path | None:
    if directory:
        return Path(directory).resolve()
    backups = list_verified_backups(root)
    for item in backups:
        schema = item.get("schema_version")
        if isinstance(schema, int) and schema < SCHEMA_VERSION:
            return item["path"]
    return backups[0]["path"] if backups else None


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
        try:
            previous = str(json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
                           .get("previous_app_version") or previous)
        except (OSError, ValueError, AttributeError):
            pass
    except UpgradeBlocked as exc:
        report_restore(f"{exc.reason}\n{exc.hint}", error=True)
        return 3
    report_restore(f"已恢复到升级前的数据（{backup}）。\n"
                   f"请安装 v{previous} 后再启动；若直接启动当前版本，会重新执行升级。", error=False)
    return 0
