"""What the live data is, compared with what an upgrade or a restore left behind.

A version number alone says little: an old or another database of the right version can be put
in place by hand, and rows, ids and times can look alike. A database is known by the random
identity its upgrade wrote into it (``app_state.database_identity``), which stays when rows come
and go. A full copy of a database has the same identity and counts as that database; whether it
is the newer or the older copy cannot be told. Every decision that would replace live data asks this module; it only reads.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.utils.config import (
    CONFIG_VERSION,
    CONFIG_VERSION_HINT,
    ConfigVersionError,
    migrate_settings_dict,
    parse_config_version,
)
from app.utils.database import DATABASE_IDENTITY_KEY, SCHEMA_VERSION
from app.utils.upgrade_record import COMPONENT_CONFIG, COMPONENT_DATABASE, UpgradeBlocked, is_identity

_SETTINGS = "config/settings.json"
_SQLITE_MAGIC = b"SQLite format 3\0"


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


def _open_readonly(db: Path) -> sqlite3.Connection:
    # Without a WAL file there is no WAL content to read; immutable=1 keeps sqlite from
    # creating -wal/-shm side files. With a WAL present, mode=ro is needed to see its content.
    mode = "mode=ro" if db.with_name(db.name + "-wal").exists() else "immutable=1"
    return sqlite3.connect(db.resolve().as_uri() + "?" + mode, uri=True)


def _read_db_version(db: Path) -> int | None:
    if not db.is_file():
        return None
    con = _open_readonly(db)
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


def backup_scope(manifest: dict) -> list[str]:
    """The declared scope, else what the files amount to."""
    files = manifest.get("files") or {}
    return backup_components(manifest) or [
        *([COMPONENT_CONFIG] if any(rel.startswith("config/") for rel in files) else []),
        *([COMPONENT_DATABASE] if "monitor.db" in files else [])]


def is_config_only(manifest: dict) -> bool:
    return backup_components(manifest) == [COMPONENT_CONFIG]


def _is_exactly(db: Path, fingerprint: dict | None) -> bool:
    """``db`` is byte for byte the fingerprinted file. A non-empty WAL holds changes on top of
    it, so it never matches; an empty WAL and the -shm index carry no data."""
    if not fingerprint or not db.is_file() or _size(db.with_name(db.name + "-wal")) > 0:
        return False
    return _size(db) == fingerprint["bytes"] and _sha256(db) == fingerprint["sha256"]


class BackupUnreadable(Exception):
    """The backup's own database cannot be read."""


def _continues(db: Path, backup_db: Path) -> bool:
    """``_goes_on`` for callers that take a fresh backup in any case: doubt means no."""
    try:
        return _goes_on(db, backup_db)
    except (OSError, sqlite3.Error, BackupUnreadable):
        return False


