"""Builds a schema-v3 monitor.db exactly as NetworkMonitor v4.1.1 left it on disk."""
from __future__ import annotations

import sqlite3
from pathlib import Path

V3_SCHEMA = (
    """CREATE TABLE check_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_name TEXT NOT NULL,
        target_addr TEXT NOT NULL,
        check_type TEXT NOT NULL,
        status TEXT NOT NULL,
        latency REAL,
        error_msg TEXT,
        check_time TEXT NOT NULL,
        detail TEXT,
        metrics_json TEXT
    )""",
    "CREATE INDEX idx_history_time ON check_history(check_time)",
    "CREATE INDEX idx_history_target_latest ON check_history(target_name, target_addr, check_type, id DESC)",
    "CREATE INDEX idx_history_target_time ON check_history(target_name, target_addr, check_type, check_time)",
    """CREATE TABLE inspection_runs (
        run_id TEXT PRIMARY KEY, inspection_type TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, status TEXT NOT NULL, target_count INTEGER NOT NULL
    )""",
    """CREATE TABLE inspection_items (
        run_id TEXT NOT NULL, target_key TEXT NOT NULL, target_name TEXT NOT NULL,
        target_addr TEXT NOT NULL, check_type TEXT NOT NULL, status TEXT NOT NULL,
        latency REAL, error_msg TEXT, detail TEXT, check_time TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, target_key),
        FOREIGN KEY (run_id) REFERENCES inspection_runs(run_id)
    )""",
    "CREATE INDEX idx_inspection_started ON inspection_runs(inspection_type, started_at DESC)",
    "CREATE INDEX idx_inspection_items_status ON inspection_items(run_id, status)",
    """CREATE TABLE alert_states (
        target_key TEXT PRIMARY KEY, failures INTEGER NOT NULL, alerted INTEGER NOT NULL,
        last_alert TEXT, updated_at TEXT NOT NULL
    )""",
    "CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE incident_notes (incident_id TEXT PRIMARY KEY, resolution TEXT NOT NULL, updated_at TEXT NOT NULL)",
)


def create_v3_database(path: Path, *, history_rows: int = 1000) -> None:
    """A WAL-mode v3 database: history rows, 3 inspection runs x 3 items, 2 alert states."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA journal_mode = WAL")
        for statement in V3_SCHEMA:
            con.execute(statement)
        con.executemany(
            "INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, "
            "check_time, detail, metrics_json) VALUES (?, ?, 'ping', ?, ?, ?, ?, '', '')",
            [
                (f"SW{i % 7}", f"10.0.0.{i % 7}", "up" if i % 5 else "down", 1.0 + i % 9,
                 "" if i % 5 else "timeout", f"2026-12-{1 + i % 20:02d}T{i % 24:02d}:00:00")
                for i in range(history_rows)
            ],
        )
        for run in range(3):
            run_id = f"run-{run}"
            con.execute(
                "INSERT INTO inspection_runs VALUES (?, 'daily', ?, ?, 'completed', 3)",
                (run_id, f"2026-12-1{run}T08:00:00", f"2026-12-1{run}T08:01:00"),
            )
            for item in range(3):
                con.execute(
                    "INSERT INTO inspection_items VALUES (?, ?, ?, '10.0.0.1', 'ping', 'up', 1.0, '', '', ?, 1)",
                    (run_id, f"SW{item}|10.0.0.1|ping", f"SW{item}", f"2026-12-1{run}T08:00:30"),
                )
        con.executemany(
            "INSERT INTO alert_states VALUES (?, ?, ?, NULL, '2026-12-20T10:00:00')",
            [("SW1|10.0.0.1|ping", 3, 1), ("SW2|10.0.0.2|ping", 1, 0)],
        )
        con.execute("INSERT INTO app_state VALUES ('schema_version', '3', '2026-12-01T00:00:00')")
        con.execute("PRAGMA user_version = 3")
        con.commit()
    finally:
        con.close()
