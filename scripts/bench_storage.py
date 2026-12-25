#!/usr/bin/env python3
"""Cleanup, online backup and queries while results keep coming (V4.2 R5.3).

Every scenario runs on its own copy of the same database, with the results arriving at a fixed
rate: the time of each write counts from when it was due, so waiting shows. Raw data and a summary
go to ``test-reports/<time>-bench``. Nothing of an installed program is touched.

    python scripts/bench_storage.py                      # small, about two minutes
    python scripts/bench_storage.py --days 30 --checks 300   # the sample of the acceptance test: about 3 GB for each copy

The figures say something about the computer they were measured on, and about no other.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import queue
import shutil
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.ops_reports import build_ops_report_data  # noqa: E402
from app.utils.database import MonitorDatabase  # noqa: E402

WORKERS = 8  # like the monitor
TYPES = ("ping", "ping", "tcp", "http", "snmp")


def targets(count: int) -> list[dict[str, Any]]:
    return [{"name": f"设备{n}", "address": f"10.{n // 65536}.{n // 256 % 256}.{n % 256}", "check_type": TYPES[n % len(TYPES)],
             "interval": 60, "enabled": True} for n in range(count)]


def build(path: Path, names: list[dict[str, Any]], days: float, expired_days: float) -> int:
    """``days`` of history that stays and ``expired_days`` that a cleanup has to delete."""
    database = MonitorDatabase(path)
    begin = datetime.now().replace(second=0, microsecond=0) - timedelta(days=30 + expired_days)
    minutes = [begin + timedelta(minutes=n) for n in range(int(expired_days * 1440))]
    recent = datetime.now().replace(second=0, microsecond=0) - timedelta(days=days)
    minutes += [recent + timedelta(minutes=n) for n in range(int(days * 1440))]
    with closing(sqlite3.connect(database.db_path)) as connection:
        connection.execute("PRAGMA synchronous = OFF")
        for start in range(0, len(minutes), 200):
            connection.executemany(
                """INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, check_time, detail,
                    metrics_json, error_kind, check_interval) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', ?, 60)""",
                ((t["name"], t["address"], t["check_type"], *(("down", None, "连接超时") if (n * 7 + m) % 997 == 0 else ("up", 12.5, "")),
                  moment.isoformat(timespec="seconds"), "timeout" if (n * 7 + m) % 997 == 0 else "ok")
                 for m, moment in enumerate(minutes[start:start + 200], start) for n, t in enumerate(names)))
            connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return len(minutes) * len(names)


class Load:
    """Results at a fixed rate, and what became of them."""

    def __init__(self, database: MonitorDatabase, names: list[dict[str, Any]], rate: float) -> None:
        self._database, self._names, self._rate = database, names, rate
        self._due: queue.Queue[tuple[int, float] | None] = queue.Queue()
        self.rows: list[tuple[float, float, float, str]] = []  # due, waited for a worker, until stored, error
        self.longest_queue = 0
        self.wal_peak = 0
        self._stop = threading.Event()
        self.begin = time.monotonic()
        self._threads = [threading.Thread(target=self._work) for _ in range(WORKERS)]
        self._clock = threading.Thread(target=self._arrive)

    def start(self) -> None:
        for thread in (*self._threads, self._clock):
            thread.start()

    def finish(self) -> None:
        self._stop.set()
        self._clock.join()
        for _ in self._threads:
            self._due.put(None)
        for thread in self._threads:
            thread.join()

    def _arrive(self) -> None:
        wal = self._database.db_path.with_name(self._database.db_path.name + "-wal")
        number = 0
        while not self._stop.is_set():
            due = self.begin + number / self._rate
            while (wait := due - time.monotonic()) > 0 and not self._stop.is_set():
                time.sleep(min(wait, 0.05))
                self._look(wal)
            if self._stop.is_set():
                return
            self._due.put((number, due))
            number += 1
            self._look(wal)

    def _look(self, wal: Path) -> None:
        self.longest_queue = max(self.longest_queue, self._due.qsize())
        try:
            self.wal_peak = max(self.wal_peak, wal.stat().st_size)
        except OSError:
            pass

    def _work(self) -> None:
        while (item := self._due.get()) is not None:
            number, due = item
            taken, error = time.monotonic(), ""
            try:
                self._database.save_result(self._names[number % len(self._names)], {
                    "status": "up", "latency": 1.0, "error_msg": "", "error_kind": "ok", "check_time": datetime.now().isoformat(timespec="seconds")})
            except sqlite3.Error as failure:
                error = str(failure)
            self.rows.append((due - self.begin, taken - due, time.monotonic() - due, error))


def old_cleanup(database: MonitorDatabase) -> int:
    """As it was up to v4.1.1: everything in one transaction."""
    cutoff = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
    with closing(database._connect()) as connection, connection:
        return connection.execute("DELETE FROM check_history WHERE check_time < ?", (cutoff,)).rowcount


