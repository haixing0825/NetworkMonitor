"""Expired history goes in short batches, and checks go on meanwhile (V4.2 R5.1)."""
from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.monitor import MonitorEngine
from app.utils import history_cleanup
from app.utils.database import MonitorDatabase

SW = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "interval": 60, "enabled": True}


def ago(days: float) -> str:
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


class CleanupCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = MonitorDatabase(Path(folder.name) / "monitor.db")

    def _sql(self, sql: str, *rows: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.db.db_path)) as con, con:
            if rows:
                con.executemany(sql, rows)
                return []
            return con.execute(sql).fetchall()

    def _history(self, *days: float) -> None:
        self._sql("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) VALUES ('SW1', 'a', 'ping', 'up', ?)",
                  *[(ago(day),) for day in days])

    def _run(self, name: str, days: float, items: int) -> None:
        self._sql("INSERT INTO inspection_runs (run_id, inspection_type, started_at, status, target_count) VALUES (?, 'website', ?, 'finished', ?)",
                  (name, ago(days), items))
        self._items(name, items)

    def _items(self, run: str, count: int) -> None:
        self._sql("INSERT INTO inspection_items (run_id, target_key, target_name, target_addr, check_type, status) VALUES (?, ?, 'n', 'a', 'http', 'up')",
                  *[(run, f"k{n}") for n in range(count)])

    def _count(self, table: str) -> int:
        return int(self._sql(f"SELECT COUNT(*) FROM {table}")[0][0])


