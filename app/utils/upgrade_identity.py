"""What the live data is, compared with what an upgrade or a restore left behind.

A version number alone says little: an old or another database of the right version can be put
in place by hand. Every decision that would replace live data asks this module; it only reads.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.utils.config import (
    CONFIG_VERSION_HINT,
    ConfigVersionError,
    migrate_settings_dict,
    parse_config_version,
)
from app.utils.upgrade_record import UpgradeBlocked

# What a backup holds, as declared in its manifest's "components".
COMPONENT_CONFIG = "config"
COMPONENT_DATABASE = "database"
_SETTINGS = "config/settings.json"


def _fmt_ver(v: int | None) -> str:
    return "无" if v is None else f"v{v}"


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_sha(content: object) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def manifest_digest(manifest: dict[str, Any]) -> str:
    """Identifies a backup by its manifest: what it holds (scope, every file's sha256), where it
    came from and when. Independent of the JSON layout, and of ``previous_app_version``, which is
    only shown to the user."""
    return _canonical_sha({key: value for key, value in manifest.items() if key != "previous_app_version"})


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


def backup_components(manifest: dict) -> list[str] | None:
    """The declared scope of a backup manifest, or None when it declares none (older manifests)."""
    components = manifest.get("components")
    return [str(item) for item in components] if isinstance(components, list) else None


def is_config_only(manifest: dict) -> bool:
    return backup_components(manifest) == [COMPONENT_CONFIG]


def _is_exactly(db: Path, fingerprint: dict | None) -> bool:
    """``db`` is byte for byte the fingerprinted file. A non-empty WAL holds changes on top of
    it, so it never matches; an empty WAL and the -shm index carry no data."""
    if not fingerprint or not db.is_file() or _size(db.with_name(db.name + "-wal")) > 0:
        return False
    return _size(db) == fingerprint["bytes"] and _sha256(db) == fingerprint["sha256"]


class _BackupUnreadable(Exception):
    """The backup's own database cannot be read."""


def _continues(db: Path, backup_db: Path) -> bool:
    """``_goes_on`` for callers that take a fresh backup in any case: doubt means no."""
    try:
        return _goes_on(db, backup_db)
    except (OSError, sqlite3.Error, _BackupUnreadable):
        return False


def _goes_on(db: Path, backup_db: Path) -> bool:
    """``db`` is the backed-up database with more history, as after going back to the old version.

    Its newest backed-up check result must still be there unchanged, or have expired: the ids
    went on from it, and what is left is later or was backed up as well (a result stamped by a
    clock that was ahead outlives newer ones). A backup without any result cannot tell, and
    has nothing to lose either. Raises sqlite3.DatabaseError when ``db`` is damaged.
    """
    def query(path: Path, sql: str, params: tuple = ()) -> Any:
        wal = path.with_name(path.name + "-wal").exists()
        con = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if wal else "?immutable=1"), uri=True)
        try:
            return con.execute(sql, params).fetchone()
        finally:
            con.close()

    def backed_up(sql: str, params: tuple = ()) -> Any:
        try:
            return query(backup_db, sql, params)
        except (OSError, sqlite3.Error) as exc:
            raise _BackupUnreadable(str(exc)) from exc

    row = "SELECT id, target_name, target_addr, check_type, status, latency, check_time FROM check_history "
    newest = backed_up(row + "ORDER BY id DESC LIMIT 1")
    if newest is None:
        return True
    found = query(db, row + "WHERE id = ?", (newest[0],))
    if found is not None:
        return found == newest
    last_id = query(db, "SELECT seq FROM sqlite_sequence WHERE name = 'check_history'")
    if last_id is None or not isinstance(last_id[0], int) or last_id[0] < newest[0]:
        return False
    first = query(db, row + "ORDER BY id LIMIT 1")
    if first is None:  # everything has expired; the ids still tell
        return True
    if first[0] < newest[0]:
        return first == backed_up(row + "WHERE id = ?", (first[0],))
    return str(query(db, "SELECT MIN(check_time) FROM check_history")[0]) > str(newest[-1])


def _is_damaged(db: Path) -> bool:
    """SQLite finds the file itself broken. Reads all of it."""
    wal = db.with_name(db.name + "-wal").exists()
    try:
        con = sqlite3.connect(db.resolve().as_uri() + ("?mode=ro" if wal else "?immutable=1"), uri=True)
        try:
            return con.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
        finally:
            con.close()
    except sqlite3.OperationalError:
        return False
    except sqlite3.DatabaseError:
        return True


def _migrated_config_sha(settings: Path) -> str | None:
    """Fingerprint of what the config step makes of ``settings`` (content, not layout); None if nothing."""
    try:
        saved = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict):
        return None
    migrated, changed = migrate_settings_dict(saved)
    return _canonical_sha(migrated) if changed else None