def backup(database: MonitorDatabase) -> None:
    copy = database.db_path.with_name("backup.db")
    with closing(sqlite3.connect(database.db_path)) as source, closing(sqlite3.connect(copy)) as destination:
        source.backup(destination)
    with closing(sqlite3.connect(copy)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("the backup is damaged")
    copy.unlink()


def run(name: str, base: Path, folder: Path, args: argparse.Namespace, jobs: dict[str, Callable[[MonitorDatabase], Any]]) -> dict[str, Any]:
    path = base.with_name("run.db")
    shutil.copyfile(base, path)
    database = MonitorDatabase(path)
    database.hold_open()
    names = targets(args.checks)
    load = Load(database, names, args.rate)
    seconds: dict[str, float] = {}
    errors: dict[str, str] = {}

    def timed(job: str, work: Callable[[MonitorDatabase], Any]) -> None:
        begin = time.monotonic()
        try:
            work(database)
        except Exception as error:
            errors[job] = str(error)
        seconds[job] = round(time.monotonic() - begin, 2)
    load.start()
    time.sleep(1.0)
    threads = [threading.Thread(target=timed, args=item) for item in jobs.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    time.sleep(max(1.0, args.seconds - (time.monotonic() - load.begin)))
    load.finish()
    database.release()
    with closing(sqlite3.connect(path)) as connection:
        expired = connection.execute("SELECT COUNT(*) FROM check_history WHERE check_time < ?",
                                     ((datetime.now() - timedelta(days=30)).isoformat(timespec="seconds"),)).fetchone()[0]
        sound = connection.execute("PRAGMA quick_check").fetchone()[0]
    for old in path.parent.glob("run.db*"):
        old.unlink()
    with (folder / f"writes-{name}.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["due_s", "waited_for_worker_s", "stored_after_s", "error"])
        writer.writerows((round(a, 4), round(b, 4), round(c, 4), d) for a, b, c, d in sorted(load.rows))
    times = sorted(row[2] for row in load.rows)
    cuts = statistics.quantiles(times, n=100, method="inclusive") if len(times) > 1 else [0.0] * 99
    return {
        "scenario": name, "writes": len(times), "lost": sum(bool(row[3]) for row in load.rows),
        "p50_ms": round(cuts[49] * 1000, 1), "p95_ms": round(cuts[94] * 1000, 1), "p99_ms": round(cuts[98] * 1000, 1),
        "max_ms": round(max(times, default=0.0) * 1000, 1), "longest_queue": load.longest_queue, "wal_peak_mb": round(load.wal_peak / 1024 ** 2, 1),
        "seconds": seconds, "errors": errors, "expired_left": expired, "database": sound,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--checks", type=int, default=300)
    parser.add_argument("--days", type=float, default=1.0, help="history that stays (default 1)")
    parser.add_argument("--expired-days", type=float, default=0.5, help="history to delete (default 0.5)")
    parser.add_argument("--rate", type=float, default=0.0, help="results per second (default: every check once a minute)")
    parser.add_argument("--seconds", type=float, default=10.0, help="shortest time for each scenario")
    parser.add_argument("--only", action="append", choices=("idle", "old", "batches", "mixed"))
    parser.add_argument("--out", type=Path, default=ROOT / "test-reports")
    parser.add_argument("--work", type=Path, help="where the databases go (default: a temporary folder beside the report)")
    args = parser.parse_args()
    args.rate = args.rate or args.checks / 60
    folder = args.out / f"{datetime.now():%Y%m%d-%H%M%S}-bench"
    folder.mkdir(parents=True)
    names = targets(args.checks)

    def dashboards(database: MonitorDatabase) -> None:
        for _ in range(10):
            database.get_dashboard_snapshot(names)
            time.sleep(0.5)

    def cleanup(database: MonitorDatabase) -> None:
        database.cleanup_history(30)
    scenarios: dict[str, dict[str, Callable[[MonitorDatabase], Any]]] = {
        "idle": {}, "old": {"cleanup": old_cleanup}, "batches": {"cleanup": cleanup},
        "mixed": {"cleanup": cleanup, "backup": backup, "dashboard": dashboards,
                  "report": lambda database: build_ops_report_data(database, names, days=30)},
    }
    with tempfile.TemporaryDirectory(prefix="bench-", dir=args.work or folder) as work:
        base = Path(work) / "base.db"
        begin = time.monotonic()
        rows = build(base, targets(args.checks), args.days, args.expired_days)
        size = base.stat().st_size
        print(f"{rows} 条，{size / 1024 ** 2:.0f} MB，生成用时 {time.monotonic() - begin:.0f} 秒", flush=True)
        results = []
        for name, jobs in scenarios.items():
            if args.only and name not in args.only:
                continue
            results.append(run(name, base, folder, args, jobs))
            print(json.dumps(results[-1], ensure_ascii=False), flush=True)
    summary = {
        "created_at": datetime.now().isoformat(timespec="seconds"), "rows": rows, "database_mb": round(size / 1024 ** 2), "checks": args.checks,
        "rate_per_second": args.rate, "expired_days": args.expired_days, "days": args.days,
        "machine": {"system": platform.platform(), "processors": os.cpu_count(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
        "results": results,
    }
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"# 存储压测 {summary['created_at']}", "",
             f"{rows} 条记录，{summary['database_mb']} MB；每秒 {args.rate:g} 条新结果；{summary['machine']}", "",
             "| 场景 | 清理(秒) | 写入数 | 丢样 | P50(ms) | P95 | P99 | 最长 | 最长队列 | WAL(MB) |", "|" + "---|" * 10]
    lines += [f"| {r['scenario']} | {r['seconds'].get('cleanup', '-')} | {r['writes']} | {r['lost']} | {r['p50_ms']} | {r['p95_ms']} | {r['p99_ms']} "
              f"| {r['max_ms']} | {r['longest_queue']} | {r['wal_peak_mb']} |" for r in results]
    (folder / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"结果：{folder}")
    return 1 if any(r["errors"] or r["database"] != "ok" or r["scenario"] in ("batches", "mixed") and (r["lost"] or r["expired_left"]) for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
