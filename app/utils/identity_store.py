"""The tables behind ``app.core.identity``, and what is kept by the key of a target and has to follow it."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.identity import Alias, Known, Plan, Triple, triple_of


def create_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS assets (
            asset_id TEXT PRIMARY KEY, described TEXT NOT NULL, created_at TEXT NOT NULL,
            retired_at TEXT, replaced_by TEXT)""")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS checks (
            check_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL, created_at TEXT NOT NULL, retired_at TEXT)""")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS identity_aliases (
            check_id TEXT NOT NULL, target_name TEXT NOT NULL, target_addr TEXT NOT NULL, check_type TEXT NOT NULL,
            valid_from TEXT NOT NULL, valid_to TEXT)""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_identity_aliases_check ON identity_aliases(check_id)")


def load(connection: sqlite3.Connection) -> Known:
    return Known(
        assets={row[0]: (row[1], row[2] is not None) for row in connection.execute(
            "SELECT asset_id, described, retired_at FROM assets")},
        checks={row[0]: (row[1], row[2] is not None) for row in connection.execute(
            "SELECT check_id, asset_id, retired_at FROM checks")},
        aliases=[Alias(row[0], (row[1], row[2], row[3]), row[4], row[5]) for row in connection.execute(
            """SELECT check_id, target_name, target_addr, check_type, valid_from, valid_to
            FROM identity_aliases ORDER BY rowid""")])


def last_seen(connection: sqlite3.Connection, triple: Triple) -> str | None:
    return connection.execute(
        "SELECT MAX(check_time) FROM check_history WHERE target_name = ? AND target_addr = ? AND check_type = ?",
        triple).fetchone()[0]


def apply(connection: sqlite3.Connection, plan: Plan) -> None:
    """Within the transaction of the caller."""
    now = plan.now
    connection.executemany(
        """INSERT INTO assets (asset_id, described, created_at) VALUES (?, ?, ?)
        ON CONFLICT(asset_id) DO UPDATE SET described = excluded.described, retired_at = NULL, replaced_by = NULL""",
        [(asset, described, now) for asset, described in plan.assets.items()])
    connection.executemany("UPDATE assets SET retired_at = ?, replaced_by = ? WHERE asset_id = ?",
                           [(now, by, asset) for asset, by in plan.retired_assets.items()])
    connection.executemany(
        """INSERT INTO checks (check_id, asset_id, created_at) VALUES (?, ?, ?)
        ON CONFLICT(check_id) DO UPDATE SET asset_id = excluded.asset_id, retired_at = NULL""",
        [(check, asset, now) for check, asset in plan.checks.items()])
    connection.executemany("UPDATE checks SET retired_at = ? WHERE check_id = ?", [(now, check) for check in plan.retired_checks])
    connection.executemany("UPDATE identity_aliases SET valid_to = ? WHERE check_id = ? AND valid_to IS NULL",
                           [(alias.valid_to, alias.check_id) for alias in plan.closed])
    connection.executemany(
        "INSERT INTO identity_aliases (check_id, target_name, target_addr, check_type, valid_from) VALUES (?, ?, ?, ?, ?)",
        [(alias.check_id, *alias.triple, alias.valid_from) for alias in plan.opened])
    if plan.moves:
        _move_state(connection, plan)


def _key(triple: Triple) -> str:
    return "|".join(triple)


def _utc(local: str) -> str:
    if not local:
        return ""
    return datetime.fromisoformat(local).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _move_state(connection: sqlite3.Connection, plan: Plan) -> None:
    """First everything is taken out and then put back, since two targets may have swapped their keys."""
    gone = {_key(alias.triple) for alias, _new in plan.moves} | {_key(new) for _alias, new in plan.moves}
    for table in ("alert_states", "maintenance_follow_ups"):
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})") if row[1] != "target_key"]
        names, marks = ", ".join(columns), ", ".join("?" * (len(columns) + 1))
        rows = [(_key(new), *row) for alias, new in plan.moves for row in connection.execute(
            f"SELECT {names} FROM {table} WHERE target_key = ?", (_key(alias.triple),))]
        connection.executemany(f"DELETE FROM {table} WHERE target_key = ?", [(key,) for key in gone])
        connection.executemany(f"INSERT INTO {table} (target_key, {names}) VALUES ({marks})", rows)

    moved: dict[str, list[tuple[int, str]]] = {"maintenance_spans": [], "incident_notes": [], "inspection_items": []}
    today = datetime.now().date()
    for alias, new in plan.moves:
        old_key, new_key = _key(alias.triple), _key(new)
        moved["maintenance_spans"] += [(row[0], new_key) for row in connection.execute(
            "SELECT rowid FROM maintenance_spans WHERE target_key = ? AND COALESCE(end_utc, '9') >= ?", (old_key, _utc(alias.valid_from)))]
        # The id of a note is the key of the target and the beginning of the outage.
        moved["incident_notes"] += [(row[0], f"{new_key}|{row[1]}") for row in connection.execute(
            """SELECT rowid, substr(incident_id, ?) FROM incident_notes
            WHERE substr(incident_id, 1, ?) = ? AND substr(incident_id, ?) >= ?""",
            (len(old_key) + 2, len(old_key) + 1, f"{old_key}|", len(old_key) + 2, alias.valid_from))]
        # Only the inspection of today can still go on; older ones tell how things were.
        moved["inspection_items"] += [(row[0], new_key) for row in connection.execute(
            """SELECT rowid FROM inspection_items WHERE target_key = ? AND run_id IN (
                SELECT run_id FROM inspection_runs WHERE started_at >= ? AND started_at < ?)""",
            (old_key, today.isoformat(), (today + timedelta(days=1)).isoformat()))]
    for table, column in (("maintenance_spans", "target_key"), ("incident_notes", "incident_id"), ("inspection_items", "target_key")):
        connection.executemany(f"UPDATE {table} SET {column} = 'moving' || rowid WHERE rowid = ?", [(row,) for row, _key_ in moved[table]])
        connection.executemany(f"UPDATE OR REPLACE {table} SET {column} = ? WHERE rowid = ?", [(key, row) for row, key in moved[table]])
    names = {_key(new): new for _alias, new in plan.moves}
    connection.executemany("UPDATE inspection_items SET target_name = ?, target_addr = ? WHERE rowid = ?",
                           [(*names[key][:2], row) for row, key in moved["inspection_items"]])


def assets(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every device there is or was, oldest first."""
    return [{"asset_id": row[0], **json.loads(row[1]), "created_at": row[2], "retired_at": row[3], "replaced_by": row[4]}
            for row in connection.execute("SELECT asset_id, described, created_at, retired_at, replaced_by FROM assets ORDER BY rowid")]


__all__ = ["apply", "assets", "create_tables", "last_seen", "load", "triple_of"]
