#!/usr/bin/env python3
"""Runs the real monitor under the load of the acceptance test for capacity and stability (V4.2 R5.3).

300 checks once a minute (ping 120, TCP 60, HTTP 60, SNMP 60) against servers inside this program,
30 days of history, 10 read-only sessions that refresh every 10 seconds, and from time to time a
30-day report, an online backup and a cleanup together. The first minute, the normal phase and a
phase with faults after it are counted apart. No message leaves the computer and no installed program is touched.

    python scripts/soak_g5.py --hours 72                       # the acceptance run, on the reference computer
    python scripts/soak_g5.py --minutes 5 --fault-minutes 2 --history-days 1    # a try

Needs about 3 GB for 30 days of history (the online backup as much again), the ping command and
free loopback addresses. Raw data and the summary: ``test-reports/<time>-soak``.
"""
from __future__ import annotations

import argparse
import csv
import http.client
import http.server
import json
import logging
import os
import platform
import socket
import socketserver
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import bench_storage  # noqa: E402
from app.core.assembly import build_monitor_core  # noqa: E402
from app.core.ops_reports import build_ops_report_data  # noqa: E402
from app.utils.config import DEFAULT_SETTINGS, ConfigManager  # noqa: E402
from app.web.servers import DualWebServerManager  # noqa: E402

SHARES = (("ping", 0.4), ("tcp", 0.2), ("http", 0.2), ("snmp", 0.2))
# The limits of the acceptance test, for the normal phase
COMPLETION, DELAY_P95, OVERVIEW_P95 = 0.999, 5.0, 2.0
DELAY_MAX = 60.0  # one interval: a scheduler that stood still does not show in the 95th percentile of days
UP = 0.99  # the devices are on this computer; fewer, and some kind of check does not work here
START = 55.0  # seconds; at the start all checks are due at once and nothing is cached. Counted apart.


class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_HEAD = do_GET

    def log_message(self, *_args: Any) -> None:
        pass