def _changed_configs(root: Path, backup: Path, journal: dict, *, added: bool = True) -> list[str]:
    """Config files that are neither what the upgrade found nor what it wrote itself; with
    ``added`` off only those a restore would replace (not new or missing ones)."""
    files = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))["files"]
    before = {rel: info["sha256"] for rel, info in files.items() if rel.startswith("config/")}
    config_dir = root / "config"
    now = {f"config/{p.name}": p for p in config_dir.glob("*.json")} if config_dir.is_dir() else {}
    changed = sorted(set(before) ^ set(now)) if added else []
    for rel in sorted(set(before) & set(now)):
        if _sha256(now[rel]) == before[rel]:
            continue
        if rel == "config/settings.json":
            ours = {journal.get("migrated_config"), _migrated_config_sha(backup / rel)} - {None}
            try:
                if _canonical_sha(json.loads(now[rel].read_text(encoding="utf-8"))) in ours:
                    continue
            except (ValueError, RecursionError):
                pass
        changed.append(rel)
    return changed


@dataclass(frozen=True)
class Origin:
    """Where the live data should have come from.

    * an upgrade still under way: nothing has used the data since, so it is exactly what the
      upgrade found or wrote;
    * a finished upgrade: the app has used the data since. It has the versions the upgrade
      produced, and the database goes on from the backed-up history;
    * a restore under way: each part is as before the restore, or as in the backup.
    """
    finished: bool = False
    restoring: bool = False
    schema_to: int | None = None
    config_to: int | None = None
    journal: dict[str, Any] | None = None

    @classmethod
    def of_upgrade(cls, state: dict[str, Any], *, finished: bool) -> Origin:
        return cls(finished=finished, schema_to=state.get("schema_to"), config_to=state.get("config_to"), journal=state)


def overwrite_problem(
    root: Path, backup: Path, manifest: dict[str, Any], origin: Origin, *, thorough: bool = False,
) -> str | None:
    """Why restoring ``backup`` could replace data that ``origin`` does not account for, else None.

    Judged separately for the database and the config, each only if the backup holds it.
    Missing or damaged data is no obstacle: that is when a restore is needed most. A single
    config file other than settings.json carries no version, so after a finished upgrade a
    changed one counts as edited in the app. ``thorough`` reads a database that does not match
    completely before calling it foreign rather than damaged (for the command, not the page).
    """
    files = manifest.get("files")
    held = files if isinstance(files, dict) else {}
    if "monitor.db" in held and (problem := _database_problem(root, backup, held["monitor.db"], manifest, origin)):
        if not (thorough and _is_damaged(Path(root) / "data" / "monitor.db")):
            return problem
    return _config_problem(root, backup, held, manifest, origin)


def _database_problem(root: Path, backup: Path, info: dict, manifest: dict, origin: Origin) -> str | None:
    db = Path(root) / "data" / "monitor.db"
    try:
        live = _read_db_version(db)
    except (sqlite3.OperationalError, OSError) as exc:
        return f"无法读取当前数据库 {db}（{exc}）"
    except sqlite3.DatabaseError:
        return None  # damaged
    if live is None:
        return None
    if origin.finished:
        if origin.schema_to is not None and live != origin.schema_to:
            return f"当前数据库是 {_fmt_ver(live)}，而上次升级的结果是 {_fmt_ver(origin.schema_to)}，可能被手动替换过"
        try:
            goes_on = _goes_on(db, backup / "monitor.db")
        except _BackupUnreadable as exc:
            return f"备份 {backup} 中的数据库无法读取（{exc}），这份备份可能已损坏"
        except (sqlite3.OperationalError, OSError) as exc:
            return f"无法读取当前数据库 {db}（{exc}）"
        except sqlite3.DatabaseError:
            return None  # damaged
        if not goes_on:
            return "当前数据库中没有升级前备份里最近的检测记录，不是由那份数据升级而来"
        return None
    try:
        if origin.restoring:
            if _is_exactly(db, info) or live > (manifest.get("schema_version") or 0):
                return None
            return f"当前数据库（{_fmt_ver(live)}）在上次恢复之后又有新的写入，或被替换过"
        journal = origin.journal or {}
        if _is_exactly(db, info) or _is_exactly(db, journal.get("migrated_db")):
            return None
    except OSError as exc:
        return f"无法读取当前数据库 {db}（{exc}）"
    return f"当前数据库（{_fmt_ver(live)}）在上次升级中断之后又有新的写入，或被替换过"


def _config_problem(root: Path, backup: Path, held: dict, manifest: dict, origin: Origin) -> str | None:
    settings = Path(root) / _SETTINGS
    try:
        if _SETTINGS in held and settings.exists():
            settings.read_bytes()  # not readable is not the same as damaged
        if not origin.finished and not origin.restoring:
            changed = [rel for rel in _changed_configs(root, backup, origin.journal or {}, added=False)
                       if _is_json(Path(root) / rel)]
            return f"配置文件在上次升级中断之后被修改过：{'、'.join(changed)}" if changed else None
        if _SETTINGS not in held or (live := _read_config_version(settings)) is None:
            return None
        if origin.restoring:
            if live > (manifest.get("config_version") or 0) or _sha256(settings) == held[_SETTINGS].get("sha256"):
                return None
            return f"配置文件 {settings} 在上次恢复之后被修改过"
    except UpgradeBlocked as exc:
        return exc.reason
    except OSError as exc:
        return f"无法读取配置文件（{exc}）"
    if origin.config_to is not None and live != origin.config_to:
        return (f"当前配置 {settings} 是 {_fmt_ver(live)}，而上次升级的结果是 {_fmt_ver(origin.config_to)}，"
                "可能被手动替换过")
    return None


def _is_json(path: Path) -> bool:
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        return False
    return True
