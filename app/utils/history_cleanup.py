"""Expired history is deleted in short transactions, with room for the checks between them (V4.2 R5.1).

One transaction for everything keeps every check from storing its result until it is over, and a
result that waits for longer than the busy timeout is lost. Here each batch is complete in itself:
the oldest rows go first, an inspection goes together with its items, and whenever this is cut short
the next run simply goes on with what is left.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

BATCH_ROWS = 5_000
BATCH_MIN = 250
SLOW_SECONDS, FAST_SECONDS = 0.2, 0.05  # a batch that took longer is followed by a smaller one
PAUSE_SECONDS = 0.01

# What deleting will need, read before the turn: the rows themselves and their place in every index.
# On a hard disk a page that is not in memory takes some 10 ms, and the results of 300 targets are in
# as many places of an index. Read during the batch, that is longer than a check waits for its turn.
_HISTORY_AHEAD = """SELECT COUNT(*) FROM (
        SELECT id, target_name AS n, target_addr AS a, check_type AS c, check_time AS t, latency
        FROM check_history WHERE check_time < ? ORDER BY check_time LIMIT ?) x
    WHERE EXISTS (SELECT 1 FROM check_history INDEXED BY idx_history_target_time
            WHERE target_name = x.n AND target_addr = x.a AND check_type = x.c AND check_time = x.t)
        AND EXISTS (SELECT 1 FROM check_history INDEXED BY idx_history_target_latest
            WHERE target_name = x.n AND target_addr = x.a AND check_type = x.c AND id = x.id)"""
_ITEMS_AHEAD = """SELECT TOTAL(latency), (SELECT COUNT(target_key) FROM inspection_items WHERE run_id = r.run_id AND target_key > '')
    FROM inspection_items r INDEXED BY idx_inspection_items_status WHERE run_id = ?"""


def next_batch_size(size: int, seconds: float) -> int:
    if seconds > SLOW_SECONDS:
        return max(BATCH_MIN, size // 2)
    return min(BATCH_ROWS, size * 2) if seconds < FAST_SECONDS else size


def pause(seconds: float) -> None:
    time.sleep(seconds)


@dataclass(frozen=True)
class Limits:
    local: str  # like ``check_time``
    utc: str

    @classmethod
    def of(cls, retention_days: int) -> Limits:
        back = timedelta(days=retention_days)
        return cls((datetime.now() - back).isoformat(timespec="seconds"),
                   (datetime.now(timezone.utc) - back).strftime("%Y-%m-%dT%H:%M:%SZ"))


class Cleanup:
    """One run. ``removed`` counts results and inspections."""

    def __init__(self, connection: sqlite3.Connection, limits: Limits, stop: Callable[[], bool],
                 turn: AbstractContextManager[Any]) -> None:
        """``turn``: held for each transaction; whoever else writes waits for it and not for SQLite,
        which only looks again at intervals and lets some wait for very long."""
        self._connection, self._limits, self._stop, self._turn = connection, limits, stop, turn
        # A power cut may bring back the last batches, no more than that. Waiting for the disk after
        # each would take several times as long as deleting.
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA wal_autocheckpoint = 0")  # ``_batch`` does it
        self._size = BATCH_ROWS
        self.removed = 0

    def run(self) -> bool:
        """False if it was stopped before the end."""
        local, utc = (self._limits.local,), (self._limits.utc,)
        return (self._rows("check_history", "id", "check_time < ? ORDER BY check_time", local, count=True)
                and self._inspections()
                and self._rows("inspection_items", "rowid", "run_id NOT IN (SELECT run_id FROM inspection_runs)", ())
                and self._rows("maintenance_spans", "rowid", "end_utc < ? AND running = 0", utc)
                and self._rows("notification_log", "id", "sent_at < ?", local)
                and self._snmp_inspections())

    def _snmp_inspections(self) -> bool:
        from app.utils.database import cleanup_snmp_inspections  # database imports Cleanup

        # Each run already has its own retention period folded into purge_after, in local time.
        self.removed += cleanup_snmp_inspections(
            self._connection, datetime.now().isoformat(timespec="seconds"),
            batch_limit=200, stop=self._stop, turn=self._turn)
        return not self._stop()

    def _rows(self, table: str, key: str, where: str, params: tuple[str, ...], *, count: bool = False) -> bool:
        ahead = _HISTORY_AHEAD if count else f"SELECT COUNT(*) FROM (SELECT {key} FROM {table} WHERE {where} LIMIT ?)"
        while not self._stop():
            size = self._size
            if not self._connection.execute(ahead, (*params, size)).fetchone()[0]:
                return True
            gone = self._batch(lambda size=size: self._connection.execute(  # type: ignore[misc]
                f"DELETE FROM {table} WHERE {key} IN (SELECT {key} FROM {table} WHERE {where} LIMIT ?)", (*params, size)).rowcount)
            self.removed += gone if count else 0
            if gone < size:
                return True
        return False

    def _inspections(self) -> bool:
        while not self._stop():
            runs = self._connection.execute(
                """SELECT run_id, (SELECT COUNT(*) FROM inspection_items i WHERE i.run_id = r.run_id)
                FROM inspection_runs r WHERE started_at < ? ORDER BY started_at LIMIT 500""", (self._limits.local,)).fetchall()
            if not runs:
                return True
            batch: list[tuple[str]] = []
            rows = 0
            for run, items in runs:
                batch.append((run,))
                rows += 1 + items
                self._connection.execute(_ITEMS_AHEAD, (run,)).fetchall()
                if rows >= self._size:
                    break
            self._batch(lambda batch=batch: self._inspection_batch(batch))  # type: ignore[misc]
            self.removed += len(batch)
        return False

    def _inspection_batch(self, runs: list[tuple[str]]) -> int:
        self._connection.executemany("DELETE FROM inspection_items WHERE run_id = ?", runs)
        self._connection.executemany("DELETE FROM inspection_runs WHERE run_id = ?", runs)
        return len(runs)

    def _batch(self, delete: Callable[[], int]) -> int:
        # Bring everything from the WAL into the database here, where nobody waits. Otherwise the
        # next check that stores its result would have to do it for all batches so far. Once more
        # right before the batch: the WAL starts anew only if nothing at all is left to bring over,
        # and else it grows and every commit gets slower.
        self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        with self._turn:
            self._connection.execute("BEGIN IMMEDIATE")
            begin = time.monotonic()  # waiting for others is not the disk's fault
            with self._connection:
                gone = delete()
                seconds = time.monotonic() - begin  # without the commit: its time has little to do with the size
        self._size = next_batch_size(self._size, seconds)
        self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        if gone:
            # Whoever waits for the database looks again at intervals. If it were nearly always
            # taken they could miss every gap, so it is free for as long as it was taken.
            pause(max(PAUSE_SECONDS, seconds))
        return gone