class CleanupTests(CleanupCase):
    def test_only_what_is_older_goes(self) -> None:
        self._history(*[40] * 12_000, 30.01, 29.99, 1)
        self._run("old", 40, 3)
        self._run("new", 1, 2)
        self.assertEqual(self.db.cleanup_history(30), 12_002)
        self.assertEqual((self._count("check_history"), self._count("inspection_runs"), self._count("inspection_items")), (2, 1, 2))
        status = self.db.cleanup_status()
        self.assertEqual((status["complete"], status["removed"], status["error"]), (True, 12_002, ""))
        self.assertEqual(status["cutoff"][:10], ago(30)[:10])

    def test_stopped_and_continued(self) -> None:
        self._history(*[40 + n / 10_000 for n in range(12_000)], 1)
        looks = iter([False, True])
        removed = self.db.cleanup_history(30, stop=lambda: next(looks, True))
        self.assertTrue(0 < removed <= 5_000)
        self.assertEqual(self.db.cleanup_status()["complete"], False)
        # the oldest went first: what is left has no hole
        left = self._sql("SELECT check_time FROM check_history ORDER BY check_time")
        self.assertEqual((len(left), left[0][0] > ago(41.2)), (12_001 - removed, True))
        self.assertEqual(self.db.cleanup_history(30), 12_000 - removed)
        self.assertEqual(self._count("check_history"), 1)

    def test_a_run_and_its_items_go_together(self) -> None:
        for n in range(6):
            self._run(f"r{n}", 40 + n, 2_000)
        self._run("new", 1, 2)
        self._items("gone", 7)  # left behind by an older version
        broken: list[Any] = []
        real = history_cleanup.pause

        def between(seconds: float) -> None:
            broken.extend(self._sql("SELECT run_id FROM inspection_runs r WHERE target_count <> (SELECT COUNT(*) FROM inspection_items i WHERE i.run_id = r.run_id)"))
            broken.extend(self._sql("SELECT run_id FROM inspection_items WHERE run_id <> 'gone' AND run_id NOT IN (SELECT run_id FROM inspection_runs)"))
            real(0)
        with mock.patch.object(history_cleanup, "pause", side_effect=between) as pause:
            self.db.cleanup_history(30)
        self.assertGreater(pause.call_count, 2)
        self.assertEqual((broken, self._count("inspection_runs"), self._count("inspection_items")), ([], 1, 2))

    def test_checks_go_on_meanwhile(self) -> None:
        self._sql("""INSERT INTO check_history (target_name, target_addr, check_type, status, check_time)
            WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 60000)
            SELECT 'SW' || (i % 300), 'a', 'ping', 'up', '2020-01-01T00:00:00' FROM n""")
        done, waits = threading.Event(), []

        def write() -> None:
            while not done.is_set():
                begin = time.monotonic()
                self.db.save_result(SW, {"status": "up", "latency": 1.0, "check_time": ago(0)})
                waits.append(time.monotonic() - begin)
                time.sleep(0.05)
        threads = [threading.Thread(target=write) for _ in range(2)]
        for thread in threads:
            thread.start()
        removed = self.db.cleanup_history(30)
        done.set()
        for thread in threads:
            thread.join()
        self.assertEqual((removed, self._count("check_history")), (60_000, len(waits)))
        self.assertLess(max(waits), 2.5)  # half of what makes a result get lost

    def test_what_a_batch_needs_is_read_before_its_turn(self) -> None:
        """On a hard disk each page takes some 10 ms, and a batch needs one per target in every index:
        read during the batch, that is longer than a check may wait for storing its result."""
        self._history(40)
        self._run("r", 40, 1)
        self._sql("DELETE FROM notification_log")
        held, before = [False], []

        class Turn:
            def __enter__(self) -> None:
                held[0] = True

            def __exit__(self, *_error: object) -> None:
                held[0] = False
        with closing(sqlite3.connect(self.db.db_path)) as con:
            con.set_trace_callback(lambda sql: before.append(sql) if not held[0] and sql.lstrip().startswith("SELECT") else None)
            history_cleanup.Cleanup(con, history_cleanup.Limits.of(30), lambda: False, Turn()).run()
            con.set_trace_callback(None)
            plans = [row[3] for sql in before for row in con.execute("EXPLAIN QUERY PLAN " + sql)]
            for table in ("check_history", "inspection_items"):
                for (_n, index, *_rest) in con.execute(f"PRAGMA index_list({table})").fetchall():
                    self.assertTrue(any(index in plan.split() for plan in plans), f"{index} not in {plans}")
            for index in ("idx_history_time", "idx_inspection_items_status"):  # the rows as well
                self.assertTrue(any(f"USING INDEX {index}" in plan for plan in plans), index)

    def test_no_turn_without_anything_to_delete(self) -> None:
        """Looking for items without an inspection reads all of them."""
        self._history(1)
        self._run("r", 1, 5)
        turn = mock.MagicMock()
        with closing(sqlite3.connect(self.db.db_path)) as con:
            self.assertTrue(history_cleanup.Cleanup(con, history_cleanup.Limits.of(30), lambda: False, turn).run())
        turn.__enter__.assert_not_called()

    def test_each_batch_has_its_turn_and_a_pause_as_long(self) -> None:
        self._history(*[40] * 6_000)
        pauses, taken = [], []
        real = self.db._turn.locked

        def slow(*_args: object) -> int:
            taken.append(real())
            time.sleep(0.05)
            return 1
        connect = self.db._connect

        def connected() -> sqlite3.Connection:
            con = connect()
            con.create_function("slow", 0, slow)
            return con
        self._sql("CREATE TRIGGER slow AFTER DELETE ON check_history WHEN old.id % 3000 = 0 BEGIN SELECT slow(); END")
        with mock.patch.object(self.db, "_connect", connected), mock.patch.object(history_cleanup, "pause", side_effect=pauses.append):
            self.assertEqual(self.db.cleanup_history(30), 6_000)
        self.assertEqual(set(taken), {True})
        self.assertGreaterEqual(sum(pauses), 0.1)

    def test_the_wal_starts_anew(self) -> None:
        """Else it holds all batches at the end, and whoever writes next has to clear it away."""
        self._history(*[40] * 60_000)
        self.db.hold_open()
        self.addCleanup(self.db.release)
        wal, sizes = self.db.db_path.with_name("monitor.db-wal"), []
        real = history_cleanup.pause

        def between(_seconds: float) -> None:
            sizes.append(wal.stat().st_size)
            real(0)
        with mock.patch.object(history_cleanup, "pause", side_effect=between):
            self.db.cleanup_history(30)
        self.assertGreaterEqual(len(sizes), 12)
        self.assertLess(sizes[-1], 2 * sizes[0])

    def test_batches_get_smaller_on_a_slow_disk(self) -> None:
        sizes = []
        size = history_cleanup.BATCH_ROWS
        for seconds in (1.0, 1.0, 0.12, 0.01, 0.01, 0.01):
            size = history_cleanup.next_batch_size(size, seconds)
            sizes.append(size)
        self.assertEqual(sizes, [2_500, 1_250, 1_250, 2_500, 5_000, 5_000])
        self.assertEqual(history_cleanup.next_batch_size(300, 9.0), history_cleanup.BATCH_MIN)

    def test_two_at_once(self) -> None:
        self._history(40)
        inner: list[int] = []
        with mock.patch.object(history_cleanup, "pause", side_effect=lambda _s: inner.append(self.db.cleanup_history(30))):
            self.assertEqual(self.db.cleanup_history(30), 1)
        self.assertEqual(set(inner), {0})

    def test_failure_is_on_record(self) -> None:
        self._history(40)
        self._sql("CREATE TRIGGER no BEFORE DELETE ON check_history BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END")
        with self.assertRaises(sqlite3.Error):
            self.db.cleanup_history(30)
        status = self.db.cleanup_status()
        self.assertEqual((status["complete"], status["error"]), (False, "disk I/O error"))
        self._sql("DROP TRIGGER no")
        self.assertEqual(self.db.cleanup_history(30), 1)

    def test_failure_to_begin_is_on_record(self) -> None:
        with mock.patch.object(history_cleanup.Cleanup, "__init__", side_effect=sqlite3.OperationalError("unable to open")), \
                self.assertRaises(sqlite3.Error):
            self.db.cleanup_history(30)
        status = self.db.cleanup_status()
        self.assertEqual((bool(status["finished"]), status["error"]), (True, "unable to open"))


