"""What was recorded since the upgrade, as CSV files, before a rollback replaces the database (V4.2 R4.3).

The older version cannot read these records, and the backup that is put back does not have them.
"""
from __future__ import annotations

import contextlib
import csv
import json
import logging
import re
import shutil
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from app.utils import identity_store
from app.utils.csv_cells import safe_row
from app.utils.fs_retry import fsync_directory, fsync_file

EXPORT_PREFIX = "rollback-export-"
README = "说明.txt"
MAX_SHEET_ROWS = 1_048_575  # what a spreadsheet can show below the header
_LOGIN = re.compile(r"://[^/?#\s]*@")  # up to the last @: a password may have some
# Web checks put http:// before an address without it; it also stands in keys (name|address|type) and names.
_BARE_LOGIN = re.compile(r"(^|[|(\s])[^/?#\s|(]*:[^/?#\s|]*@")
# Supplement redact_secrets for pasted headers, passwords and quoted or spaced assignments.
_SNMP_CREDENTIAL = re.compile(
    r"(?<![a-z0-9])(?:"
    r"bearer\s+"
    r"|(?:password|passwd|pwd|secret|community)\s*[:=]\s*"
    r"""|(?:key|token|sign)(?=\s|=["'\s])\s*=\s*"""
    r")"
    r"""(?:"[^"]*"|'[^']*'|\S+)""",
    re.IGNORECASE,
)
_WRITTEN = {"resolution"}  # the user's own words
_logger = logging.getLogger(__name__)

