"""SQLite storage for monitor history, daily inspections, and dashboard data."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from app.core.availability import CYCLES_PER_RESULT, Shares, local_spans, measure
from app.core.identity import Alias, Known, Plan, Triple, ranges_by_key
from app.core.result_kinds import KIND_LABELS, ensure_kind
from app.utils import identity_store
from app.utils.history_cleanup import BATCH_ROWS, PAUSE_SECONDS, Cleanup, Limits, pause
from app.version import APP_VERSION

_CLEANUP_STATUS = "history_cleanup"
WAL_KEEP_BYTES = 64 * 1024 * 1024  # what is left of a WAL that had to grow for a while
SCHEMA_VERSION = 5

# The SNMP inspection (schema v5). Foreign keys are off in this database and stay off, so nothing here
# relies on them: ``cleanup_snmp_inspections`` deletes the children of a run itself. A TEXT PRIMARY KEY
# may be NULL in SQLite unless it says NOT NULL, and one NULL run_id would hide every orphan.
_SNMP_INSPECTION_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS snmp_readonly_confirmations (
        target_ref TEXT NOT NULL PRIMARY KEY,
        target_key TEXT NOT NULL,
        device_role TEXT NOT NULL DEFAULT 'other',
        credential_fingerprint TEXT NOT NULL,
        approved_custom_profiles_json TEXT NOT NULL DEFAULT '{}',
        confirmed_at TEXT NOT NULL,
        confirmed_by TEXT NOT NULL DEFAULT '本地管理员',
        note TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snmp_inspection_plans (
        plan_id TEXT NOT NULL PRIMARY KEY,
        name TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 0,
        effective_from TEXT NOT NULL,
        schedule_times_json TEXT NOT NULL,
        scope_type TEXT NOT NULL,
        scope_refs_json TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        report_mode TEXT NOT NULL DEFAULT 'summary',
        max_segments_per_batch INTEGER NOT NULL DEFAULT 6,
        channels_json TEXT NOT NULL DEFAULT '[]',
        hide_address INTEGER NOT NULL DEFAULT 1,
        send_when_all_normal INTEGER NOT NULL DEFAULT 1,
        cutoff_minutes INTEGER NOT NULL DEFAULT 5,
        catchup_enabled INTEGER NOT NULL DEFAULT 1,
        catchup_window_minutes INTEGER NOT NULL DEFAULT 60,
        retention_days INTEGER NOT NULL DEFAULT 30,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snmp_inspection_runs (
        run_id TEXT NOT NULL PRIMARY KEY,
        plan_id TEXT NOT NULL,
        plan_name TEXT NOT NULL,
        trigger_kind TEXT NOT NULL,
        plan_date TEXT NOT NULL,
        slot_time TEXT NOT NULL DEFAULT '',
        scheduled_at TEXT,
        started_at TEXT NOT NULL,
        cutoff_at TEXT NOT NULL,
        finished_at TEXT,
        purge_after TEXT NOT NULL,
        crash_retry_count INTEGER NOT NULL DEFAULT 0,
        collection_status TEXT NOT NULL,
        delivery_status TEXT NOT NULL DEFAULT 'not_sent',
        skip_reason TEXT NOT NULL DEFAULT '',
        report_mode TEXT NOT NULL,
        hide_address INTEGER NOT NULL DEFAULT 1,
        send_on_complete INTEGER NOT NULL DEFAULT 1,
        summary_counts_json TEXT NOT NULL DEFAULT '{}',
        config_snapshot_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    # One run for each slot of a plan. A run that crashed, or was skipped during a pause, gives its slot back.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_snmp_runs_claim
    ON snmp_inspection_runs(plan_id, plan_date, slot_time)
    WHERE trigger_kind IN ('scheduled', 'catchup')
        AND slot_time <> ''
        AND collection_status NOT IN ('aborted_crash', 'skipped_paused')
    """,
    "CREATE INDEX IF NOT EXISTS idx_snmp_runs_plan_time ON snmp_inspection_runs(plan_id, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_snmp_runs_purge ON snmp_inspection_runs(purge_after)",
    """
    CREATE TABLE IF NOT EXISTS snmp_inspection_items (
        run_id TEXT NOT NULL,
        target_ref TEXT NOT NULL,
        asset_id TEXT NOT NULL DEFAULT '',
        target_key TEXT NOT NULL,
        target_name TEXT NOT NULL,
        display_name TEXT NOT NULL,
        target_group TEXT NOT NULL DEFAULT '默认',
        target_addr TEXT NOT NULL,
        device_role TEXT NOT NULL DEFAULT 'other',
        collection_status TEXT NOT NULL,
        conclusion TEXT NOT NULL DEFAULT '',
        tags_json TEXT NOT NULL DEFAULT '[]',
        in_maintenance INTEGER NOT NULL DEFAULT 0,
        started_at TEXT,
        finished_at TEXT,
        latency_ms REAL,
        uptime_ticks INTEGER,
        error_kind TEXT NOT NULL DEFAULT '',
        error_msg TEXT NOT NULL DEFAULT '',
        metrics_json TEXT NOT NULL DEFAULT '{}',
        diff_json TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (run_id, target_ref)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snmp_inspection_reports (
        run_id TEXT NOT NULL,
        report_mode TEXT NOT NULL,
        channel TEXT NOT NULL,
        segment_index INTEGER NOT NULL,
        segment_total INTEGER NOT NULL,
        title TEXT NOT NULL,
        content_markdown TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (run_id, report_mode, channel, segment_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snmp_inspection_deliveries (
        delivery_id TEXT NOT NULL PRIMARY KEY,
        send_batch_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        is_resend INTEGER NOT NULL DEFAULT 0,
        channel TEXT NOT NULL,
        webhook_hash TEXT NOT NULL DEFAULT '',
        report_mode TEXT NOT NULL,
        segment_index INTEGER NOT NULL,
        segment_total INTEGER NOT NULL,
        status TEXT NOT NULL,
        retryable INTEGER NOT NULL DEFAULT 1,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        last_error TEXT NOT NULL DEFAULT '',
        expires_at TEXT NOT NULL,
        next_retry_at TEXT,
        sent_at TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_snmp_deliveries_seg
    ON snmp_inspection_deliveries(send_batch_id, channel, segment_index)
    """,
    "CREATE INDEX IF NOT EXISTS idx_snmp_deliveries_run ON snmp_inspection_deliveries(run_id, channel, segment_index)",
    "CREATE INDEX IF NOT EXISTS idx_snmp_deliveries_retry ON snmp_inspection_deliveries(status, next_retry_at)",
)
# The *_json columns that hold a list; the others hold an object.
_SNMP_JSON_LISTS = {
    ("snmp_inspection_plans", "schedule_times_json"), ("snmp_inspection_plans", "scope_refs_json"),
    ("snmp_inspection_plans", "metrics_json"), ("snmp_inspection_plans", "channels_json"),
    ("snmp_inspection_items", "tags_json"),
}
_SNMP_RUN_CHILDREN = ("snmp_inspection_deliveries", "snmp_inspection_reports", "snmp_inspection_items")
_SNMP_PURGEABLE = """purge_after < ? AND collection_status <> 'running' AND NOT EXISTS (
    SELECT 1 FROM snmp_inspection_deliveries d WHERE d.run_id = r.run_id AND d.status IN ('pending', 'sending'))"""


def schema_state() -> dict[str, str]:
    """The app_state rows apply_schema upserts on every run."""
    return {"schema_version": str(SCHEMA_VERSION), "last_app_version": APP_VERSION}


# app_state key: a random id that says which database this is, whatever its rows are. A new database
# gets one when it is created; an upgrade gives the database it produces a new one and records it.
DATABASE_IDENTITY_KEY = "database_identity"


def new_database_identity() -> str:
    return uuid.uuid4().hex


def _decode_metrics(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def apply_schema(connection: sqlite3.Connection) -> None:
    """Create or upgrade every table in place; safe to run repeatedly.

    Ends by stamping ``user_version`` with SCHEMA_VERSION (never lowering it) and
    recording the running app version in ``app_state.last_app_version``.
    """
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS check_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_name TEXT NOT NULL,
            target_addr TEXT NOT NULL,
            check_type TEXT NOT NULL,
            status TEXT NOT NULL,
            latency REAL,
            error_msg TEXT,
            check_time TEXT NOT NULL
        )
        """
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_history_time ON check_history(check_time)")
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_history_target_latest
        ON check_history(target_name, target_addr, check_type, id DESC)
        """
    )
    # The monitor wall aggregates at most 24 hours for configured
    # targets.  This index keeps that bounded read responsive even
    # when the local history has grown over several weeks.
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_history_target_time
        ON check_history(target_name, target_addr, check_type, check_time)
        """
    )
    # Non-destructive migration: older databases predate the SNMP
    # detail column, so retain their history and add it in place.
    columns = {row[1] for row in connection.execute("PRAGMA table_info(check_history)")}
    if "detail" not in columns:
        connection.execute("ALTER TABLE check_history ADD COLUMN detail TEXT")
    if "metrics_json" not in columns:
        connection.execute("ALTER TABLE check_history ADD COLUMN metrics_json TEXT")
    if "check_id" not in columns:
        connection.execute("ALTER TABLE check_history ADD COLUMN check_id TEXT")  # see app.core.identity
    if "check_interval" not in columns:
        # How long a result may stand for: with the interval of its own time, not with today's.
        connection.execute("ALTER TABLE check_history ADD COLUMN check_interval INTEGER")
    if "error_kind" not in columns:
        connection.execute("ALTER TABLE check_history ADD COLUMN error_kind TEXT")

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS inspection_runs (
            run_id TEXT PRIMARY KEY,
            inspection_type TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            target_count INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS inspection_items (
            run_id TEXT NOT NULL,
            target_key TEXT NOT NULL,
            target_name TEXT NOT NULL,
            target_addr TEXT NOT NULL,
            check_type TEXT NOT NULL,
            status TEXT NOT NULL,
            latency REAL,
            error_msg TEXT,
            detail TEXT,
            check_time TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (run_id, target_key),
            FOREIGN KEY (run_id) REFERENCES inspection_runs(run_id)
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_inspection_started ON inspection_runs(inspection_type, started_at DESC)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_inspection_items_status ON inspection_items(run_id, status)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_states (
            target_key TEXT PRIMARY KEY,
            failures INTEGER NOT NULL,
            alerted INTEGER NOT NULL,
            last_alert TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    # Small durable key-value bag for cross-restart flags such as
    # "the daily report for YYYY-MM-DD was already sent".
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS incident_notes (
            incident_id TEXT PRIMARY KEY,
            resolution TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS platform_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_key TEXT NOT NULL,
            title TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '[]',
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            open_notified INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # Development databases created before the column existed (SCHEMA_VERSION 4 is unreleased).
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(platform_events)")}
    if "open_notified" not in columns:
        connection.execute("ALTER TABLE platform_events ADD COLUMN open_notified INTEGER NOT NULL DEFAULT 0")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_platform_events_open ON platform_events(rule_key, closed_at)"
    )
    # When each target was in maintenance: the union of its windows, as it really was (UTC). ``running``
    # is 1 until the end has been dealt with, so that an end while the program was off is noticed.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS maintenance_spans (
            target_key TEXT NOT NULL,
            start_utc TEXT NOT NULL,
            end_utc TEXT NOT NULL,
            running INTEGER NOT NULL,
            PRIMARY KEY (target_key, start_utc)
        )
        """
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_maintenance_spans_end ON maintenance_spans(end_utc)")
    # A maintenance that is over, but whose target has not shown yet that it works again (UTC).
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS maintenance_follow_ups (
            target_key TEXT PRIMARY KEY,
            ended_utc TEXT NOT NULL,
            due_utc TEXT NOT NULL
        )
        """
    )
    # One row for each message and channel (local time, like check_history).
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            subject TEXT NOT NULL,
            channel TEXT NOT NULL,
            ok INTEGER NOT NULL,
            error TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_notification_log_time ON notification_log(sent_at)")
    identity_store.create_tables(connection)
    for statement in _SNMP_INSPECTION_SCHEMA:
        connection.execute(" ".join(statement.split()))  # SQLite keeps the text as it is
    now = datetime.now().isoformat(timespec="seconds")
    connection.executemany(
        """INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
        [(key, value, now) for key, value in schema_state().items()],
    )
    connection.execute("INSERT OR IGNORE INTO app_state (key, value, updated_at) VALUES (?, ?, ?)",
                       (DATABASE_IDENTITY_KEY, new_database_identity(), now))
    current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if current_version < SCHEMA_VERSION:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    connection.commit()