def _goes_on(db: Path, backup_db: Path) -> bool:
    """``db`` is the backed-up database with more history, as after going back to the old version.

    Its newest backed-up check result must still be there unchanged, or have expired: the ids
    went on from it, and what is left is later or was backed up as well (a result stamped by a
    clock that was ahead outlives newer ones). A backup without any result cannot tell, and
    has nothing to lose either. Raises sqlite3.DatabaseError when ``db`` is damaged.
    """
    def query(path: Path, sql: str, params: tuple = ()) -> Any:
        con = _open_readonly(path)
        try:
            return con.execute(sql, params).fetchone()
        finally:
            con.close()

    def backed_up(sql: str, params: tuple = ()) -> Any:
        try:
            return query(backup_db, sql, params)
        except (OSError, sqlite3.Error) as exc:
            raise BackupUnreadable(str(exc)) from exc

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
    * a finished upgrade: the app has used the data since. The database is the one the upgrade
      produced: it has the identity the upgrade gave it, and does not contradict the backup;
    * a restore under way: every file is as it was when the restore began (``before``), or as in
      the backup. Nothing may have used the data since.

    No proof means no: a record without an identity, or a database whose identity cannot be read,
    takes naming the backup.
    """
    finished: bool = False
    restoring: bool = False
    schema_to: int | None = None
    config_to: int | None = None
    identity: str | None = None
    journal: dict[str, Any] | None = None
    before: dict[str, Any] | None = None

    @classmethod
    def of_upgrade(cls, state: dict[str, Any], *, finished: bool) -> Origin:
        """``state`` is a journal or a "completed" record."""
        return cls(finished=finished, schema_to=state.get("schema_to"), config_to=state.get("config_to"),
                   identity=recorded_identity(state), journal=state)

    @classmethod
    def of_restore(cls, marker: dict[str, Any]) -> Origin:
        return cls(restoring=True, before=marker.get("before"))


def recorded_identity(state: dict[str, Any]) -> str | None:
    """The identity of the database an upgrade produced, from its journal or record."""
    return state.get("database_identity") or (state.get("migrated_db") or {}).get("identity")


def overwrite_problem(root: Path, backup: Path, manifest: dict[str, Any], origin: Origin) -> str | None:
    """Why restoring ``backup`` could replace data that ``origin`` does not account for, else None.

    Judged separately for the database and the config, each only if the backup holds it, and
    every part that does not match is named. Missing data is no obstacle, nor is a file that is
    no database at all (the restore sets it aside). A config file carries no identity: after a
    finished upgrade settings.json is known by its version, and a changed file counts as edited
    in the app.
    """
    files = manifest.get("files")
    held = files if isinstance(files, dict) else {}
    problems = [_database_problem(root, backup, held["monitor.db"], origin)] if "monitor.db" in held else []
    problems.append(_config_problem(root, backup, held, origin))
    return "；".join(problem for problem in problems if problem) or None


def read_identity(db: Path) -> str | None:
    """The identity stored in ``db``; None when it has none. Raises sqlite3.Error."""
    con = _open_readonly(db)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'app_state'").fetchone():
            return None
        row = con.execute("SELECT value FROM app_state WHERE key = ?", (DATABASE_IDENTITY_KEY,)).fetchone()
    finally:
        con.close()
    return row[0] if row and is_identity(row[0]) else None


def is_no_database(db: Path) -> bool:
    """The file is there, but it is not (or no longer) an SQLite file at all."""
    try:
        with db.open("rb") as file:
            head = file.read(len(_SQLITE_MAGIC))
    except OSError:
        return False
    return bool(head) and head != _SQLITE_MAGIC


def fingerprint(path: Path) -> dict[str, Any] | None:
    """What a file holds; None when there is none. A database includes its WAL."""
    if not path.exists():
        return None
    found: dict[str, Any] = {"bytes": path.stat().st_size, "sha256": _sha256(path)}
    wal = path.with_name(path.name + "-wal")
    if _size(wal) > 0:
        found["wal"] = {"bytes": wal.stat().st_size, "sha256": _sha256(wal)}
    return found


def _is_unchanged(path: Path, before: dict[str, Any] | None) -> bool:
    """``path`` still is what ``fingerprint`` saw. Without its WAL as well: the restore removes that
    right before it replaces the database."""
    if not before or _size(path) != before["bytes"]:
        return False
    wal, had = path.with_name(path.name + "-wal"), before.get("wal")
    if _size(wal) > 0 and (not had or _size(wal) != had["bytes"] or _sha256(wal) != had["sha256"]):
        return False
    return _sha256(path) == before["sha256"]


def _database_problem(root: Path, backup: Path, info: dict, origin: Origin) -> str | None:
    db = Path(root) / "data" / "monitor.db"
    if origin.restoring:
        return _cut_database_problem(db, info, origin.before)
    try:
        live = _read_db_version(db)
        if live is None:
            return None
        if origin.finished:
            return _finished_problem(db, backup, live, origin)
        if not db.exists() or _is_exactly(db, info):
            return None
        if _is_exactly(db, (origin.journal or {}).get("migrated_db")):
            return None
    except (sqlite3.OperationalError, OSError) as exc:
        return f"无法读取当前数据库 {db}（{exc}）"
    except sqlite3.DatabaseError as exc:
        if is_no_database(db):
            return None
        return f"当前数据库 {db} 已损坏（{exc}），无法确认它的来源"
    return f"当前数据库 monitor.db（{_fmt_ver(live)}）在上次升级中断之后又有新的写入，或被替换过、已损坏"


def _cut_database_problem(db: Path, info: dict, before: dict[str, Any] | None) -> str | None:
    """Bytes decide, so that a database that was damaged all along is no obstacle."""
    try:
        if not db.exists() or _is_exactly(db, info) or _is_unchanged(db, (before or {}).get("monitor.db")):
            return None
    except OSError as exc:
        return f"无法读取当前数据库 {db}（{exc}）"
    try:
        live = _read_db_version(db)
        version = _fmt_ver(live) + ("，来自更新版本的网哨" if (live or 0) > SCHEMA_VERSION else "")
    except (sqlite3.Error, OSError):
        version = "已损坏，无法读取版本"
    if before is None:
        return (f"上次恢复由较早的开发版本开始，没有记录当时的数据，无法确认当前数据库 monitor.db（{version}）"
                "在中断之后有没有变化")
    return (f"当前数据库 monitor.db（{version}）在上次恢复中断之后又有新的写入，或已被替换，"
            "不是由那份数据升级而来")


def _finished_problem(db: Path, backup: Path, live: int | None, origin: Origin) -> str | None:
    if origin.schema_to is not None and live != origin.schema_to:
        return (f"当前数据库 monitor.db 是 {_fmt_ver(live)}，而上次升级的结果是 {_fmt_ver(origin.schema_to)}，"
                "可能被手动替换过")
    if origin.identity is None:
        return "升级记录缺失，或由较早的开发版本写入，其中没有数据库身份标识，无法确认当前数据库 monitor.db 的来源"
    found = read_identity(db)
    if found != origin.identity:
        return (f"当前数据库 monitor.db {'没有有效的身份标识' if found is None else '的身份标识与上次升级的记录不符'}，"
                "不是由那份数据升级而来")
    try:
        if _goes_on(db, backup / "monitor.db"):
            return None
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        return None  # the damage is elsewhere; the identity has told
    return "当前数据库 monitor.db 中没有升级前备份里最近的检测记录，不是由那份数据升级而来"


def _config_problem(root: Path, backup: Path, held: dict, origin: Origin) -> str | None:
    settings = Path(root) / _SETTINGS
    try:
        if _SETTINGS in held and settings.exists():
            settings.read_bytes()  # not readable is not the same as damaged
        if origin.restoring:
            return _cut_config_problem(root, held, origin.before)
        if not origin.finished:
            changed = [rel for rel in _changed_configs(root, backup, origin.journal or {}, added=False)
                       if _is_json(Path(root) / rel)]
            return f"配置文件在上次升级中断之后被修改过：{'、'.join(changed)}" if changed else None
        if _SETTINGS not in held or (live := _read_config_version(settings)) is None:
            return None
    except UpgradeBlocked as exc:
        return exc.reason
    except OSError as exc:
        return f"无法读取配置文件（{exc}）"
    if origin.config_to is not None and live != origin.config_to:
        return (f"当前配置 {settings} 是 {_fmt_ver(live)}，而上次升级的结果是 {_fmt_ver(origin.config_to)}，"
                "可能被手动替换过")
    return None


def _cut_config_problem(root: Path, held: dict, before: dict[str, Any] | None) -> str | None:
    origin_known, before = before is not None, before or {}
    changed = []
    for rel, info in sorted(held.items()):
        path = Path(root) / rel
        if not rel.startswith("config/") or not path.exists() or _is_unchanged(path, info) \
                or _is_unchanged(path, before.get(rel)):
            continue
        newer = ""
        if rel == _SETTINGS:
            try:
                version = _read_config_version(path) or 0
            except UpgradeBlocked:
                version, newer = 0, "（版本号无法识别）"
            if version > CONFIG_VERSION:
                newer = f"（{_fmt_ver(version)}，来自更新版本的网哨）"
        changed.append(rel + newer)
    if not changed:
        return None
    return f"{'配置文件在上次恢复中断之后被修改过' if origin_known else '无法确认配置文件在上次恢复中断之后有没有变化'}：" \
           f"{'、'.join(changed)}"


def _is_json(path: Path) -> bool:
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        return False
    return True
