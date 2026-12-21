"""Upgrade safety guard: blocks startup when an existing install cannot be upgraded safely."""
from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.utils.config import CONFIG_VERSION
from app.utils.database import SCHEMA_VERSION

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