class BenchTests(unittest.TestCase):
    def test_small_run(self) -> None:
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as out:
            done = subprocess.run(
                [sys.executable, "-B", str(root / "scripts" / "bench_storage.py"), "--checks", "20", "--days", "0.05", "--expired-days", "0.05",
                 "--rate", "20", "--seconds", "1", "--only", "batches", "--only", "mixed", "--out", out],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=100, check=False)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            (folder,) = Path(out).iterdir()
            self.assertEqual(sorted(path.name for path in folder.iterdir()), ["summary.json", "summary.md", "writes-batches.csv", "writes-mixed.csv"])
            results = json.loads((folder / "summary.json").read_text(encoding="utf-8"))["results"]
            self.assertEqual([(r["lost"], r["expired_left"], r["writes"] > 20) for r in results], [(0, 0, True)] * 2)


class _Alert:
    settings = {"history_retention_days": 30}


class EngineTests(CleanupCase):
    def _engine(self, **more: Any) -> MonitorEngine:
        engine = MonitorEngine([], self.db, _Alert(), queue.Queue(), logging.getLogger("test"), **more)  # type: ignore[arg-type]
        self.addCleanup(engine.shutdown)
        return engine

    def test_at_the_start_without_waiting_for_it(self) -> None:
        entered, leave = threading.Event(), threading.Event()

        def slow(_days: int, *, stop: Any) -> int:
            entered.set()
            while not stop() and not leave.wait(0.01):
                pass
            return 0
        with mock.patch.object(self.db, "cleanup_history", side_effect=slow):
            engine = self._engine(clean_at_start=True)
            engine.start()
            self.assertTrue(entered.wait(5))
            beats = engine.heartbeats
            time.sleep(0.8)
            self.assertGreater(engine.heartbeats, beats)
            began = time.monotonic()
            engine.shutdown()
            thread = engine._cleanup_thread
            assert thread is not None
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - began, 3)

    def test_again_soon_after_a_failure(self) -> None:
        engine = self._engine()
        with mock.patch.object(self.db, "cleanup_history", side_effect=sqlite3.OperationalError("database or disk is full")), \
                self.assertLogs("test", "ERROR"):
            engine._run_cleanup()
        self.assertLess(engine._next_cleanup - time.monotonic(), 3601)


if __name__ == "__main__":
    unittest.main()