def _snmp_values(connection: sqlite3.Connection, table: str, row: dict[str, Any], *, fixed: tuple[str, ...] = ()) -> dict[str, Any]:
    """``row`` as it is stored: ``*_json`` columns as text. A column the table does not have, or one of
    ``fixed``, is an error and not dropped in silence."""
    known = {str(column[1]) for column in connection.execute(f"PRAGMA table_info({table})")} - set(fixed)
    if unknown := sorted(set(row) - known):
        raise ValueError(f"{table} 不能写入字段：{', '.join(unknown)}")
    values = dict(row)
    for name, value in row.items():
        if name.endswith("_json"):
            if isinstance(value, str):
                json.loads(value)  # already encoded; ValueError if it is not
            else:
                values[name] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return values


def _snmp_insert(connection: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    values = _snmp_values(connection, table, row)
    connection.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))


def _snmp_update(connection: sqlite3.Connection, table: str, key: str, value: str, patch: dict[str, Any]) -> bool:
    """Whether the row is there."""
    values = _snmp_values(connection, table, patch, fixed=(key,))
    sets = ", ".join(f"{name} = ?" for name in values) or f"{key} = {key}"
    return connection.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?", (*values.values(), value)).rowcount == 1


def _snmp_upsert(connection: sqlite3.Connection, table: str, key: str, row: dict[str, Any], *, keep: tuple[str, ...] = ()) -> None:
    """Columns that ``row`` leaves out, and those of ``keep``, stay as they are in a row that exists."""
    values = _snmp_values(connection, table, row)
    sets = ", ".join(f"{name} = excluded.{name}" for name in values if name != key and name not in keep)
    connection.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))}) "
        f"ON CONFLICT({key}) DO UPDATE SET {sets}", tuple(values.values()))