class Devices:
    """What is checked: a web server, a TCP port and an SNMP agent, which can be switched off."""

    def __init__(self) -> None:
        self.faulty = threading.Event()
        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
        self.tcp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), socketserver.BaseRequestHandler)
        self.snmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.snmp.bind(("127.0.0.1", 0))
        for work in (self.http.serve_forever, self.tcp.serve_forever, self._agent):
            threading.Thread(target=work, daemon=True).start()

    def _agent(self) -> None:
        """Knows ``sysUpTime`` and gives a name for everything else; a walk ends at once."""
        from pyasn1.codec.ber import decoder, encoder
        from pysnmp.proto.api import v2c

        while True:
            data, sender = self.snmp.recvfrom(65535)
            if self.faulty.is_set():
                continue  # silence: the slow kind of failure
            try:
                request, _rest = decoder.decode(data, asn1Spec=v2c.Message())
                pdu = v2c.apiMessage.getPDU(request)
                answer = v2c.apiMessage.getResponse(request)
                walk = not pdu.isSameTypeWith(v2c.GetRequestPDU())
                v2c.apiPDU.setVarBinds(v2c.apiMessage.getPDU(answer), [
                    (oid, v2c.EndOfMibView() if walk else v2c.TimeTicks(int(time.monotonic() * 100)) if str(oid).startswith("1.3.6.1.2.1.1.3")
                     else v2c.OctetString("soak")) for oid, _value in v2c.apiPDU.getVarBinds(pdu)])
                self.snmp.sendto(encoder.encode(answer), sender)
            except Exception as error:
                print(f"SNMP agent: {error}", file=sys.stderr)

    def targets(self, count: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        web, port = (server.server_address[1] for server in (self.http, self.tcp))
        for kind, share in SHARES:
            for n in range(round(count * share)):
                address = {"ping": f"127.0.{1 + n // 250}.{1 + n % 250}", "tcp": f"127.0.0.1:{port}",
                           "http": f"http://127.0.0.1:{web}/{n}", "snmp": "127.0.0.1"}[kind]
                found.append({"name": f"{kind}-{n}", "address": address, "check_type": kind, "interval": 60, "enabled": True,
                              **({"snmp_port": self.snmp.getsockname()[1]} if kind == "snmp" else {})})
        return found

    def break_some(self) -> None:
        """The TCP port refuses, the SNMP agent is silent."""
        self.faulty.set()
        self.tcp.shutdown()
        self.tcp.server_close()


class Measure:
    """When each check was planned, begun and stored; writes every line at once, the run may be long."""

    def __init__(self, folder: Path, core: Any) -> None:
        self.phase = "start"
        self.lost = 0
        self.checks: dict[str, list[float]] = {}  # phase -> delays
        self.up: dict[str, int] = {}
        self.memory: list[float] = []
        self.expected: dict[str, int] = {}
        self.overview: dict[str, list[float]] = {}
        self.failed_requests: dict[str, int] = {}
        self._planned: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()
        self._files = {name: (folder / f"{name}.csv").open("w", newline="", encoding="utf-8", buffering=1) for name in ("checks", "overview", "process")}
        self._csv = {name: csv.writer(file) for name, file in self._files.items()}
        self._csv["checks"].writerow(["time", "phase", "type", "delay_s", "took_s", "status"])
        self._csv["overview"].writerow(["time", "phase", "took_s", "status"])
        self._csv["process"].writerow(["time", "phase", "memory_mb", "threads", "wal_mb", "database_mb"])
        engine, key_of = core.monitor, core.database.target_key
        find_due, run_checker, lost = engine._due, engine._run_checker, core.runtime.storage.lost

        def due(now: float) -> list[dict[str, Any]]:
            plan = dict(engine._next_run)
            targets: list[dict[str, Any]] = find_due(now)
            with self._lock:
                for target in targets:
                    key = key_of(target)
                    self._planned[key] = plan.get(key, now), self.phase
                    self.expected[self.phase] = self.expected.get(self.phase, 0) + 1
            return targets

        def checked(target: dict[str, Any]) -> dict[str, Any]:
            begin = time.monotonic()
            with self._lock:
                planned, phase = self._planned.pop(key_of(target), (begin, self.phase))
            result = run_checker(target)
            with self._lock:
                self.checks.setdefault(phase, []).append(begin - planned)
                self.up[phase] = self.up.get(phase, 0) + (result.get("status") == "up")
                self._csv["checks"].writerow([_now(), phase, target["check_type"], round(begin - planned, 3), round(time.monotonic() - begin, 3), result.get("status")])
            return dict(result)

        def was_lost(error: str) -> None:
            self.lost += 1
            lost(error)
        engine._due, engine._run_checker, core.runtime.storage.lost = due, checked, was_lost

    def request(self, seconds: float, status: int) -> None:
        with self._lock:
            self.overview.setdefault(self.phase, []).append(seconds)
            self.failed_requests[self.phase] = self.failed_requests.get(self.phase, 0) + (status != 200)
            self._csv["overview"].writerow([_now(), self.phase, round(seconds, 3), status])

    def process(self, database: Path) -> None:
        wal = database.with_name(database.name + "-wal")
        with self._lock:
            memory = _memory_mb()
            if self.phase == "normal" and memory:
                self.memory.append(memory)
            self._csv["process"].writerow([_now(), self.phase, memory, threading.active_count(),
                                           round(wal.stat().st_size / 1024 ** 2, 1) if wal.exists() else 0, round(database.stat().st_size / 1024 ** 2)])

    def close(self) -> None:
        with self._lock:
            for file in self._files.values():
                file.close()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _memory_mb() -> float | None:
    try:
        return round(int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1024 ** 2, 1)
    except (OSError, ValueError, AttributeError):
        return None  # Windows: see the task manager


def _p95(values: list[float]) -> float:
    return round(statistics.quantiles(values, n=100, method="inclusive")[94], 3) if len(values) > 1 else round(sum(values), 3)


def judge(*, interrupted: bool, checks: int, normal: float, due: int, delays: list[float], up: int, overview: list[float],
          failed_requests: int, heavy: list[dict[str, float]], lost: int, stored: int, done: int, sound: str,
          errors: list[str]) -> dict[str, bool]:
    """The normal phase decides. ``due``: what the scheduler handed out. What it should have handed
    out follows from the time alone, in whole rounds, for the phase cuts one of them."""
    expected = max(due, checks * int((normal - 5) // 60), 1)
    return {
        "finished": not interrupted,
        "completion": len(delays) / expected >= COMPLETION, "up": up >= UP * max(1, len(delays)),
        "delay": _p95(delays) <= DELAY_P95, "delay_max": max(delays, default=0.0) <= DELAY_MAX,
        "overview": bool(overview) and _p95(overview) <= OVERVIEW_P95 and not failed_requests,
        "heavy_work": any({"report", "backup", "cleanup"} <= took.keys() for took in heavy),
        "nothing_lost": lost == 0 and stored == done, "database": sound == "ok", "no_errors": not errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hours", type=float, default=0.0)
    parser.add_argument("--minutes", type=float, default=0.0)
    parser.add_argument("--fault-minutes", type=float, default=0.0, help="how long the faults last (default: a tenth of the normal phase)")
    parser.add_argument("--checks", type=int, default=300)
    parser.add_argument("--sessions", type=int, default=10)
    parser.add_argument("--history-days", type=float, default=30.0)
    parser.add_argument("--heavy-every", type=float, default=30.0, help="minutes between report, backup and cleanup (default 30)")
    parser.add_argument("--out", type=Path, default=ROOT / "test-reports")
    args = parser.parse_args()
    normal = args.hours * 3600 + args.minutes * 60 or 600.0
    faults = args.fault_minutes * 60 or normal / 10
    folder = args.out / f"{datetime.now():%Y%m%d-%H%M%S}-soak"
    folder.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="soak-", dir=folder, ignore_cleanup_errors=True) as work:
        summary = soak(args, Path(work), folder, normal, faults)
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"结果：{folder}")
    return 0 if summary["passed"] else 1


def soak(args: argparse.Namespace, root: Path, folder: Path, normal: float, faults: float) -> dict[str, Any]:
    config = ConfigManager(root)
    config.ensure_files()
    devices = Devices()
    with closing(socket.create_server(("127.0.0.1", 0))) as probe:
        port = probe.getsockname()[1]
    config.save_targets(devices.targets(args.checks))
    targets = config.load_targets()
    config.save_settings({**DEFAULT_SETTINGS, "web_dashboard_enabled": True, "web_dashboard_port": port, "daily_report_enabled": False, "log_level": "WARNING"})
    print(f"生成 {args.history_days:g} 天历史…", flush=True)
    rows = bench_storage.build(root / "data" / "monitor.db", targets, args.history_days, 0.0)
    core = build_monitor_core(config)
    logging.getLogger().handlers = [handler for handler in logging.getLogger().handlers if isinstance(handler, logging.FileHandler)]
    measure = Measure(folder, core)
    servers = DualWebServerManager(core.runtime, on_show_window=lambda: None, logger=core.logger, static_dir=root)
    ok, message = servers.apply_lan_settings(core.settings)
    if not ok:
        raise RuntimeError(message)
    stop = threading.Event()
    errors: list[str] = []
    heavy: list[dict[str, float]] = []

    def session(number: int) -> None:
        stop.wait(number * 10 / args.sessions)
        while not stop.is_set():
            begin, status = time.monotonic(), 0
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as connection:
                    connection.request("GET", "/api/overview")
                    response = connection.getresponse()
                    response.read()
                    status = response.status
            except OSError:
                pass
            measure.request(time.monotonic() - begin, status)
            stop.wait(max(0.0, 10 - (time.monotonic() - begin)))

    def heavy_work() -> None:
        jobs = {"report": lambda: build_ops_report_data(core.database, core.monitor.targets, days=30),
                "backup": lambda: bench_storage.backup(core.database), "cleanup": lambda: core.database.cleanup_history(30, stop=stop.is_set)}
        while not stop.wait(min(args.heavy_every * 60, normal / 3)):
            took: dict[str, float] = {}

            def timed(name: str, took: dict[str, float] = took) -> None:
                begin = time.monotonic()
                try:
                    jobs[name]()
                except Exception as error:
                    errors.append(f"{_now()} {name}: {error}")
                took[name] = round(time.monotonic() - begin, 1)
            threads = [threading.Thread(target=timed, args=(name,)) for name in jobs]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            heavy.append(took)

    def watch() -> None:
        while not stop.is_set():
            measure.process(core.database.db_path)
            stop.wait(60)
    threads = [threading.Thread(target=session, args=(n,)) for n in range(args.sessions)] + [threading.Thread(target=heavy_work), threading.Thread(target=watch)]
    begin = datetime.now()
    core.runtime.start_background()
    core.monitor.start()
    for thread in threads:
        thread.start()
    interrupted, since, lasted = False, 0.0, 0.0
    try:
        time.sleep(START)
        measure.phase, since = "normal", time.monotonic()
        time.sleep(normal)
        measure.phase, lasted = "faults", time.monotonic() - since
        devices.break_some()
        time.sleep(faults)
    except KeyboardInterrupt:
        interrupted = True
        lasted = lasted or (time.monotonic() - since if since else 0.0)
        print("提前结束，本次结果不算通过", flush=True)
    stop.set()
    for thread in threads:
        thread.join()
    core.monitor._due = lambda _now: []  # nothing new, but what is due still gets its turn
    deadline = time.monotonic() + 120
    while core.monitor.health()["in_flight"] and time.monotonic() < deadline:
        time.sleep(0.2)
    time.sleep(1)
    core.monitor.shutdown()
    servers.stop_all()
    core.runtime.shutdown()
    measure.close()
    with closing(sqlite3.connect(core.database.db_path)) as connection:
        stored = connection.execute("SELECT COUNT(*) FROM check_history WHERE check_time >= ? AND metrics_json IS NOT NULL AND check_id IS NOT NULL",
                                    ((begin - timedelta(seconds=1)).isoformat(timespec="seconds"),)).fetchone()[0]
        sound = connection.execute("PRAGMA quick_check").fetchone()[0]
    phases = {phase: {
        "due": measure.expected.get(phase, 0), "done": len(measure.checks.get(phase, [])),
        "completion": round(len(measure.checks.get(phase, [])) / max(1, measure.expected.get(phase, 0)), 5),
        "delay_p95_s": _p95(measure.checks.get(phase, [])), "delay_max_s": round(max(measure.checks.get(phase, [0.0])), 3),
        "up": measure.up.get(phase, 0), "overview_p95_s": _p95(measure.overview.get(phase, [])), "overview_failed": measure.failed_requests.get(phase, 0),
    } for phase in ("start", "normal", "faults")}
    done = sum(phase["done"] for phase in phases.values())
    checks = judge(
        interrupted=interrupted, checks=args.checks, normal=lasted, due=measure.expected.get("normal", 0), delays=measure.checks.get("normal", []),
        up=measure.up.get("normal", 0), overview=measure.overview.get("normal", []), failed_requests=measure.failed_requests.get("normal", 0),
        heavy=heavy, lost=measure.lost, stored=stored, done=done, sound=sound, errors=errors)
    return {
        "begin": begin.isoformat(timespec="seconds"), "end": _now(), "interrupted": interrupted, "normal_s": round(lasted), "normal_planned_s": normal, "faults_s": faults, "checks": args.checks, "sessions": args.sessions,
        "history_rows": rows, "machine": {"system": platform.platform(), "processors": os.cpu_count(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
        "phases": phases, "stored": stored, "lost": measure.lost, "heavy_work_s": heavy,
        "memory_mb": {"first": measure.memory[0], "last": measure.memory[-1], "most": max(measure.memory)} if measure.memory else None, "errors": errors, "judged": checks, "passed": all(checks.values()),
    }


if __name__ == "__main__":
    raise SystemExit(main())
