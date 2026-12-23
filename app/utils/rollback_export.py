"""What was recorded since the upgrade, as CSV files, before a rollback replaces the database (V4.2 R4.3).

The older version cannot read these records, and the backup that is put back does not have them.
"""
from __future__ import annotations

import csv
import json
import logging
import shutil
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from app.utils import identity_store
from app.utils.csv_cells import safe_row

EXPORT_PREFIX = "rollback-export-"
README = "说明.txt"
MAX_SHEET_ROWS = 1_048_575  # what a spreadsheet can show below the header
_logger = logging.getLogger(__name__)

# file name, table, order, and (header, column). History comes first: it is by far the largest.
_HISTORY = ("检测历史", "check_history", "id", (
    ("名称", "target_name"), ("地址", "target_addr"), ("检测类型", "check_type"), ("状态", "status"), ("延迟(ms)", "latency"),
    ("错误信息", "error_msg"), ("检测时间", "check_time"), ("详情", "detail"), ("检查项标识", "check_id")))
_TABLES = (
    ("平台事件", "platform_events", "opened_at", (
        ("开始时间", "opened_at"), ("结束时间", "closed_at"), ("事件", "title"), ("明细", "detail_json"))),
    ("通知记录", "notification_log", "sent_at", (
        ("时间", "sent_at"), ("类别", "kind"), ("主题", "subject"), ("通道", "channel"), ("是否成功", "ok"), ("错误", "error"))),
    ("网页巡检", "inspection_items", "check_time", (
        ("巡检编号", "run_id"), ("名称", "target_name"), ("地址", "target_addr"), ("检测类型", "check_type"), ("状态", "status"),
        ("延迟(ms)", "latency"), ("错误信息", "error_msg"), ("详情", "detail"), ("检测时间", "check_time"), ("检测次数", "attempts"))),
    ("故障复盘", "incident_notes", "updated_at", (
        ("故障", "incident_id"), ("结论", "resolution"), ("更新时间", "updated_at"))),
    ("维护记录", "maintenance_spans", "start_utc", (
        ("目标", "target_key"), ("开始(UTC)", "start_utc"), ("结束(UTC)", "end_utc"))),
)