# file name, table, what identifies a row, order, and (header, column). History comes first: it is by far the largest.
_TABLES = (
    ("检测历史", "check_history", ("id",), "id", (
        ("名称", "target_name"), ("地址", "target_addr"), ("检测类型", "check_type"), ("状态", "status"), ("延迟(ms)", "latency"),
        ("错误信息", "error_msg"), ("检测时间", "check_time"), ("详情", "detail"), ("检查项标识", "check_id"))),
    ("平台事件", "platform_events", ("id",), "opened_at", (
        ("开始时间", "opened_at"), ("结束时间", "closed_at"), ("事件", "title"), ("明细", "detail_json"))),
    ("通知记录", "notification_log", ("id",), "sent_at", (
        ("时间", "sent_at"), ("类别", "kind"), ("主题", "subject"), ("通道", "channel"), ("是否成功", "ok"), ("错误", "error"))),
    ("网页巡检", "inspection_items", ("run_id", "target_key"), "check_time", (
        ("巡检编号", "run_id"), ("名称", "target_name"), ("地址", "target_addr"), ("检测类型", "check_type"), ("状态", "status"),
        ("延迟(ms)", "latency"), ("错误信息", "error_msg"), ("详情", "detail"), ("检测时间", "check_time"), ("检测次数", "attempts"))),
    ("故障复盘", "incident_notes", ("incident_id",), "updated_at", (
        ("故障", "incident_id"), ("结论", "resolution"), ("更新时间", "updated_at"))),
    ("维护记录", "maintenance_spans", ("target_key", "start_utc"), "start_utc", (
        ("目标", "target_key"), ("开始(UTC)", "start_utc"), ("结束(UTC)", "end_utc"))),
    # Only operational fields. Keep snapshots, raw device data, messages, notes and credential
    # or webhook digests out of both the export and the comparison with the backup.
    ("SNMP巡检计划", "snmp_inspection_plans", ("plan_id",), "created_at", (
        ("计划编号", "plan_id"), ("名称", "name"), ("启用", "enabled"), ("生效时间", "effective_from"),
        ("巡检时间", "schedule_times_json"), ("范围类型", "scope_type"), ("报告模式", "report_mode"),
        ("保留天数", "retention_days"), ("创建时间", "created_at"), ("更新时间", "updated_at"))),
    ("SNMP巡检批次", "snmp_inspection_runs", ("run_id",), "started_at", (
        ("巡检编号", "run_id"), ("计划编号", "plan_id"), ("计划名称", "plan_name"), ("触发方式", "trigger_kind"),
        ("计划日期", "plan_date"), ("时段", "slot_time"), ("开始时间", "started_at"), ("结束时间", "finished_at"),
        ("采集状态", "collection_status"), ("投递状态", "delivery_status"), ("报告模式", "report_mode"))),
    ("SNMP巡检明细", "snmp_inspection_items", ("run_id", "target_ref"), "started_at", (
        ("巡检编号", "run_id"), ("目标标识", "target_ref"), ("名称", "target_name"), ("设备角色", "device_role"),
        ("采集状态", "collection_status"), ("结论", "conclusion"), ("维护中", "in_maintenance"),
        ("开始时间", "started_at"), ("结束时间", "finished_at"), ("延迟(ms)", "latency_ms"),
        ("运行时间(百分之一秒)", "uptime_ticks"), ("错误类型", "error_kind"))),
    ("SNMP巡检投递", "snmp_inspection_deliveries", ("delivery_id",), "updated_at", (
        ("投递编号", "delivery_id"), ("巡检编号", "run_id"), ("发送批次", "send_batch_id"), ("补发", "is_resend"),
        ("通道", "channel"), ("分段序号", "segment_index"), ("总段数", "segment_total"), ("状态", "status"),
        ("尝试次数", "attempts"), ("发送时间", "sent_at"), ("更新时间", "updated_at"))),
    ("SNMP只读确认", "snmp_readonly_confirmations", ("target_ref",), "confirmed_at", (
        ("目标标识", "target_ref"), ("设备角色", "device_role"), ("确认时间", "confirmed_at"), ("确认人", "confirmed_by"))),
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
    remove_unfinished(root)
    # Immutable: reading must not leave -wal or -shm files beside a database that is about to be replaced.
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        connection.execute("ATTACH ? AS old", (f"{Path(backup_db).resolve().as_uri()}?mode=ro&immutable=1",))
        part.mkdir(mode=0o700)
        written: dict[str, int] = {}
        period: list[str] = []
        for name, table, keys, order, columns in _TABLES:
            if not _columns(connection, "main", table):
                continue
            # Closed also after an error: its traceback would keep the cursor, the cursor the
            # database file, and Windows then lets nobody replace that.
            with contextlib.closing(connection.execute(_new_rows(connection, table, keys, order, columns))) as rows:
                if table == "check_history":
                    rows = _noting(rows, [column for _header, column in columns].index("check_time"), period)
                elif table.startswith("snmp_"):
                    rows = _snmp_rows(rows)
                count = _write(part / f"{name}.csv", columns, rows)
            if count:
                written[name] = count
            else:
                (part / f"{name}.csv").unlink()
        if not written:
            return None
        ledger = _ledger(Path(root), connection, part)
        (part / README).write_text(_explain(written, period, ledger), encoding="utf-8-sig", newline="\r\n")
        for path in part.iterdir():  # soon it is the only copy
            fsync_file(path)
        fsync_directory(part)
        part.replace(folder)
        fsync_directory(folder.parent)
        return folder
    finally:
        connection.close()
        shutil.rmtree(part, ignore_errors=True)


def remove_unfinished(root: Path) -> None:
    """What an export left that was killed; the database was still in place then."""
    for part in (Path(root) / "data").glob(f"{EXPORT_PREFIX}*.part"):
        shutil.rmtree(part, ignore_errors=True)


def _columns(connection: sqlite3.Connection, schema: str, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA {schema}.table_info({table})")}


def _select(connection: sqlite3.Connection, schema: str, table: str, columns: Iterable[tuple[str, str]]) -> str:
    there = _columns(connection, schema, table)
    return f"SELECT {', '.join(column if column in there else 'NULL' for _header, column in columns)} FROM {schema}.{table}"


def _new_rows(connection: sqlite3.Connection, table: str, keys: tuple[str, ...], order: str,
              columns: tuple[tuple[str, str], ...]) -> str:
    """Rows that the backup does not have, or has otherwise. The number of a row alone says nothing: the
    backup may be from a time when the history went another way."""
    query = _select(connection, "main", table, columns)
    here, there = _columns(connection, "main", table), _columns(connection, "old", table)
    if set(keys) <= there:
        same = [f"was.{key} = main.{table}.{key}" for key in keys]
        same += [f"was.{column} IS main.{table}.{column}" for _header, column in columns if column in here & there]
        query += f" WHERE NOT EXISTS (SELECT 1 FROM old.{table} AS was WHERE {' AND '.join(same)})"
    return f"{query} ORDER BY {order}"


def _snmp_rows(rows: Iterable[tuple[Any, ...]]) -> Iterator[tuple[Any, ...]]:
    """Labels can contain pasted addresses and credentials even in the operational columns."""
    from app.core.snmp_inspection.readonly_guard import HIDDEN_ADDRESS, redact_ip_addresses
    from app.integrations.notifiers import redact_secrets

    def clean(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if "://" in value:
            return HIDDEN_ADDRESS
        value = _SNMP_CREDENTIAL.sub("<凭据已隐藏>", value)
        return redact_ip_addresses(redact_secrets(value))

    for row in rows:
        yield tuple(clean(value) for value in row)


def _write(path: Path, columns: tuple[tuple[str, str], ...], rows: Iterable[tuple[Any, ...]]) -> int:
    count = 0
    written = [column in _WRITTEN for _header, column in columns]
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow([header for header, _column in columns])
        for row in rows:
            writer.writerow(safe_row(["" if value is None else without_login(value, written=by_user)
                                      for value, by_user in zip(row, written, strict=True)]))
            count += 1
    return count


def without_login(value: Any, *, written: bool = False) -> Any:
    """An address may be http://name:password@host, and many texts hold one. ``written`` by the user:
    only what is surely an address is changed."""
    if isinstance(value, dict):
        return {without_login(key): without_login(item) for key, item in value.items()}
    if isinstance(value, list):
        return [without_login(item) for item in value]
    if not isinstance(value, str) or "@" not in value:
        return value
    if value[0] in "{[":
        try:
            return json.dumps(without_login(json.loads(value)), ensure_ascii=False)
        except (ValueError, RecursionError):  # just a text that looks like it
            pass
    value = _LOGIN.sub("://***@", value)
    return value if written else _BARE_LOGIN.sub(r"\1***@", value)


def _noting(rows: Iterable[tuple[Any, ...]], at: int, period: list[str]) -> Iterator[tuple[Any, ...]]:
    """Pass the rows on; ``period`` becomes the first and the last time in them."""
    for row in rows:
        moment = str(row[at])
        period[:] = [min(period[0], moment), max(period[1], moment)] if period else [moment, moment]
        yield row


def _ledger(root: Path, connection: sqlite3.Connection, part: Path) -> bool:
    """The devices as they are now, with their ids and without passwords; targets.json is replaced as well."""
    from app.core.assets import export_asset_ledger_csv

    path = part / "设备台账.csv"
    try:
        targets = json.loads((root / "config" / "targets.json").read_text(encoding="utf-8"))
        assets = identity_store.assets(connection) if _columns(connection, "main", "assets") else []
        export_asset_ledger_csv(path, [without_login(target) for target in targets if isinstance(target, dict)],
                                assets=[without_login(asset) for asset in assets])
    except (ValueError, TypeError) as exc:  # a damaged file; one that cannot be written ends the export
        _logger.warning("无法导出设备台账：%s", exc)
        path.unlink(missing_ok=True)
        return False
    except FileNotFoundError:
        return False
    return True


def _explain(written: dict[str, int], period: list[str], ledger: bool) -> str:
    lines = ["网哨回退前的数据导出", "",
             "恢复升级前的备份后，升级之后产生的记录不在旧版本的数据库里，旧版本也无法显示它们。", "这里保存的就是这部分记录。", ""]
    if period:
        lines += [f"旧版本中看不到的时段：{period[0].replace('T', ' ')[:19]} 至 {period[1].replace('T', ' ')[:19]}", ""]
    lines += ["文件："]
    lines += [f"  {name}.csv    {count} 条" + ("（超过一张电子表格能显示的行数，请用数据库或文本工具打开）" if count > MAX_SHEET_ROWS else "")
              for name, count in written.items()]
    lines += ["  设备台账.csv    回退时的全部监控目标，不含密码和团体字；升级后新增或修改的目标需要在旧版本中重新填写"] if ledger else []
    lines += ["", "这些文件只供查阅，不能再导入网哨。不需要时可以删除整个文件夹。", ""]
    return "\n".join(lines)