def _snmp_select(connection: sqlite3.Connection, table: str, rest: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Rows with their ``*_json`` columns decoded; what is damaged reads as empty."""
    cursor = connection.execute(f"SELECT {table}.* FROM {table} {rest}", params)
    names = [column[0] for column in cursor.description]
    rows = [dict(zip(names, values, strict=True)) for values in cursor]
    for row in rows:
        for name in names:
            if name.endswith("_json"):
                kind: type = list if (table, name) in _SNMP_JSON_LISTS else dict
                try:
                    value = json.loads(row[name])
                except (TypeError, ValueError):
                    value = None
                row[name] = value if isinstance(value, kind) else kind()
    return rows


def cleanup_snmp_inspections(
    connection: sqlite3.Connection, now_iso: str, *, batch_limit: int = 200,
    stop: Callable[[], bool] | None = None, turn: AbstractContextManager[Any] | None = None,
) -> int:
    """Delete the SNMP inspections whose ``purge_after`` is over; returns how many runs.

    In short transactions, each complete in itself and each within ``turn``, like ``history_cleanup.Cleanup``.
    A run that is still running, or still has something to send, stays. ``connection`` must not be
    inside a transaction.
    """
    turn = turn if turn is not None else nullcontext()
    stopped = stop if stop is not None else lambda: False
    limit, removed = max(1, int(batch_limit)), 0
    find = f"""SELECT run_id, (SELECT COUNT(*) FROM snmp_inspection_items i WHERE i.run_id = r.run_id)
        FROM snmp_inspection_runs r WHERE {_SNMP_PURGEABLE} ORDER BY purge_after LIMIT ?"""
    while not stopped():
        if not connection.execute(find, (now_iso, 1)).fetchall():
            break
        with turn:
            connection.execute("BEGIN IMMEDIATE")
            begin = time.monotonic()
            with connection:
                # Asked again in here: someone may have resent an old report in the meantime.
                batch: list[tuple[str]] = []
                rows = 0
                for run_id, items in connection.execute(find, (now_iso, limit)).fetchall():
                    batch.append((run_id,))
                    rows += 1 + items
                    if rows >= BATCH_ROWS:
                        break
                for table in (*_SNMP_RUN_CHILDREN, "snmp_inspection_runs"):
                    connection.executemany(f"DELETE FROM {table} WHERE run_id = ?", batch)
            seconds = time.monotonic() - begin
        removed += len(batch)
        pause(max(PAUSE_SECONDS, seconds))  # whoever waits for the database gets it now
    orphan = "run_id NOT IN (SELECT run_id FROM snmp_inspection_runs)"
    if not stopped() and any(connection.execute(f"SELECT 1 FROM {table} WHERE {orphan} LIMIT 1").fetchone()
                             for table in _SNMP_RUN_CHILDREN):
        with turn:
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                for table in _SNMP_RUN_CHILDREN:
                    connection.execute(f"DELETE FROM {table} WHERE {orphan}")
    return removed


class _Turn:
    def __init__(self, lock: threading.Lock) -> None:
        self._lock, self._held = lock, False

    def __enter__(self) -> None:
        self._held = self._lock.acquire(timeout=5.0)

    def __exit__(self, *_error: object) -> None:
        if self._held:
            self._held = False
            self._lock.release()


class MonitorDatabase:
    """Small repository around the application's SQLite history database.

    Each operation owns a short-lived SQLite connection. This keeps the web
    servers and worker threads isolated while WAL mode and a busy timeout make brief
    concurrent reads/writes much less likely to fail on Windows.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Hourly aggregates of already-finished hours never change (results
        # are stamped with their completion time), so the dashboard only
        # re-aggregates the current hour on each refresh. See _hourly_rows.
        self._known_aliases: dict[str, list[Alias]] | None = None
        self._identity_changes = 0
        self._identity_lock = threading.Lock()
        self._held: sqlite3.Connection | None = None
        self._turn = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._cleanup_status: dict[str, Any] | None = None
        self._hourly_cache_lock = threading.Lock()
        self._hourly_cache_targets: frozenset[tuple[Any, ...]] | None = None
        self._hourly_cache_max_id = 0
        self._hourly_cache: dict[str, list[tuple[Any, ...]]] = {}
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5.0)
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute(f"PRAGMA journal_size_limit = {WAL_KEEP_BYTES}")
        if self._cleanup_lock.locked():  # the cleanup looks after the WAL; this is only in case it cannot
            connection.execute("PRAGMA wal_autocheckpoint = 20000")
        return connection

    def _write_turn(self) -> _Turn:
        """For the frequent writers of this program: one after the other, and without losing time
        between them. Only a help; SQLite's own lock is what counts."""
        return _Turn(self._turn)

    def hold_open(self) -> None:
        """Keep one idle connection, so that SQLite leaves its -wal and -shm files in place: on a full
        disk it could not create them again, and then not even reading works (V4.2 R5.2)."""
        if self._held is None:
            self._held = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
            self._held.execute("SELECT COUNT(*) FROM app_state").fetchall()

    def release(self) -> None:
        held, self._held = self._held, None
        if held is not None:
            held.close()

    def get_schema_version(self) -> int:
        """Return the current SQLite PRAGMA user_version integer."""
        connection = self._connect()
        try:
            row = connection.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else 0
        finally:
            connection.close()

    def initialize(self) -> None:
        connection = self._connect()
        try:
            has_tables = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if has_tables and current_version < SCHEMA_VERSION:
                # Imported here: upgrade_guard imports SCHEMA_VERSION from this module.
                from app.utils.upgrade_guard import UpgradeBlocked

                raise UpgradeBlocked(
                    "数据库需要升级，但未经过升级前检查",
                    "请通过网哨主程序启动以完成带备份的升级。",
                )
            connection.execute("PRAGMA journal_mode = WAL")
            apply_schema(connection)
        finally:
            connection.close()

    @staticmethod
    def target_key(target: dict[str, Any]) -> str:
        """Return the stable identity shared by the monitor and inspection data."""
        return f"{target['name']}|{target['address']}|{target['check_type']}"

    @staticmethod
    def _timestamp(value: datetime | str | None = None) -> str:
        if value is None:
            return datetime.now().isoformat(timespec="seconds")
        if isinstance(value, datetime):
            return value.isoformat(timespec="seconds")
        return value

    def open_platform_event(
        self, event: Any, opened_at: str, *, notified: bool = False, detail: dict[str, Any] | None = None,
        merges: Any = (),
    ) -> int:
        """Record a newly opened platform event (an ``app.core.platform_events.PlatformEvent``).

        ``merges`` are keyword sets for ``close_platform_event``: the events this one takes
        over, closed in the same transaction. ``detail`` is stored next to the check names.
        """
        connection = self._connect()
        try:
            for close in merges:
                self._close_platform_event(connection, **close)
            cursor = connection.execute(
                "INSERT INTO platform_events (rule_key, title, detail_json, opened_at, open_notified) "
                "VALUES (?, ?, ?, ?, ?)",
                (event.rule_key, event.title, self._event_detail(event.affected, detail), opened_at, int(notified)),
            )
            connection.commit()
            return int(cursor.lastrowid or 0)
        finally:
            connection.close()

    @staticmethod
    def _event_detail(affected: Any, detail: dict[str, Any] | None) -> str:
        """The plain list of names, or ``{"affected": [...], ...}`` when there is more to keep."""
        names = list(affected or ())
        extra = {key: value for key, value in (detail or {}).items() if value}
        return json.dumps({"affected": names, **extra} if extra else names, ensure_ascii=False)

    def update_platform_event(self, row_id: int, *, title: str, affected: Any, detail: dict[str, Any]) -> None:
        """Checks have joined an open event."""
        connection = self._connect()
        try:
            connection.execute(
                "UPDATE platform_events SET title = ?, detail_json = ? WHERE id = ? AND closed_at IS NULL",
                (title, self._event_detail(affected, detail), int(row_id)),
            )
            connection.commit()
        finally:
            connection.close()

    def mark_platform_event_notified(self, row_id: int) -> None:
        """Record that the open notification of this event row reached the operator."""
        connection = self._connect()
        try:
            connection.execute("UPDATE platform_events SET open_notified = 1 WHERE id = ?", (int(row_id),))
            connection.commit()
        finally:
            connection.close()

    def undelivered_platform_recoveries(self, since: str, limit: int = 200) -> list[dict[str, Any]]:
        """Closed events whose recovery still has to be sent, newest first: closed after ``since``.
        Same fields as ``list_platform_events(open_only=True)``."""
        return self._platform_event_rows(
            "WHERE closed_at >= ? AND detail_json LIKE '%\"recovery_pending\": true%'", (since,), limit, with_state=True)

    def update_platform_recovery(self, row_id: int, *, title: str, affected: Any, detail: dict[str, Any]) -> None:
        """The waiting recovery of a closed event is about fewer checks now; not once it is settled."""
        connection = self._connect()
        try:
            connection.execute(
                """UPDATE platform_events SET title = ?, detail_json = ?
                WHERE id = ? AND detail_json LIKE '%"recovery_pending": true%'""",
                (title, self._event_detail(affected, detail), int(row_id)),
            )
            connection.commit()
        finally:
            connection.close()

    def settle_platform_recovery(self, row_id: int) -> None:
        """The recovery of this event was delivered or is no longer worth sending."""
        connection = self._connect()
        try:
            row = connection.execute("SELECT detail_json FROM platform_events WHERE id = ?", (int(row_id),)).fetchone()
            detail = json.loads(row[0]) if row else None
            if isinstance(detail, dict) and detail.pop("recovery_pending", None):
                connection.execute("UPDATE platform_events SET detail_json = ? WHERE id = ?",
                                   (json.dumps(detail, ensure_ascii=False), int(row_id)))
                connection.commit()
        finally:
            connection.close()

    def close_platform_event(
        self, rule_key: str, closed_at: str, *, title: str | None = None, affected: Any = None,
        row_id: int | None = None, note: str | None = None, detail: dict[str, Any] | None = None,
    ) -> None:
        """Close the event row ``row_id`` (else the open row(s) of rule_key), optionally recording
        the final title, affected checks, a note and what else to keep in detail_json."""
        connection = self._connect()
        try:
            self._close_platform_event(connection, rule_key=rule_key, closed_at=closed_at, title=title,
                                       affected=affected, row_id=row_id, note=note, detail=detail)
            connection.commit()
        finally:
            connection.close()

    def _close_platform_event(
        self, connection: sqlite3.Connection, *, rule_key: str, closed_at: str, title: str | None = None,
        affected: Any = None, row_id: int | None = None, note: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        sets, params = ["closed_at = ?"], [closed_at]
        if title is not None:
            sets.append("title = ?")
            params.append(title)
        if affected is not None or note is not None or detail:
            sets.append("detail_json = ?")
            params.append(self._event_detail(affected, {**(detail or {}), "note": note}))
        where, key = ("id = ?", int(row_id)) if row_id is not None else ("rule_key = ?", rule_key)
        connection.execute(
            f"UPDATE platform_events SET {', '.join(sets)} WHERE {where} AND closed_at IS NULL", (*params, key))

    def last_success_time(self, now: datetime | None = None, days: int = 7) -> str | None:
        """Newest check that reached its target (ok, or a clean timeout/refused); None if none in ``days``.

        Bounded by check_time so SQLite walks idx_history_time backwards instead of scanning ~all rows.
        """
        since = ((now or datetime.now()) - timedelta(days=days)).isoformat(timespec="seconds")
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT check_time FROM check_history WHERE check_time >= ? "
                "AND (error_kind IS NULL OR error_kind IN ('ok','timeout','refused')) "
                "ORDER BY check_time DESC LIMIT 1", (since,),
            ).fetchone()
        finally:
            connection.close()
        return str(row[0]) if row else None

    def list_platform_events(
        self, *, open_only: bool = False, closed_only: bool = False, limit: int = 50, without_prefix: str = "",
    ) -> list[dict[str, Any]]:
        """Newest first; ``affected`` is the list of check names stored with the event.
        With ``open_only`` each row also has ``state``: what else was stored for a restart.
        ``without_prefix``: leave out the events whose rule key begins with it; they do not count for ``limit``."""
        conditions = ["closed_at IS NULL"] if open_only else ["closed_at IS NOT NULL"] if closed_only else []
        if without_prefix:
            conditions.append("substr(rule_key, 1, length(?)) <> ?")  # LIKE would take "_" for any character
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return self._platform_event_rows(where, (without_prefix,) * 2 if without_prefix else (), limit, with_state=open_only)

    def _platform_event_rows(
        self, where: str, params: tuple[Any, ...], limit: int, *, with_state: bool,
    ) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                f"SELECT id, rule_key, title, detail_json, opened_at, closed_at, open_notified FROM platform_events {where} "
                "ORDER BY id DESC LIMIT ?",
                (*params, max(1, int(limit))),
            ).fetchall()
        finally:
            connection.close()
        events = []
        for row_id, rule_key, title, detail_json, opened_at, closed_at, open_notified in rows:
            try:
                detail = json.loads(detail_json or "[]")
            except ValueError:
                detail = []
            extra = detail if isinstance(detail, dict) else {}  # a plain list holds the names only
            affected = extra.get("affected") if isinstance(detail, dict) else detail
            merged = extra.get("merged_from")
            events.append({
                "id": int(row_id), "rule_key": str(rule_key), "title": str(title),
                "affected": [str(name) for name in affected] if isinstance(affected, list) else [],
                "opened_at": opened_at, "closed_at": closed_at, "open_notified": bool(open_notified),
                "note": str(extra["note"]) if extra.get("note") is not None else None,
                "merged_from": [str(rule) for rule in merged] if isinstance(merged, list) else [],
                **({"state": extra} if with_state else {}),
            })
        return events

    def load_alert_states(self) -> dict[str, dict[str, Any]]:
        """Load the durable portion of alert state after an application restart."""
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT target_key, failures, alerted, last_alert FROM alert_states"
            ).fetchall()
            return {
                str(row[0]): {"failures": int(row[1]), "alerted": bool(row[2]), "last_alert": row[3]}
                for row in rows
            }
        finally:
            connection.close()

    def save_alert_state(self, target_key: str, state: dict[str, Any]) -> None:
        """Persist only durable alert values; in-flight webhook flags stay memory-only."""
        last_alert = state.get("last_alert")
        if isinstance(last_alert, datetime):
            last_alert = last_alert.isoformat(timespec="seconds")
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO alert_states (target_key, failures, alerted, last_alert, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(target_key) DO UPDATE SET
                    failures = excluded.failures,
                    alerted = excluded.alerted,
                    last_alert = excluded.last_alert,
                    updated_at = excluded.updated_at""",
                (
                    target_key, max(0, int(state.get("failures", 0))), int(bool(state.get("alerted", False))),
                    last_alert, self._timestamp(),
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def load_app_state(self) -> dict[str, str]:
        """Return the whole key-value bag used for cross-restart flags."""
        connection = self._connect()
        try:
            rows = connection.execute("SELECT key, value FROM app_state").fetchall()
            return {str(row[0]): str(row[1]) for row in rows}
        finally:
            connection.close()

    def save_app_state(self, key: str, value: str) -> None:
        """Upsert one cross-restart flag."""
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO app_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at""",
                (key, value, self._timestamp()),
            )
            connection.commit()
        finally:
            connection.close()

    def load_identity(self) -> Known:
        with closing(self._connect()) as connection:
            return identity_store.load(connection)

    def _aliases(self) -> dict[str, list[Alias]]:
        """The keys each check has had; only ``apply_identity`` changes them."""
        known, change = self._known_aliases, self._identity_changes
        if known is None:
            known = {}
            for alias in self.load_identity().aliases:
                known.setdefault(alias.check_id, []).append(alias)
            with self._identity_lock:
                if change == self._identity_changes:  # or else they may have been read before the change
                    self._known_aliases = known
        return known

    def last_seen(self, triple: Triple) -> str | None:
        """When a result under this key was last stored."""
        with closing(self._connect()) as connection:
            return identity_store.last_seen(connection, triple)

    def keys_now(self) -> dict[str | None, str]:
        """The key of every check, by its id; the last one for a check that is gone."""
        return {check: "|".join(aliases[-1].triple) for check, aliases in self._aliases().items()}

    def apply_identity(self, plan: Plan) -> None:
        """Store who is who, and let what is kept by key follow the targets with a new one; all or nothing."""
        with self.identity_change(plan):
            pass

    @contextmanager
    def identity_change(self, plan: Plan) -> Iterator[None]:
        """``apply_identity``, but it counts only if the block does not fail. Others wait with their
        writes meanwhile, so nothing in it may wait for them."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            identity_store.apply(connection, plan)
            yield
        with self._identity_lock:
            self._identity_changes += 1
            self._known_aliases = None

    def list_assets(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            return identity_store.assets(connection)

    def save_maintenance(
        self, spans: list[tuple[str, str, str, bool]], follow_ups: list[tuple[str, str, str]], done: list[str],
    ) -> None:
        """Store changes of maintenance state in one transaction.

        ``spans``: (target key, start, end, running), found again by key and start. ``follow_ups``:
        (target key, ended, due), one for each target. ``done``: the keys whose follow-up is settled.
        """
        connection = self._connect()
        try:
            connection.executemany(
                """INSERT INTO maintenance_spans (target_key, start_utc, end_utc, running) VALUES (?, ?, ?, ?)
                ON CONFLICT(target_key, start_utc) DO UPDATE SET end_utc = excluded.end_utc, running = excluded.running""",
                [(key, start, end, int(running)) for key, start, end, running in spans],
            )
            connection.executemany("DELETE FROM maintenance_follow_ups WHERE target_key = ?", [(key,) for key in done])
            connection.executemany(
                """INSERT INTO maintenance_follow_ups (target_key, ended_utc, due_utc) VALUES (?, ?, ?)
                ON CONFLICT(target_key) DO UPDATE SET ended_utc = excluded.ended_utc, due_utc = excluded.due_utc""",
                follow_ups,
            )
            connection.commit()
        finally:
            connection.close()

    def load_running_maintenance(self) -> dict[str, tuple[str, str]]:
        """The (start, planned end) of the maintenance whose end has not been dealt with, by target key."""
        connection = self._connect()
        try:
            return {str(key): (str(start), str(end)) for key, start, end in connection.execute(
                "SELECT target_key, start_utc, end_utc FROM maintenance_spans WHERE running = 1 ORDER BY start_utc")}
        finally:
            connection.close()

    def load_maintenance_follow_ups(self) -> dict[str, tuple[str, str]]:
        """(ended, due) by target key."""
        connection = self._connect()
        try:
            return {str(key): (str(ended), str(due)) for key, ended, due in connection.execute(
                "SELECT target_key, ended_utc, due_utc FROM maintenance_follow_ups")}
        finally:
            connection.close()

    def load_maintenance_spans(self, start_utc: str, end_utc: str) -> dict[str, list[tuple[str, str]]]:
        """The spans that overlap a period, by target key and in order."""
        connection = self._connect()
        try:
            spans: dict[str, list[tuple[str, str]]] = {}
            for key, start, end in connection.execute(
                    "SELECT target_key, start_utc, end_utc FROM maintenance_spans "
                    "WHERE end_utc > ? AND start_utc < ? ORDER BY start_utc", (start_utc, end_utc)):
                spans.setdefault(str(key), []).append((str(start), str(end)))
            return spans
        finally:
            connection.close()

    _NOTIFICATION_FIELDS = ("sent_at", "kind", "subject", "channel", "ok", "error")

    def add_notifications(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        connection = self._connect()
        try:
            connection.executemany(
                "INSERT INTO notification_log (sent_at, kind, subject, channel, ok, error) VALUES (?, ?, ?, ?, ?, ?)",
                [tuple(row[field] for field in self._NOTIFICATION_FIELDS) for row in rows])
            connection.commit()
        finally:
            connection.close()

    def list_notifications(self, limit: int = 100, *, failed_only: bool = False) -> list[dict[str, Any]]:
        """The newest first."""
        connection = self._connect()
        try:
            rows = connection.execute(
                f"SELECT id, sent_at, kind, subject, channel, ok, error FROM notification_log "
                f"{'WHERE ok = 0' if failed_only else ''} ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        finally:
            connection.close()
        return [{"id": row[0], **dict(zip(self._NOTIFICATION_FIELDS, row[1:], strict=True)), "ok": bool(row[5])} for row in rows]

    def notification_channels(self) -> list[dict[str, Any]]:
        """For each channel: when it last worked and last failed, and whether the last message failed."""
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT channel, MAX(CASE WHEN ok = 1 THEN sent_at END), MAX(CASE WHEN ok = 0 THEN sent_at END), "
                "MAX(CASE WHEN ok = 1 THEN id ELSE 0 END) < MAX(CASE WHEN ok = 0 THEN id ELSE 0 END) "
                "FROM notification_log GROUP BY channel ORDER BY channel").fetchall()
        finally:
            connection.close()
        return [{"channel": row[0], "last_ok": row[1], "last_failed": row[2], "failing": bool(row[3])} for row in rows]

    def notification_failures(self, hours: int = 24) -> tuple[int, dict[str, Any] | None]:
        """How many deliveries failed within the last hours, and the newest of them."""
        since = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
        connection = self._connect()
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM notification_log WHERE ok = 0 AND sent_at >= ?", (since,)).fetchone()[0]
        finally:
            connection.close()
        return int(count), self.list_notifications(1, failed_only=True)[0] if count else None

    # --- SNMP inspection -------------------------------------------------------------------------------

    @contextmanager
    def _snmp_write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction in this program's turn."""
        with closing(self._connect()) as connection, self._write_turn():
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection

    def upsert_readonly_confirmation(self, row: dict[str, Any]) -> None:
        with self._snmp_write() as connection:
            _snmp_upsert(connection, "snmp_readonly_confirmations", "target_ref", row)

    def delete_readonly_confirmations(self, target_refs: list[str]) -> int:
        with self._snmp_write() as connection:
            return sum(connection.execute("DELETE FROM snmp_readonly_confirmations WHERE target_ref = ?", (ref,)).rowcount
                       for ref in target_refs)

    def list_readonly_confirmations(self) -> dict[str, dict[str, Any]]:
        """By ``target_ref``."""
        with closing(self._connect()) as connection:
            return {row["target_ref"]: row for row in _snmp_select(connection, "snmp_readonly_confirmations")}

    def save_snmp_plan(self, plan: dict[str, Any]) -> None:
        """Create or change a plan. Of one that exists, ``created_at`` and what ``plan`` leaves out stay."""
        with self._snmp_write() as connection:
            _snmp_upsert(connection, "snmp_inspection_plans", "plan_id", plan, keep=("created_at",))

    def get_snmp_plan(self, plan_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            return next(iter(_snmp_select(connection, "snmp_inspection_plans", "WHERE plan_id = ?", (plan_id,))), None)

    def list_snmp_plans(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            return _snmp_select(connection, "snmp_inspection_plans", "ORDER BY created_at, plan_id")

    def delete_snmp_plan(self, plan_id: str) -> bool:
        """Its runs stay until their own ``purge_after``."""
        with self._snmp_write() as connection:
            return connection.execute("DELETE FROM snmp_inspection_plans WHERE plan_id = ?", (plan_id,)).rowcount == 1

    def claim_snmp_run(self, run: dict[str, Any]) -> bool:
        """Store a new run; False if its slot already has one. Anything else that is wrong with the row
        raises, which an INSERT OR IGNORE would have hidden as a slot that is taken."""
        try:
            with self._snmp_write() as connection:
                _snmp_insert(connection, "snmp_inspection_runs", run)
        except sqlite3.IntegrityError as error:
            if str(error).startswith("UNIQUE constraint failed"):
                return False
            raise
        return True

    def finalize_snmp_run_atomic(
        self, run_id: str, run_patch: dict[str, Any], items: list[dict[str, Any]], reports: list[dict[str, Any]],
        deliveries: list[dict[str, Any]],
    ) -> None:
        """How a run ended, with its results, its report and what is to be sent: all of it or nothing.
        With an empty ``run_patch`` it only adds rows to a run, as for a report that is sent again."""
        with self._snmp_write() as connection:
            if not _snmp_update(connection, "snmp_inspection_runs", "run_id", run_id, run_patch):
                raise ValueError("SNMP 巡检批次不存在")
            for table, rows in (("snmp_inspection_items", items), ("snmp_inspection_reports", reports),
                                ("snmp_inspection_deliveries", deliveries)):
                for row in rows:
                    _snmp_insert(connection, table, {**row, "run_id": run_id})

    def claim_snmp_delivery(self, delivery_id: str, now_iso: str) -> bool:
        """Mark it as being sent, before anything is sent; False if someone else has done so or it is settled.
        Whether another attempt is still allowed (``retryable``, ``max_attempts``, ``expires_at``) is for the caller."""
        with self._snmp_write() as connection:
            return connection.execute(
                """UPDATE snmp_inspection_deliveries SET status = 'sending', attempts = attempts + 1, updated_at = ?
                WHERE delivery_id = ? AND status IN ('pending', 'failed')""", (now_iso, delivery_id)).rowcount == 1

    def update_snmp_delivery(self, delivery_id: str, patch: dict[str, Any]) -> None:
        with self._snmp_write() as connection:
            if not _snmp_update(connection, "snmp_inspection_deliveries", "delivery_id", delivery_id,
                                {"updated_at": self._timestamp(), **patch}):
                raise ValueError("SNMP 巡检投递记录不存在")

    def list_snmp_runs(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """The newest first. Filters, all optional: ``plan_id``, ``date_from`` and ``date_to`` (days of the plan,
        both included), ``collection_status``, ``delivery_status``, ``limit`` (50, at most 500) and ``offset``."""
        conditions = {"plan_id": "plan_id = ?", "date_from": "plan_date >= ?", "date_to": "plan_date <= ?",
                      "collection_status": "collection_status = ?", "delivery_status": "delivery_status = ?"}
        if unknown := sorted(set(filters) - conditions.keys() - {"limit", "offset"}):
            raise ValueError(f"不支持的筛选条件：{', '.join(unknown)}")
        used = [name for name in conditions if filters.get(name) not in (None, "")]
        where = f"WHERE {' AND '.join(conditions[name] for name in used)}" if used else ""
        limit = min(500, max(1, int(filters.get("limit") or 50)))
        offset = max(0, int(filters.get("offset") or 0))
        with closing(self._connect()) as connection:
            return _snmp_select(connection, "snmp_inspection_runs", f"{where} ORDER BY started_at DESC, run_id LIMIT ? OFFSET ?",
                                (*(filters[name] for name in used), limit, offset))

    def list_unsettled_snmp_runs(self) -> dict[str, str]:
        """The ``delivery_status`` by ``run_id`` of all finished runs that have deliveries and do not say that
        these are done with. Without a limit: a run that is left out would keep a wrong state."""
        with closing(self._connect()) as connection:
            return dict(connection.execute("""SELECT run_id, delivery_status FROM snmp_inspection_runs r
                WHERE collection_status <> 'running' AND delivery_status IN ('pending', 'partial', 'unknown')
                AND EXISTS (SELECT 1 FROM snmp_inspection_deliveries d WHERE d.run_id = r.run_id)"""))

    def get_latest_valid_snmp_run_id(self, plan_id: str) -> str | None:
        """The newest finished run of a plan that has devices, however many empty ones (missed, skipped during a
        pause) came after it. A run counts as ``planned`` exactly the items that are stored with it."""
        with closing(self._connect()) as connection:
            row = connection.execute("""SELECT run_id FROM snmp_inspection_runs r
                WHERE plan_id = ? AND collection_status <> 'running'
                AND EXISTS (SELECT 1 FROM snmp_inspection_items i WHERE i.run_id = r.run_id)
                ORDER BY started_at DESC, run_id LIMIT 1""", (plan_id,)).fetchone()
        return row[0] if row else None

    def get_snmp_run_detail(self, run_id: str) -> dict[str, Any] | None:
        """The run with its ``items``, ``reports`` and ``deliveries``."""
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")  # all four as of the same moment
            runs = _snmp_select(connection, "snmp_inspection_runs", "WHERE run_id = ?", (run_id,))
            if not runs:
                return None
            order = {"items": "target_ref", "reports": "report_mode, channel, segment_index",
                     "deliveries": "is_resend, send_batch_id, channel, segment_index"}
            return {**runs[0], **{name: _snmp_select(connection, f"snmp_inspection_{name}", f"WHERE run_id = ? ORDER BY {by}", (run_id,))
                                  for name, by in order.items()}}

    def list_snmp_deliveries(self, *, statuses: tuple[str, ...] = (), run_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """In the order in which they were added: those with one of ``statuses``, of ``run_ids`` (None: of all runs)."""
        if run_ids is not None and not run_ids:
            return []
        conditions = [f"{name} IN ({', '.join('?' * len(values))})" for name, values in (("status", statuses), ("run_id", run_ids)) if values]
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with closing(self._connect()) as connection:
            return _snmp_select(connection, "snmp_inspection_deliveries", f"{where} ORDER BY rowid", (*statuses, *(run_ids or ())))

    def find_previous_day_valid_items(self, plan_id: str, slot_time: str, prev_date: str) -> dict[str, dict[str, Any]]:
        """What the same slot of a plan found on another day, by ``target_ref``: only what was really
        collected. A manual run has no slot, and so nothing to be compared with."""
        if not slot_time:
            return {}
        with closing(self._connect()) as connection:
            rows = _snmp_select(connection, "snmp_inspection_items", """JOIN snmp_inspection_runs r USING (run_id)
                WHERE r.plan_id = ? AND r.slot_time = ? AND r.plan_date = ? AND r.trigger_kind IN ('scheduled', 'catchup')
                AND r.collection_status NOT IN ('running', 'aborted_crash')
                AND snmp_inspection_items.collection_status = 'valid' ORDER BY r.started_at""", (plan_id, slot_time, prev_date))
        return {row["target_ref"]: row for row in rows}

    def cleanup_snmp_inspections(self, now_iso: str, *, batch_limit: int = 200, stop: Callable[[], bool] | None = None) -> int:
        with closing(self._connect()) as connection:
            return cleanup_snmp_inspections(connection, now_iso, batch_limit=batch_limit, stop=stop, turn=self._write_turn())

    def load_incident_notes(self) -> dict[str, str]:
        """Load operator resolution notes keyed by '<target_key>|<started_at>'."""
        connection = self._connect()
        try:
            rows = connection.execute("SELECT incident_id, resolution FROM incident_notes").fetchall()
            return {str(r[0]): str(r[1]) for r in rows}
        finally:
            connection.close()

    def save_incident_note(self, incident_id: str, resolution: str) -> None:
        """Persist an operator's post-mortem note for a specific outage incident."""
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO incident_notes (incident_id, resolution, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    resolution = excluded.resolution,
                    updated_at = excluded.updated_at""",
                (incident_id, resolution.strip(), self._timestamp()),
            )
            connection.commit()
        finally:
            connection.close()

    def save_result(
        self, target: dict[str, Any], result: dict[str, Any], *, is_current: Callable[[], bool] | None = None,
    ) -> bool:
        """Append one result to the history. ``is_current`` is asked once writing may begin, which can
        take a while: if it says no, nothing is stored and False is returned."""
        metrics = dict(result.get("metrics") or {}) if isinstance(result.get("metrics"), dict) else {}
        if result.get("tls_days_left") is not None and "tls_days_left" not in metrics:
            metrics["tls_days_left"] = result["tls_days_left"]
        metrics_json = json.dumps(metrics, ensure_ascii=False, separators=(",", ":")) if metrics else ""
        connection = self._connect()
        turn = self._write_turn()
        turn.__enter__()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if is_current is not None and not is_current():
                return False
            connection.execute(
                """INSERT INTO check_history
                (target_name, target_addr, check_type, status, latency, error_msg, check_time, detail, metrics_json,
                 error_kind, check_interval, check_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    target["name"], target["address"], target["check_type"], result["status"],
                    result.get("latency"), result.get("error_msg", ""), result["check_time"],
                    result.get("detail", ""), metrics_json, result.get("error_kind") or None, _interval(target),
                    target.get("check_id") or None,
                ),
            )
            connection.commit()
            return True
        finally:
            turn.__exit__()
            connection.close()

    def create_inspection_run(
        self,
        targets: list[dict[str, Any]],
        inspection_type: str = "website",
        started_at: datetime | str | None = None,
    ) -> str:
        """Create a persisted checklist before its background checks are queued."""
        run_id = uuid.uuid4().hex
        timestamp = self._timestamp(started_at)
        status = "finished" if not targets else "running"
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO inspection_runs
                (run_id, inspection_type, started_at, finished_at, status, target_count)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (run_id, inspection_type, timestamp, timestamp if not targets else None, status, len(targets)),
            )
            connection.executemany(
                """INSERT INTO inspection_items
                (run_id, target_key, target_name, target_addr, check_type, status)
                VALUES (?, ?, ?, ?, ?, 'pending')""",
                [
                    (run_id, self.target_key(target), target["name"], target["address"], target["check_type"])
                    for target in targets
                ],
            )
            connection.commit()
            return run_id
        finally:
            connection.close()

    def record_inspection_result(self, run_id: str, target: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        """Save one checklist outcome and return the recalculated run summary."""
        connection = self._connect()
        try:
            cursor = connection.execute(
                """UPDATE inspection_items
                SET status = ?, latency = ?, error_msg = ?, detail = ?, check_time = ?, attempts = attempts + 1
                WHERE run_id = ? AND target_key = ?""",
                (
                    result["status"], result.get("latency"), result.get("error_msg", ""), result.get("detail", ""),
                    result["check_time"], run_id, self.target_key(target),
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("巡检批次中找不到该目标")
            summary = self._recalculate_inspection_run(connection, run_id)
            connection.commit()
            return summary
        finally:
            connection.close()

    def _recalculate_inspection_run(self, connection: sqlite3.Connection, run_id: str) -> dict[str, Any]:
        run = connection.execute(
            """SELECT inspection_type, started_at, target_count
            FROM inspection_runs WHERE run_id = ?""", (run_id,),
        ).fetchone()
        if run is None:
            raise ValueError("巡检批次不存在")
        counts = connection.execute(
            """SELECT
                SUM(CASE WHEN status = 'up' THEN 1 ELSE 0 END),
                SUM(CASE WHEN status = 'down' THEN 1 ELSE 0 END),
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END),
                SUM(CASE WHEN status = 'unknown' THEN 1 ELSE 0 END)
            FROM inspection_items WHERE run_id = ?""", (run_id,),
        ).fetchone()
        up, down, pending, unknown = (int(value or 0) for value in counts)
        total = int(run[2])
        completed = up + down + unknown
        status = "finished" if completed >= total else "running"
        finished_at = self._timestamp() if status == "finished" else None
        connection.execute(
            "UPDATE inspection_runs SET status = ?, finished_at = ? WHERE run_id = ?",
            (status, finished_at, run_id),
        )
        return {
            "run_id": run_id,
            "inspection_type": run[0],
            "started_at": run[1],
            "finished_at": finished_at,
            "status": status,
            "total": total,
            "completed": completed,
            "up": up,
            "down": down,
            "pending": pending,
            "unknown": unknown,
        }

    def get_inspection_run(self, run_id: str) -> dict[str, Any] | None:
        """Read a run summary without mutating it."""
        connection = self._connect()
        try:
            row = connection.execute(
                """SELECT r.run_id, r.inspection_type, r.started_at, r.finished_at, r.status, r.target_count,
                    SUM(CASE WHEN i.status = 'up' THEN 1 ELSE 0 END) AS up_count,
                    SUM(CASE WHEN i.status = 'down' THEN 1 ELSE 0 END) AS down_count,
                    SUM(CASE WHEN i.status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                    SUM(CASE WHEN i.status = 'unknown' THEN 1 ELSE 0 END) AS unknown_count
                FROM inspection_runs AS r
                LEFT JOIN inspection_items AS i ON i.run_id = r.run_id
                WHERE r.run_id = ?
                GROUP BY r.run_id""",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            total, up, down, pending = int(row[5]), int(row[6] or 0), int(row[7] or 0), int(row[8] or 0)
            unknown = int(row[9] or 0)
            return {
                "run_id": row[0], "inspection_type": row[1], "started_at": row[2], "finished_at": row[3],
                "status": row[4], "total": total, "completed": up + down + unknown, "up": up, "down": down,
                "pending": pending, "unknown": unknown,
            }
        finally:
            connection.close()

    def get_latest_inspection_run(self, on_date: date | None = None) -> dict[str, Any] | None:
        """Return today's most recently started website checklist, if any."""
        connection = self._connect()
        try:
            query = "SELECT run_id FROM inspection_runs WHERE inspection_type = ?"
            parameters: list[Any] = ["website"]
            if on_date is not None:
                start = datetime.combine(on_date, datetime.min.time()).isoformat(timespec="seconds")
                end = datetime.combine(on_date + timedelta(days=1), datetime.min.time()).isoformat(timespec="seconds")
                query += " AND started_at >= ? AND started_at < ?"
                parameters.extend([start, end])
            query += " ORDER BY started_at DESC LIMIT 1"
            row = connection.execute(query, parameters).fetchone()
        finally:
            connection.close()
        return self.get_inspection_run(str(row[0])) if row else None

    def get_inspection_failures(self, run_id: str) -> list[dict[str, Any]]:
        """Return the targets currently failing in a persisted checklist."""
        connection = self._connect()
        try:
            rows = connection.execute(
                """SELECT target_key, target_name, target_addr, check_type, error_msg, detail, check_time, attempts
                FROM inspection_items
                WHERE run_id = ? AND status = 'down'
                ORDER BY check_time ASC, target_name ASC""",
                (run_id,),
            ).fetchall()
            return [
                {
                    "target_key": row[0], "target_name": row[1], "target_addr": row[2], "check_type": row[3],
                    "error_msg": row[4] or "", "detail": row[5] or "", "check_time": row[6] or "", "attempts": int(row[7]),
                }
                for row in rows
            ]
        finally:
            connection.close()

    def prepare_inspection_retry(self, run_id: str, target_keys: list[str]) -> int:
        """Put only the failed checklist items back into the pending state."""
        if not target_keys:
            return 0
        placeholders = ", ".join("?" for _ in target_keys)
        connection = self._connect()
        try:
            cursor = connection.execute(
                f"""UPDATE inspection_items
                SET status = 'pending', latency = NULL, error_msg = '', detail = '', check_time = NULL
                WHERE run_id = ? AND status = 'down' AND target_key IN ({placeholders})""",
                [run_id, *target_keys],
            )
            retried = cursor.rowcount
            if retried:
                connection.execute("UPDATE inspection_runs SET status = 'running', finished_at = NULL WHERE run_id = ?", (run_id,))
                self._recalculate_inspection_run(connection, run_id)
            connection.commit()
            return retried
        finally:
            connection.close()

    def inspection_export_rows(self, run_id: str) -> list[tuple[Any, ...]]:
        """Return one row per checklist item for the current daily report export."""
        connection = self._connect()
        try:
            return connection.execute(
                """SELECT target_name, target_addr, check_type, status, latency, error_msg, check_time, detail, attempts
                FROM inspection_items WHERE run_id = ? ORDER BY target_name ASC""",
                (run_id,),
            ).fetchall()
        finally:
            connection.close()

    @staticmethod
    def _kind_fields(history: dict[str, Any] | None, stale: bool = False) -> dict[str, str]:
        """error_kind plus its label/hint; legacy rows (NULL kind) are inferred from status."""
        if not history:
            return {"error_kind": "", "error_kind_label": "", "error_kind_hint": ""}
        if stale:
            # Staleness is a collection-quality mark, separate from the kinds.
            return {
                "error_kind": "", "error_kind_label": "数据过期",
                "error_kind_hint": "最近一次结果已超过预期检测间隔，可能是检测未运行或被阻塞",
            }
        kind = str(ensure_kind({"status": history["status"], "error_kind": history.get("error_kind")})["error_kind"])
        label, hint = KIND_LABELS.get(kind, ("", ""))
        return {"error_kind": kind, "error_kind_label": label, "error_kind_hint": hint}

    def get_dashboard_snapshot(self, targets: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
        """Build the dashboard view from saved results without new network I/O."""
        current_time = now or datetime.now()
        target_by_key = {self.target_key(target): target for target in targets}
        aliases = self._aliases()
        wanted = frozenset(row for target in target_by_key.values() for row in _snapshot_rows(target, aliases))
        connection = self._connect()
        try:
            if target_by_key:
                # Configured targets go into a connection-local TEMP table and
                # are JOINed. A generated "(a AND b AND c) OR ..." filter hits
                # SQLite's 1000-level expression depth limit at ~1000 targets
                # and cannot use the composite indexes efficiently.
                connection.execute(
                    """CREATE TEMP TABLE IF NOT EXISTS snapshot_targets (
                        target_name TEXT NOT NULL,
                        target_addr TEXT NOT NULL,
                        check_type TEXT NOT NULL,
                        name_now TEXT NOT NULL, addr_now TEXT NOT NULL, type_now TEXT NOT NULL,
                        check_id TEXT NOT NULL,
                        valid_from TEXT NOT NULL, valid_to TEXT NOT NULL,
                        PRIMARY KEY (target_name, target_addr, check_type, check_id, valid_from)
                    ) WITHOUT ROWID"""
                )
                connection.execute("DELETE FROM snapshot_targets")
                connection.executemany(
                    "INSERT OR IGNORE INTO snapshot_targets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", list(wanted))
                # ORDER BY id DESC LIMIT 1 walks idx_history_target_latest
                # backwards and stops at the first row; a correlated MAX(id)
                # scans every row of the target instead.
                latest_rows = connection.execute(
                    f"""SELECT t.name_now, t.addr_now, t.type_now, history.status,
                        history.latency, history.error_msg, history.check_time, history.detail, history.metrics_json,
                        history.error_kind
                    FROM snapshot_targets AS t
                    JOIN check_history AS history ON history.id = (
                        SELECT h.id FROM check_history AS h
                        WHERE h.target_name = t.target_name
                            AND h.target_addr = t.target_addr
                            AND h.check_type = t.check_type AND {_OWN_ROW}
                        ORDER BY h.id DESC LIMIT 1
                    )
                    WHERE t.target_addr = t.addr_now
                    ORDER BY history.id"""
                ).fetchall()
                history_by_key = {
                    f"{row[0]}|{row[1]}|{row[2]}": {
                        "status": row[3], "latency": row[4], "error_msg": row[5] or "", "check_time": row[6],
                        "detail": row[7] or "", "metrics": _decode_metrics(row[8]),
                        "error_kind": row[9],
                    }
                    for row in latest_rows
                }
                heatmap_start = (
                    current_time.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
                )
                heatmap_end = heatmap_start + timedelta(hours=24)
                # One bounded aggregate powers both the original 24-hour
                # success-rate table and the wall's hourly history.
                hourly_rows = self._hourly_rows(
                    connection, wanted, heatmap_start, heatmap_end, current_time,
                )
            else:
                history_by_key = {}
                heatmap_start = current_time.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
                hourly_rows = []
        finally:
            connection.close()

        status_counts = {"total": len(targets), "up": 0, "down": 0, "unknown": 0}
        target_rows: list[dict[str, Any]] = []
        exceptions: list[dict[str, Any]] = []
        for key, target in target_by_key.items():
            history = history_by_key.get(key)
            stale = history is None or self.is_result_stale(target, history["check_time"], current_time)
            display_status = "unknown" if stale else str(history["status"])
            if display_status not in {"up", "down"}:
                display_status = "unknown"
            status_counts[display_status] += 1
            row = {
                "key": key, "name": target["name"], "address": target["address"], "check_type": target["check_type"],
                "status": display_status, "stale": stale,
                "latency": history.get("latency") if history else None,
                "error_msg": history.get("error_msg", "") if history else "",
                "check_time": history.get("check_time", "") if history else "",
                "detail": history.get("detail", "") if history else "",
                "metrics": history.get("metrics", {}) if history else {},
                **self._kind_fields(history, stale),
                "asset_tag": str(target.get("asset_tag") or ""),
                "location": str(target.get("location") or ""),
                "owner": str(target.get("owner") or ""),
                "warranty_until": str(target.get("warranty_until") or ""),
            }
            target_rows.append(row)
            if display_status == "down":
                exceptions.append(row)

        trend_totals: dict[str, dict[str, Any]] = {}
        hourly_buckets: list[dict[str, Any]] = []
        for row in hourly_rows:
            key = f"{row[0]}|{row[1]}|{row[2]}"
            if key not in target_by_key:
                continue
            up_count, down_count, other_count, total_count = (int(value or 0) for value in row[4:8])
            latency_sum, latency_count = row[8], int(row[9] or 0)
            last_check_time = str(row[10] or "")
            hourly_buckets.append({
                "key": key, "hour_start": str(row[3]), "up": up_count, "down": down_count,
                "other": other_count, "total": total_count, "last_check_time": last_check_time,
            })
            aggregate = trend_totals.setdefault(
                key,
                {
                    "key": key, "name": row[0], "address": row[1], "check_type": row[2],
                    "up": 0, "down": 0, "total": 0, "latency_sum": 0.0, "latency_count": 0, "last_check_time": "",
                },
            )
            aggregate["up"] += up_count
            aggregate["down"] += down_count
            aggregate["total"] += total_count
            if latency_sum is not None:
                aggregate["latency_sum"] += float(latency_sum)
            aggregate["latency_count"] += latency_count
            aggregate["last_check_time"] = max(str(aggregate["last_check_time"]), last_check_time)
        trends = [
            {
                "key": value["key"], "name": value["name"], "address": value["address"],
                "check_type": value["check_type"], "up": value["up"], "down": value["down"],
                "total": value["total"],
                "avg_latency": (
                    value["latency_sum"] / value["latency_count"] if value["latency_count"] else None
                ),
                "last_check_time": value["last_check_time"],
            }
            for value in sorted(
                trend_totals.values(), key=lambda item: str(item["last_check_time"]), reverse=True,
            )
        ]
        hourly_hours = [heatmap_start + timedelta(hours=offset) for offset in range(24)]
        hourly_history = {
            "bucket_minutes": 60,
            "window_start": heatmap_start.isoformat(timespec="seconds"),
            "window_end_exclusive": (heatmap_start + timedelta(hours=24)).isoformat(timespec="seconds"),
            "hours": [hour.isoformat(timespec="seconds") for hour in hourly_hours],
            "buckets": hourly_buckets,
        }
        latest_run = self.get_latest_inspection_run(on_date=current_time.date())
        if latest_run is None:
            expected = sum(
                1 for target in targets
                if str(target.get("check_type", "")).lower() == "http" and target.get("enabled", True)
            )
            latest_run = {
                "run_id": None, "inspection_type": "website", "started_at": "", "finished_at": None,
                "status": "not_started", "total": expected, "completed": 0, "up": 0, "down": 0, "pending": expected,
            }
        return {
            "generated_at": current_time.isoformat(timespec="seconds"), "status_counts": status_counts,
            "targets": target_rows, "exceptions": sorted(exceptions, key=lambda item: item["check_time"], reverse=True),
            "trends": trends, "hourly_history": hourly_history, "today_inspection": latest_run,
        }

    @staticmethod
    def _query_hourly_rows(
        connection: sqlite3.Connection, start: datetime, end: datetime,
    ) -> list[tuple[Any, ...]]:
        """Aggregate per-target, per-hour counts for targets in TEMP snapshot_targets."""
        if start >= end:
            return []
        # CROSS JOIN pins snapshot_targets as the outer loop so each target
        # becomes one idx_history_target_time range seek instead of a
        # skip-scan over the whole history index.
        return connection.execute(
            f"""SELECT t.name_now, t.addr_now, t.type_now,
                substr(h.check_time, 1, 13) || ':00:00',
                SUM(CASE WHEN h.status = 'up' THEN 1 ELSE 0 END),
                SUM(CASE WHEN h.status = 'down' THEN 1 ELSE 0 END),
                SUM(CASE WHEN h.status NOT IN ('up', 'down') THEN 1 ELSE 0 END),
                COUNT(*), SUM(h.latency), COUNT(h.latency), MAX(h.check_time)
            FROM snapshot_targets AS t
            CROSS JOIN check_history AS h
                ON h.target_name = t.target_name
                AND h.target_addr = t.target_addr
                AND h.check_type = t.check_type
            WHERE h.check_time >= ? AND h.check_time < ? AND {_OWN_ROW}
            GROUP BY t.name_now, t.addr_now, t.type_now, substr(h.check_time, 1, 13)""",
            [start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")],
        ).fetchall()

    def _hourly_rows(
        self,
        connection: sqlite3.Connection,
        target_keys: frozenset[tuple[Any, ...]],
        window_start: datetime,
        window_end: datetime,
        now: datetime,
    ) -> list[tuple[Any, ...]]:
        """Return hourly aggregates for the window, reusing cached finished hours.

        The cache is dropped whenever the configured target set changes or a
        row written since the last fill carries a check_time inside an hour
        that is already cached (e.g. an imported or back-dated result).
        """
        current_hour = now.replace(minute=0, second=0, microsecond=0)
        finished_end = min(max(current_hour, window_start), window_end)
        with self._hourly_cache_lock:
            max_id_row = connection.execute("SELECT COALESCE(MAX(id), 0) FROM check_history").fetchone()
            max_id = int(max_id_row[0] or 0)
            if self._hourly_cache_targets != target_keys or max_id < self._hourly_cache_max_id:
                self._hourly_cache = {}
            elif self._hourly_cache and max_id > self._hourly_cache_max_id:
                oldest_new = connection.execute(
                    "SELECT MIN(check_time) FROM check_history WHERE id > ?", (self._hourly_cache_max_id,),
                ).fetchone()[0]
                newest_cached_end = (
                    datetime.fromisoformat(max(self._hourly_cache)) + timedelta(hours=1)
                ).isoformat(timespec="seconds")
                if oldest_new is not None and str(oldest_new) < newest_cached_end:
                    self._hourly_cache = {}
            self._hourly_cache_targets = target_keys
            self._hourly_cache_max_id = max_id

            window_start_iso = window_start.isoformat(timespec="seconds")
            self._hourly_cache = {
                hour: rows for hour, rows in self._hourly_cache.items() if hour >= window_start_iso
            }
            finished_hours = []
            hour = window_start
            while hour < finished_end:
                finished_hours.append(hour)
                hour += timedelta(hours=1)
            missing = [h for h in finished_hours if h.isoformat(timespec="seconds") not in self._hourly_cache]
            if missing:
                fetched: dict[str, list[tuple[Any, ...]]] = {
                    h.isoformat(timespec="seconds"): [] for h in missing
                }
                for row in self._query_hourly_rows(connection, missing[0], finished_end):
                    bucket = fetched.get(str(row[3]))
                    if bucket is not None:
                        bucket.append(row)
                self._hourly_cache.update(fetched)

            rows: list[tuple[Any, ...]] = []
            for h in finished_hours:
                rows.extend(self._hourly_cache.get(h.isoformat(timespec="seconds"), ()))

        rows.extend(self._query_hourly_rows(connection, finished_end, window_end))
        rows.sort(key=lambda row: str(row[10] or ""), reverse=True)
        return rows

    @staticmethod
    def is_result_stale(target: dict[str, Any], check_time: str, now: datetime) -> bool:
        """Return whether a result is too old to represent a target's current state."""
        try:
            result_time = datetime.fromisoformat(check_time)
            if result_time.tzinfo is not None:
                result_time = result_time.replace(tzinfo=None)
        except (TypeError, ValueError):
            return True
        interval_seconds = max(1, int(target.get("interval", 60)))
        return now - result_time > timedelta(seconds=max(120, interval_seconds * 2))

    def latest_results(self, targets: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """The last result of each target by key, without the statistics of ``get_dashboard_snapshot``."""
        found = {}
        with closing(self._connect()) as connection:
            for target in targets:
                row = connection.execute(
                    """SELECT status, latency, check_time FROM check_history
                    WHERE target_name = ? AND target_addr = ? AND check_type = ? ORDER BY id DESC LIMIT 1""",
                    (str(target.get("name", "")), str(target.get("address", "")), str(target.get("check_type", "")))).fetchone()
                if row is not None:
                    found[self.target_key(target)] = {"status": row[0], "latency": row[1], "check_time": row[2]}
        return found

    # Keep the former private spelling available to any third-party local
    # automation while the GUI uses the explicit public helper above.
    _is_stale_result = is_result_stale

    def get_first_failures(self, on_date: date | None = None) -> dict[str, str]:
        """Return target_key → first failure ISO timestamp for each target that failed on the given date."""
        target_date = on_date or date.today()
        start = datetime.combine(target_date, datetime.min.time()).isoformat(timespec="seconds")
        end = datetime.combine(target_date + timedelta(days=1), datetime.min.time()).isoformat(timespec="seconds")
        connection = self._connect()
        try:
            rows = connection.execute(
                """SELECT target_name, target_addr, check_type, check_id, MIN(check_time)
                FROM check_history
                WHERE status = 'down' AND check_time >= ? AND check_time < ?
                GROUP BY target_name, target_addr, check_type, check_id ORDER BY MIN(check_time)""",
                (start, end),
            ).fetchall()
            aliases = self._aliases()
            taken = {alias.triple: check for check, own in aliases.items() for alias in own if alias.valid_to is None}
            by_triple: dict[Triple, list[Alias]] = {}
            for alias in (alias for own in aliases.values() for alias in own):
                by_triple.setdefault((*alias.triple[:2], alias.triple[2].lower()), []).append(alias)
            firsts: list[tuple[str, str]] = []
            for *triple, check, first in rows:
                own = by_triple.get(tuple(triple), []) if check is None else []
                for alias in own:  # from before there were ids: whose key it was then
                    moment = connection.execute(
                        """SELECT MIN(check_time) FROM check_history WHERE target_name = ? AND target_addr = ? AND check_type = ?
                        AND check_time >= ? AND check_time < ? AND status = 'down' AND check_id IS NULL""",
                        (*triple, max(start, alias.valid_from), min(end, alias.valid_to or end))).fetchone()[0]
                    if moment is not None:
                        firsts.append((alias.check_id, str(moment)))
                if not own:
                    firsts.append((check if check in aliases else "|".join(triple), str(first)))
            found: dict[str, str] = {}
            for check, first in sorted(firsts, key=lambda item: item[1]):
                now = aliases[check][-1].triple if check in aliases else None
                if now is None or taken.get(now, check) == check:  # a target that is gone may have had the same key
                    found.setdefault("|".join(now) if now else check, first)
            return found
        finally:
            connection.close()

    def cleanup_history(self, retention_days: int = 30, *, stop: Callable[[], bool] = lambda: False) -> int:
        """Delete what is older, in short transactions; returns how many results and inspections.

        It ends early once ``stop`` says so, and the next call goes on. While one call is at work
        another does nothing.
        """
        if not self._cleanup_lock.acquire(blocking=False):
            return 0
        try:
            limits = Limits.of(retention_days)
            status = {"started": self._timestamp(), "finished": "", "cutoff": limits.local, "removed": 0, "complete": False, "error": ""}
            self._save_cleanup_status(status)
            removed = 0
            try:
                with closing(self._connect()) as connection:
                    cleanup = Cleanup(connection, limits, stop, self._write_turn())
                    try:
                        status["complete"] = cleanup.run()
                    finally:
                        removed = cleanup.removed
            except Exception as error:
                status["error"] = str(error) or type(error).__name__
                raise
            finally:
                self._save_cleanup_status({**status, "finished": self._timestamp(), "removed": removed})
            return removed
        finally:
            self._cleanup_lock.release()

    def _save_cleanup_status(self, status: dict[str, Any]) -> None:
        self._cleanup_status = status
        try:
            self.save_app_state(_CLEANUP_STATUS, json.dumps(status, ensure_ascii=False))
        except sqlite3.Error:  # it is only for display
            pass

    def cleanup_status(self) -> dict[str, Any] | None:
        """How the last cleanup went. While one is at work ``finished`` is empty, and ``removed`` still 0."""
        if self._cleanup_status is None:
            try:
                stored = json.loads(self.load_app_state().get(_CLEANUP_STATUS, "null"))
            except ValueError:
                stored = None
            self._cleanup_status = stored if isinstance(stored, dict) else None
        return self._cleanup_status

    def used_bytes(self) -> int:
        """What the rows and indexes take; the file does not get smaller when rows are deleted."""
        with closing(self._connect()) as connection:
            pages, free, size = (connection.execute(f"PRAGMA {name}").fetchone()[0] for name in ("page_count", "freelist_count", "page_size"))
        return int((pages - free) * size)

    def export_rows(self) -> list[tuple[Any, ...]]:
        connection = self._connect()
        try:
            return connection.execute(
                """SELECT target_name, target_addr, check_type, status, latency, error_msg, check_time, detail, check_id
                FROM check_history ORDER BY id DESC"""
            ).fetchall()
        finally:
            connection.close()

    def get_report_stats(
        self, targets: list[dict[str, Any]], *, start: datetime, end: datetime,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Shares]]:
        """Counts, latency and status changes, and how the time divides, by target key.

        Not row-limited, so a 30-day report covers all 30 days; each row is read once, and only sums
        and status changes leave SQLite.
        """
        stats: dict[str, dict[str, Any]] = {}
        return stats, self.get_time_shares(targets, start=start, end=end, stats=stats)

    def get_time_shares(
        self, targets: list[dict[str, Any]], *, start: datetime, end: datetime, stats: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Shares]:
        """How the time of a period (local, like ``check_time``) divides, by target key.

        For a target that was first checked during the period, it begins with that check.
        Only sums leave SQLite. ``stats``: filled with the window stats of the period as well.
        """
        stored = self.load_maintenance_spans(*(
            moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for moment in (start, end)))
        aliases = self._aliases()
        connection = self._connect()
        try:
            shares: dict[str, Shares] = {}
            for target in targets:
                key = self.target_key(target)
                source, interval = history_source(target, aliases), _interval(target)
                copied = stats is not None
                if stats is not None:
                    _copy_target_rows(connection, source, interval, start)
                    stats[key] = _target_window_stats(connection, source, start.isoformat(timespec="seconds"), copied=True)
                first = source.first(connection)
                if first is None:
                    shares[key] = Shares()
                    continue
                begin = max(start, datetime.fromisoformat(str(first)))
                shares[key] = measure(
                    # Maintenance is short: the index finds its rows faster than a look at the whole copy.
                    lambda since, until, source=source, interval=interval, whole=(begin, end), copied=copied: _known_seconds(
                        connection, source, interval, since, until, copied=copied and (since, until) == whole),
                    local_spans(stored.get(key, ()), begin, end), begin, end)
            return shares
        finally:
            connection.close()

    def get_target_history(
        self, target: dict[str, Any], *, hours: int = 24, limit: int | None = 300,
    ) -> list[dict[str, Any]]:
        """Return chronological check history for one target within the last N hours.

        ``limit`` keeps only the newest rows; pass ``None`` for the whole window
        (bounded by ``hours``) and use :func:`downsample_history` for charts.
        """
        cutoff = (datetime.now() - timedelta(hours=max(1, int(hours)))).isoformat(timespec="seconds")
        connection = self._connect()
        try:
            source = history_source(target, self._aliases())
            sql = f"""SELECT status, latency, error_msg, detail, check_time, metrics_json
                FROM {source.text} WHERE check_time >= ? ORDER BY check_time DESC"""
            params: list[Any] = [*source.params, cutoff]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(max(1, int(limit)))
            rows = connection.execute(sql, params).fetchall()
            rows.reverse()
            return [
                {
                    "status": str(r[0]),
                    "latency": r[1],
                    "error_msg": str(r[2] or ""),
                    "detail": str(r[3] or ""),
                    "check_time": str(r[4] or ""),
                    "metrics": _decode_metrics(r[5]),
                }
                for r in rows
            ]
        finally:
            connection.close()


_HAS_WINDOW_FUNCTIONS = sqlite3.sqlite_version_info >= (3, 25, 0)


class Source(NamedTuple):
    """What to read instead of ``check_history``, and its parameters: one part for each key that the
    target has had. The first and the last of something are asked of each part, since over all of
    them together SQLite would read the whole history for it."""
    text: str
    params: tuple[Any, ...]
    parts: list[tuple[str, tuple[Any, ...]]]

    def first(self, connection: sqlite3.Connection) -> str | None:
        found = [connection.execute(f"SELECT MIN(check_time) FROM ({part})", params).fetchone()[0] for part, params in self.parts]
        return min((str(time) for time in found if time is not None), default=None)

    def last_before(self, connection: sqlite3.Connection, start: datetime) -> str:
        """When the result came that was the last one at the beginning of a period; empty if there is none."""
        found = [connection.execute(f"SELECT MAX(check_time) FROM ({part}) WHERE check_time <= ?",
                                    (*params, start.isoformat(timespec="seconds"))).fetchone()[0] for part, params in self.parts]
        return max((str(time) for time in found if time is not None), default="")


def history_source(target: dict[str, Any], aliases: dict[str, list[Alias]]) -> Source:
    """The results of one target, whatever it was called when they were stored (``app.core.identity``)."""
    parts = _history_parts(target, aliases)
    return Source(f"({' UNION ALL '.join(part for part, _params in parts)})", tuple(param for _part, params in parts for param in params), parts)


def _history_parts(target: dict[str, Any], aliases: dict[str, list[Alias]]) -> list[tuple[str, tuple[Any, ...]]]:
    """One query for each key that the target has had."""
    triple = str(target["name"]), str(target["address"]), str(target["check_type"]).lower()
    one_key = "SELECT * FROM check_history WHERE target_name = ? AND target_addr = ? AND check_type = ?"
    check = target.get("check_id")
    known = aliases.get(str(check)) if check else None
    if not known:
        return [(one_key, triple)]
    parts = []
    for key, ranges in ranges_by_key(known).items():
        older: list[str] = []
        params: list[Any] = [key[0], key[1], key[2].lower(), check]
        for valid_from, valid_to in ranges:
            older.append("check_time >= ?" + (" AND check_time < ?" if valid_to is not None else ""))
            params += [valid_from] if valid_to is None else [valid_from, valid_to]
        parts.append((f"{one_key} AND (check_id = ? OR check_id IS NULL AND ({' OR '.join(older)}))", tuple(params)))
    return parts


_ANY = "*"  # as check id: the target has none, all results under its key are its own
# Whether the result ``h`` belongs to ``t`` (snapshot_targets).
_OWN_ROW = "(h.check_id = t.check_id OR t.check_id = '*' OR h.check_id IS NULL AND h.check_time >= t.valid_from AND h.check_time < t.valid_to)"


def _snapshot_rows(target: dict[str, Any], aliases: dict[str, list[Alias]]) -> list[tuple[Any, ...]]:
    now = target["name"], target["address"], target["check_type"]
    check = str(target.get("check_id") or "")
    if check not in aliases:
        return [(*now, *now, _ANY, "", "")]
    # The id goes with the first range of a key only, or its results would count twice.
    return [(*key, *now, check if number == 0 else f"-{check}", valid_from, valid_to or "~")
            for key, ranges in ranges_by_key(aliases[check]).items() for number, (valid_from, valid_to) in enumerate(ranges)]


_SECONDS = "unixepoch(check_time)" if sqlite3.sqlite_version_info >= (3, 38) else "CAST(strftime('%s', check_time) AS INTEGER)"


def _interval(target: dict[str, Any]) -> int:
    try:
        return max(1, int(target.get("interval") or 60))
    except (TypeError, ValueError, OverflowError):
        return 60



# How long a result stands for at most; results from before V4.2 do not know their interval.
_CAP = f"{CYCLES_PER_RESULT} * COALESCE(check_interval, ?) AS cap"


def _copy_target_rows(connection: sqlite3.Connection, source: Source, interval: int, start: datetime) -> None:
    """The rows of one target from the last one before ``start``, in memory: a report asks for them three
    times, and in the history they are spread over the whole file."""
    connection.execute("PRAGMA temp_store = MEMORY")
    connection.execute("CREATE TEMP TABLE IF NOT EXISTS copied (id INTEGER PRIMARY KEY, status, latency, error_msg, check_time, begin, cap)")
    connection.execute("DELETE FROM copied")
    connection.execute(
        f"""INSERT INTO copied SELECT id, status, latency, CASE WHEN status = 'up' THEN '' ELSE error_msg END, check_time, {_SECONDS}, {_CAP}
        FROM {source.text} WHERE check_time >= ?""", (interval, *source.params, source.last_before(connection, start)))


def _known_seconds(
    connection: sqlite3.Connection, source: Source, interval: int, start: datetime, end: datetime, *, copied: bool = False,
) -> tuple[float, float]:
    """The seconds (up, down) between two local times; see ``app.core.availability``."""
    epoch = datetime(1970, 1, 1)
    since, until = ((moment - epoch).total_seconds() for moment in (start, end))
    params: tuple[Any, ...] = (end.isoformat(timespec="microseconds"),)
    rows = "SELECT id, status, check_time, begin, cap FROM copied WHERE check_time < ?"
    if not copied:
        rows = f"""SELECT id, status, check_time, {_SECONDS} AS begin, {_CAP} FROM {source.text}
            WHERE check_time >= ? AND check_time < ?"""
        params = (interval, *source.params, source.last_before(connection, start), *params)
    known = {"up": 0.0, "down": 0.0}
    if _HAS_WINDOW_FUNCTIONS:
        for status, total in connection.execute(
                f"""SELECT status, SUM(seconds) FROM (
                    SELECT status, MIN(COALESCE(LEAD(begin) OVER (ORDER BY check_time, id), ?), begin + cap, ?) - MAX(begin, ?) AS seconds
                    FROM ({rows})
                ) WHERE seconds > 0 GROUP BY status""", (until, until, since, *params)):
            known[str(status)] = float(total)
        return known["up"], known["down"]
    previous: tuple[str, float, float] | None = None  # SQLite < 3.25 (2018)
    for status, begin, cap in [*connection.execute(f"SELECT status, begin, cap FROM ({rows}) ORDER BY check_time, id", params), ("", until, 0)]:
        if previous is not None:
            known[previous[0]] = known.get(previous[0], 0.0) + max(
                0.0, min(begin, previous[1] + previous[2], until) - max(previous[1], since))
        previous = str(status), begin, cap
    return known["up"], known["down"]


def _target_window_stats(
    connection: sqlite3.Connection, source: Source, since: str, *, copied: bool = False,
) -> dict[str, Any]:
    """Aggregate availability counts and status-change rows for one target over a window."""
    params = (since,) if copied else (*source.params, since)
    where = "check_time >= ?"
    table = "copied" if copied else source.text
    total, up, down, latency_sum, latency_count = connection.execute(
        f"""SELECT COUNT(*),
            SUM(CASE WHEN status = 'up' THEN 1 ELSE 0 END),
            SUM(CASE WHEN status = 'down' THEN 1 ELSE 0 END),
            SUM(latency), COUNT(latency)
        FROM {table} WHERE {where}""",
        params,
    ).fetchone()
    if _HAS_WINDOW_FUNCTIONS:
        rows = connection.execute(
            f"""SELECT status, check_time, error_msg FROM (
                SELECT status, check_time, error_msg,
                    LAG(status) OVER (ORDER BY check_time, id) AS prev_status
                FROM {table} WHERE {where}
            ) WHERE prev_status IS NULL OR prev_status != status""",
            params,
        ).fetchall()
    else:  # pragma: no cover - SQLite < 3.25 (2018) fallback
        rows = []
        previous: str | None = None
        for row in connection.execute(
            f"SELECT status, check_time, error_msg FROM {table} WHERE {where} ORDER BY check_time, id",
            params,
        ):
            if row[0] != previous:
                rows.append(row)
                previous = row[0]
    return {
        "total": int(total or 0),
        "up": int(up or 0),
        "down": int(down or 0),
        "latency_sum": float(latency_sum) if latency_sum is not None else 0.0,
        "latency_count": int(latency_count or 0),
        "transitions": [
            {"status": str(r[0]), "check_time": str(r[1] or ""), "error_msg": str(r[2] or "")} for r in rows
        ],
    }


CHART_MAX_POINTS = 400


def downsample_history(records: list[dict[str, Any]], max_points: int = CHART_MAX_POINTS) -> list[dict[str, Any]]:
    """Reduce chronological samples to at most ``max_points`` for drawing.

    The first and last samples are always kept so the chart spans the whole
    window. The rest is split into equal consecutive buckets and each bucket
    is represented by its first ``down`` sample if any (outages stay visible),
    otherwise by its highest-latency sample (spikes stay visible).
    """
    total = len(records)
    if total <= max_points or max_points < 3:
        return list(records)
    inner = records[1:-1]
    buckets = max_points - 2
    picked: list[dict[str, Any]] = [records[0]]
    for index in range(buckets):
        chunk = inner[index * len(inner) // buckets:(index + 1) * len(inner) // buckets]
        if not chunk:
            continue
        choice = next((rec for rec in chunk if rec.get("status") == "down"), None)
        if choice is None:
            with_latency = [rec for rec in chunk if rec.get("latency") is not None]
            choice = max(with_latency, key=lambda rec: float(rec["latency"])) if with_latency else chunk[0]
        picked.append(choice)
    picked.append(records[-1])
    return picked


def extract_status_transitions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract state-change events (up <-> down) with estimated durations from chronological records."""
    events: list[dict[str, Any]] = []
    prev_status: str | None = None
    prev_time: datetime | None = None
    for rec in records:
        status = str(rec.get("status", "unknown"))
        raw_time = str(rec.get("check_time", ""))
        cur_dt: datetime | None = None
        if raw_time:
            try:
                cur_dt = datetime.fromisoformat(raw_time)
            except ValueError:
                cur_dt = None
        if prev_status is not None and status != prev_status:
            duration_text = "-"
            if prev_time is not None and cur_dt is not None:
                secs = max(0, int((cur_dt - prev_time).total_seconds()))
                if secs >= 3600:
                    duration_text = f"{secs // 3600}小时{(secs % 3600) // 60}分"
                elif secs >= 60:
                    duration_text = f"{secs // 60}分{secs % 60}秒"
                else:
                    duration_text = f"{secs}秒"
            events.append({
                "time": raw_time.replace("T", " "),
                "from_status": prev_status,
                "to_status": status,
                "duration": duration_text,
                "error_msg": str(rec.get("error_msg") or ""),
            })
            prev_time = cur_dt
        elif prev_status is None:
            prev_time = cur_dt
        prev_status = status
    events.reverse()
    return events