def export_since(root: Path, backup_db: Path, *, now: datetime | None = None) -> Path | None:
    """Write what the present database has and ``backup_db`` has not to a new folder in ``data``.

    None if there is nothing. Raises (``OSError``, ``sqlite3.Error``) if it cannot be written completely;
    then no folder is left. Nobody may have the database open, and its WAL must have been folded in.
    """
    database = Path(root) / "data" / "monitor.db"
    if not database.is_file():
        return None
    stamp = f"{now or datetime.now():%Y%m%d-%H%M%S}"
    folder = database.with_name(EXPORT_PREFIX + stamp)
    number = 2
    while folder.exists():
        folder, number = database.with_name(f"{EXPORT_PREFIX}{stamp}-{number}"), number + 1
    part = folder.with_name(folder.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    # Immutable: reading must not leave -wal or -shm files beside a database that is about to be replaced.
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        connection.execute("ATTACH ? AS old", (f"{Path(backup_db).resolve().as_uri()}?mode=ro&immutable=1",))
        part.mkdir()
        written: dict[str, int] = {}
        for name, table, order, columns in (_HISTORY, *_TABLES):
            if not _columns(connection, "main", table):
                continue
            query = _new_history(connection, columns) if table == "check_history" else _difference(connection, table, order, columns)
            count = _write(part / f"{name}.csv", [header for header, _column in columns], connection.execute(query))
            if count:
                written[name] = count
            else:
                (part / f"{name}.csv").unlink()
        if not written:
            return None
        period = _period(connection)
        ledger = _ledger(Path(root), connection, part)
        (part / README).write_text(_explain(written, period, ledger), encoding="utf-8-sig", newline="\r\n")
        part.replace(folder)
        return folder
    finally:
        connection.close()
        shutil.rmtree(part, ignore_errors=True)


def _columns(connection: sqlite3.Connection, schema: str, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA {schema}.table_info({table})")}


def _select(connection: sqlite3.Connection, schema: str, table: str, columns: Iterable[tuple[str, str]]) -> str:
    there = _columns(connection, schema, table)
    return f"SELECT {', '.join(column if column in there else 'NULL' for _header, column in columns)} FROM {schema}.{table}"


def _after(connection: sqlite3.Connection) -> int:
    """The id of the last row that is in the backup too."""
    last = connection.execute("SELECT MAX(id) FROM old.check_history").fetchone()[0] \
        if _columns(connection, "old", "check_history") else None
    if last is None:
        return -1
    row = "SELECT target_name, target_addr, check_type, check_time FROM {}.check_history WHERE id = ?"
    here, there = (connection.execute(row.format(schema), (last,)).fetchone() for schema in ("main", "old"))
    # Another row under that number: the backup is not of this database, and all rows count as new.
    return int(last) if here is None or here == there else -1


def _new_history(connection: sqlite3.Connection, columns: tuple[tuple[str, str], ...]) -> str:
    return f"{_select(connection, 'main', 'check_history', columns)} WHERE id > {_after(connection)} ORDER BY id"


def _difference(connection: sqlite3.Connection, table: str, order: str, columns: tuple[tuple[str, str], ...]) -> str:
    query = _select(connection, "main", table, columns)
    if _columns(connection, "old", table):
        query += f" EXCEPT {_select(connection, 'old', table, columns)}"
    position = [column for _header, column in columns].index(order) + 1
    return f"{query} ORDER BY {position}"


def _write(path: Path, headers: list[str], rows: Iterable[tuple[Any, ...]]) -> int:
    count = 0
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for row in rows:
            writer.writerow(safe_row(["" if value is None else value for value in row]))
            count += 1
    return count


def _period(connection: sqlite3.Connection) -> tuple[str, str] | None:
    first, last = connection.execute(
        f"SELECT MIN(check_time), MAX(check_time) FROM check_history WHERE id > {_after(connection)}").fetchone()
    return (str(first), str(last)) if first is not None else None


def _ledger(root: Path, connection: sqlite3.Connection, part: Path) -> bool:
    """The devices as they are now, with their ids and without passwords; targets.json is replaced as well."""
    from app.core.assets import export_asset_ledger_csv

    path = part / "设备台账.csv"
    try:
        targets = json.loads((root / "config" / "targets.json").read_text(encoding="utf-8"))
        assets = identity_store.assets(connection) if _columns(connection, "main", "assets") else []
        export_asset_ledger_csv(path, [target for target in targets if isinstance(target, dict)], assets=assets)
    except (ValueError, TypeError) as exc:  # a damaged file; one that cannot be written ends the export
        _logger.warning("无法导出设备台账：%s", exc)
        path.unlink(missing_ok=True)
        return False
    except FileNotFoundError:
        return False
    return True


def _explain(written: dict[str, int], period: tuple[str, str] | None, ledger: bool) -> str:
    lines = ["网哨回退前的数据导出", "",
             "恢复升级前的备份后，升级之后产生的记录不在旧版本的数据库里，旧版本也无法显示它们。", "这里保存的就是这部分记录。", ""]
    if period is not None:
        lines += [f"旧版本中看不到的时段：{period[0].replace('T', ' ')[:19]} 至 {period[1].replace('T', ' ')[:19]}", ""]
    lines += ["文件："]
    lines += [f"  {name}.csv    {count} 条" + ("（超过一张电子表格能显示的行数，请用数据库或文本工具打开）" if count > MAX_SHEET_ROWS else "")
              for name, count in written.items()]
    lines += ["  设备台账.csv    回退时的全部监控目标，不含密码和团体字；升级后新增或修改的目标需要在旧版本中重新填写"] if ledger else []
    lines += ["", "这些文件只供查阅，不能再导入网哨。不需要时可以删除整个文件夹。", ""]
    return "\n".join(lines)
