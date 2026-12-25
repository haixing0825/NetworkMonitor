"""A disk that fills up is announced and survived; what could not be stored is shown as lost (V4.2 R5.2)."""
from __future__ import annotations

import contextlib
import errno
import logging
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.alert import AlertEngine
from app.core.config_backup import save_config_snapshot
from app.core.monitor import MonitorEngine
from app.core.storage_guard import LOOK_EVERY, LOST_OVER, StorageGuard, size_text
from app.utils.config import DEFAULT_SETTINGS
from app.utils.database import MonitorDatabase
from app.web.routers.settings_system import validate_settings
from tests.test_local_targets_api import LocalApiHarness

GB, MB = 1024 ** 3, 1024 ** 2
Usage = namedtuple("Usage", "total used free")


class GuardCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = MonitorDatabase(Path(folder.name) / "monitor.db")
        self.settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.now, self.free, self.total = 0.0, 50 * GB, 100 * GB
        self.sent: list[str] = []
        self.shown: list[str] = []
        self.changes: list[tuple[str, str]] = []
        self.online = True
        self.guard = self._guard()

    def _guard(self) -> StorageGuard:
        def usage(_path: Path) -> Usage:
            if self.free is None:
                raise OSError("gone")
            return Usage(self.total, 0, self.free)

        def send(content: str) -> bool:
            if self.online:
                self.sent.append(content)
            return self.online
        return StorageGuard(Path("/data"), lambda: self.settings, self.db, send, lambda title, _text: self.shown.append(title),
                            logging.getLogger("test"), clock=lambda: self.now, usage=usage, changed=lambda action, rule, _title: self.changes.append((action, rule)))

    def _look(self, free: float | None = -1, seconds: float = LOOK_EVERY) -> str:
        if free != -1:
            self.free = free
        self.now += seconds
        self.guard.look()
        return str(self.guard.snapshot()["level"])

    def _titles(self) -> list[str]:
        found = [text.splitlines()[0] for text in self.sent]
        self.sent.clear()
        return found

    def _rows(self, open_only: bool = False) -> list[tuple[str, bool]]:
        return [(row["rule_key"], bool(row["open_notified"])) for row in reversed(self.db.list_platform_events(open_only=open_only))]

    @contextlib.contextmanager
    def _full(self) -> Any:
        """The database as it is on a full disk."""
        def refuse(*_args: Any, **_more: Any) -> Any:
            raise sqlite3.OperationalError("database or disk is full")
        with mock.patch.multiple(self.db, open_platform_event=refuse, close_platform_event=refuse, save_app_state=refuse, mark_platform_event_notified=refuse):
            yield


class LevelTests(GuardCase):
    def test_limits(self) -> None:
        self.assertEqual([self._look(free) for free in (10 * GB + 1, 10 * GB - 1)], ["ok", "low"])  # 10 % of 100 GB
        self.total = 10 * GB
        self.assertEqual([self._look(free) for free in (3 * GB, 2 * GB - 1, 500 * MB, 500 * MB - 1)], ["ok", "low", "low", "protect"])
        self.settings.update(disk_warn_mb=0, disk_warn_percent=0, disk_protect_mb=0)
        self.assertEqual(self._look(1), "ok")

    def test_told_once_and_over(self) -> None:
        self.assertEqual((self._look(9 * GB), self._look(), self._look(8 * GB)), ("low",) * 3)
        self.assertEqual(self._titles(), ["【平台事件】磁盘空间不足"])
        self._look(400 * MB)
        self.assertEqual((self._titles(), self._rows()), (["【平台事件】磁盘空间严重不足"], [("storage:low", True), ("storage:protect", True)]))
        self._look(5 * GB)
        self.assertEqual((self._titles(), self._rows(True)), (["【平台恢复】已退出磁盘保护"], [("storage:low", True)]))
        self._look(50 * GB)
        self.assertEqual((self._titles(), self._rows(True)), (["【平台恢复】磁盘空间已恢复"], []))
        self.assertEqual(self.shown, ["磁盘空间不足", "磁盘空间严重不足"])

    def test_wavering_around_a_limit(self) -> None:
        for n in range(20):
            self._look(10 * GB + (-1) ** n * 50 * MB)
        self.assertEqual((len(self.sent), len(self._rows())), (1, 1))

    def test_unknown_space_changes_nothing(self) -> None:
        self.assertEqual((self._look(None), self.guard.refuse_large()), ("ok", ""))
        self._look(9 * GB)
        self.assertEqual(self._look(None), "low")
        self.assertEqual(len(self.sent), 1)

    def test_undelivered_is_repeated(self) -> None:
        self.online = False
        self._look(9 * GB)
        self.online = True
        self._look()
        self.assertEqual((self.sent, self._rows()), ([], [("storage:low", False)]))
        self._look(seconds=60)
        self.assertEqual((len(self._titles()), self._rows()), (1, [("storage:low", True)]))
        self.online = False
        self._look(400 * MB)
        self._look(9 * GB)
        self.online = True
        self._look(seconds=60)
        self.assertEqual(self.sent, [])  # nobody heard of the protection: nothing to take back

    def test_without_a_channel_it_does_not_try_all_the_time(self) -> None:
        tries: list[float] = []
        self.guard._send = lambda _content: bool(tries.append(self.now))
        for _ in range(24 * 60):
            self._look(9 * GB, seconds=60)
        self.assertEqual([round(b - a) for a, b in zip(tries, tries[1:], strict=False)][:7], [60, 120, 240, 480, 960, 1920, 3600])
        self.assertLess(len(tries), 32)
        before = len(tries)
        self.guard.lost("database or disk is full")  # something new does not wait for the next try
        self._look()
        self.assertGreater(len(tries), before)

    def test_restart(self) -> None:
        self._look(400 * MB)
        self.sent.clear()
        self.guard = self._guard()
        self.assertEqual((self._look(), self.sent, len(self._rows())), ("protect", [], 2))
        self.guard = self._guard()
        self._look(50 * GB)
        self.assertEqual((self._titles(), self._rows(True)), (["【平台恢复】磁盘空间已恢复"], []))
        self.guard = self._guard()
        self._look()
        self.assertEqual(self.sent, [])

    def test_told_though_the_database_takes_nothing(self) -> None:
        with self._full(), self.assertLogs("test", "WARNING") as logs:
            self._look(9 * GB)
            self._look(1 * MB)
            self._look(50 * GB)
        self.assertEqual((len(self._titles()), len(logs.output), self._rows()), (3, 1, []))
        self._look()
        self.assertEqual((sorted(self._rows()), self._rows(True)), ([("storage:low", True), ("storage:protect", True)], []))

    def test_engine_leaves_these_events_alone(self) -> None:
        self._look(400 * MB)
        engine = AlertEngine(self.settings, mock.Mock(), logging.getLogger("test"), state_store=self.db)
        self.assertEqual(engine.platform_events.open_events(), [])
        self.assertEqual({event["rule_key"] for event in self.guard.open_events()}, {"storage:low", "storage:protect"})


class LostTests(GuardCase):
    def test_counted_told_and_over(self) -> None:
        self.guard.lost("database is locked")
        self._look()
        self.assertEqual(self.sent, [])  # may be over in a moment
        for _ in range(4):
            self.guard.lost("database is locked")
        self._look(seconds=60)
        self.assertEqual((self._titles(), self.guard.snapshot()["lost"]["count"]), (["【平台事件】检测结果未能保存"], 5))
        self.guard.saved()
        self._look()
        self.guard.lost("database is locked")  # not over after all
        self._look(seconds=60)
        self.assertEqual(self._rows(True), [("storage:lost", True)])
        self.guard.saved()
        self._look(seconds=60)
        self.assertEqual((self.sent, self._rows(True)), ([], [("storage:lost", True)]))
        self._look(seconds=LOST_OVER)
        self.assertIn("6 条", self.sent[0])
        self.assertEqual((self._titles(), self.guard.snapshot()["lost"], self._rows(True)), (["【平台恢复】检测结果已恢复保存"], None, []))
        self.assertEqual(self.db.list_platform_events()[0]["title"], "检测结果未能保存：6 条")

    def test_a_full_disk_is_told_at_once(self) -> None:
        with self._full(), self.assertLogs("test", "WARNING"):
            self.guard.lost("检测结果未保存：database or disk is full")
            self._look()
        self.assertEqual(len(self._titles()), 1)

    def test_short_and_harmless(self) -> None:
        self.guard.lost("database is locked")
        self.guard.saved()
        self._look(seconds=LOST_OVER)
        self.assertEqual((self.sent, self.db.list_platform_events()[0]["title"]), ([], "检测结果未能保存：1 条"))

    def test_over_after_a_restart(self) -> None:
        self.guard.lost("disk full")
        self._look()
        self.sent.clear()
        self.guard = self._guard()
        self.guard.lost("disk full")
        self.guard.saved()
        self._look(seconds=LOST_OVER)
        self.assertIn("2 条", self.sent[0])
        self.assertEqual((self._titles(), self._rows(True)), (["【平台恢复】检测结果已恢复保存"], []))

    def test_every_other_round_is_lost(self) -> None:
        for _ in range(12):
            self.guard.lost("disk full")
            self._look(seconds=300)
            self.guard.saved()
            self._look(seconds=300)
        self.assertEqual((self._titles(), self._rows()), (["【平台事件】检测结果未能保存"], [("storage:lost", True)]))

    def test_end_is_repeated_until_it_is_delivered(self) -> None:
        self.guard.lost("disk full")
        self._look()
        self.sent.clear()
        self.guard.saved()
        self.online = False
        self._look(seconds=LOST_OVER)
        self.guard = self._guard()  # the program was started again meanwhile
        self.online = True
        self._look(seconds=60)
        self.assertIn("1 条", self.sent[0])
        self.assertEqual(self._titles(), ["【平台恢复】检测结果已恢复保存"])
        self.guard = self._guard()
        self._look(seconds=60)
        self.assertEqual(self.sent, [])

    def test_the_window_hears_of_every_change(self) -> None:
        self._look(1 * GB)
        self.guard.lost("disk full")
        self._look()
        self._look()
        self.guard.saved()
        self._look(50 * GB, seconds=LOST_OVER)
        self.assertEqual(self.changes, [("open", "storage:low"), ("open", "storage:lost"), ("close", "storage:low"), ("close", "storage:lost")])

    def test_a_slow_tray_holds_nobody_up(self) -> None:
        showing, go_on = threading.Event(), threading.Event()
        self.guard._show = lambda *_text: (showing.set(), go_on.wait(5))  # type: ignore[func-returns-value]
        look = threading.Thread(target=self._look, args=(1 * GB,))
        look.start()
        self.assertTrue(showing.wait(5))
        begin = time.monotonic()
        self.guard.lost("disk full")
        waited = time.monotonic() - begin
        go_on.set()
        look.join()
        self.assertLess(waited, 1.0)


class RefusalTests(LocalApiHarness):
    def setUp(self) -> None:
        super().setUp()
        self.free = 50 * GB
        self.rt.storage._usage = lambda _path: Usage(100 * GB, 0, self.free)
        self.rt.alert_engine.platform_events.open_events.return_value = []
        self.rt.monitor.health.return_value = self.rt.notifier.failure_summary.return_value = {}

    def _status(self, path: str) -> int:
        return int(self.client.get(f"/api/local{path}").status_code)

    def test_large_files_only(self) -> None:
        large = ["/data/export-history.csv", "/data/export-availability.csv?days=7", "/data/ops-report.html?days=7"]
        small = ["/data/export-assets.csv", "/platform-health"]
        self.assertEqual([self._status(path) for path in large + small], [200] * 5)
        self.free = 499 * MB
        self.assertEqual([self._status(path) for path in large + small], [507] * 3 + [200] * 2)
        self.assertIn("磁盘剩余空间不足", self.client.get("/api/local" + large[0]).json()["detail"])
        self.assertNotEqual(self.rt.monitor.refuse_large(), "")

    def test_a_file_that_would_not_fit(self) -> None:
        self.free = 600 * MB
        refused = self.rt.storage.refuse_large(101 * MB)
        self.assertEqual(self.rt.storage.refuse_large(50 * MB), "")
        self.assertIn("放不下", refused)
        self.assertNotIn("已暂停", refused)  # nothing else is
        with mock.patch.dict(self.rt._settings, disk_protect_mb=0):  # switched off
            self.assertEqual(self.rt.storage.refuse_large(900 * MB), "")

    def test_a_link_can_ask_first(self) -> None:
        """A browser shows nothing of a download that is refused."""
        def ask(name: str) -> str:
            return str(self.client.get(f"/api/local/data/room?file={name}").json()["refused"])
        self.assertEqual((ask("history"), ask("report")), ("", ""))
        self.free = 499 * MB
        self.assertIn("磁盘剩余空间不足", ask("history"))
        self.assertIn("磁盘剩余空间不足", ask("report"))

    def test_deleted_rows_do_not_count_as_text(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db.db_path)) as con, con:
            con.execute("""INSERT INTO check_history (target_name, target_addr, check_type, status, check_time, detail)
                WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 2000) SELECT 'n', 'a', 'ping', 'up', '2026', hex(randomblob(500)) FROM n""")
        full = self.db.used_bytes()
        self.assertGreater(full, 2 * MB)
        with contextlib.closing(sqlite3.connect(self.db.db_path)) as con, con:
            con.execute("DELETE FROM check_history")
        self.assertLess(self.db.used_bytes(), full / 4)

    def test_settings_on_a_full_disk(self) -> None:
        for error in (OSError(errno.ENOSPC, "No space left on device"), sqlite3.OperationalError("database or disk is full")):
            with mock.patch.object(self.rt, "update_settings", side_effect=error):
                answer = self.client.put("/api/local/settings", json={"disk_warn_mb": 3000}, headers=self.hdrs)
            self.assertEqual((answer.status_code, "磁盘已满" in answer.text), (507, True), answer.text)

    def test_the_program_as_it_runs(self) -> None:
        """From a result that could not be stored to the window, through the threads of the program."""
        heard: list[dict[str, Any]] = []
        self.rt.broadcast = heard.append  # type: ignore[method-assign]
        with mock.patch("app.core.storage_guard.LOOK_EVERY", 0.05):
            self.rt.start_background()
            self.addCleanup(self.rt.shutdown)
            self.assertIsNotNone(self.db._held)

            def put(error: str) -> None:
                self.rt.event_queue.put({"event": "result", "target": self.rt._targets[1], "storage_error": error,
                                         "result": {"status": "up", "latency": 1.0, "check_time": datetime.now().isoformat(timespec="seconds")}})

            def until(what: Any) -> None:
                end = time.monotonic() + 10
                while not what() and time.monotonic() < end:
                    time.sleep(0.02)
                self.assertTrue(what())
            put("database or disk is full")
            until(lambda: (self.rt.storage.snapshot()["lost"] or {}).get("count") == 1)
            until(lambda: ("open", "storage:lost") in [(one.get("action"), one.get("rule_key")) for one in heard if one["type"] == "platform_event"])
            put("")
            until(lambda: self.rt.storage._saved_at is not None)
        self.free = 100 * MB
        self.assertIn("磁盘剩余空间不足", self.rt.monitor.refuse_large())

    def test_health_page(self) -> None:
        self.free = 5 * GB
        self.rt.storage.look()
        self.rt.storage.lost("full")
        body = self.client.get("/api/local/platform-health").json()
        self.assertEqual((body["disk"]["level"], body["disk"]["warn_below"], body["disk"]["protect_below"], body["disk"]["lost"]["count"]),
                         ("low", 10 * GB, 500 * MB, 1))
        self.assertEqual([event["rule_key"] for event in body["platform_events"]["open"]], ["storage:low", "storage:lost"])

    def test_scheduled_backup_waits_for_room(self) -> None:
        settings = {**DEFAULT_SETTINGS, "config_backup_enabled": True, "config_backup_time": "02:30"}
        monitor = MonitorEngine([], self.rt.database, mock.Mock(settings=settings), queue.Queue(), logging.getLogger("test"), lambda: None)
        self.addCleanup(monitor.shutdown)
        monitor.refuse_large, runs = self.rt.storage.refuse_large, []
        monitor._backup_suppressed_today = False
        noon = datetime.now().replace(hour=12)
        self.free = 1 * MB
        with mock.patch.object(monitor, "_launch_scheduled_config_backup", side_effect=lambda: runs.append(1)):
            monitor._check_config_backup_due(noon)
            self.assertEqual(runs, [])
            self.free = 50 * GB
            monitor._check_config_backup_due(noon)
            self.assertEqual(runs, [1])


class StartTests(unittest.TestCase):
    def _start(self, free: int) -> tuple[int, str]:
        from app import desktop_app
        with mock.patch.object(desktop_app, "build_monitor_core", side_effect=sqlite3.OperationalError("disk I/O error")), \
                mock.patch.object(desktop_app, "show_fatal_notice") as notice, \
                mock.patch("app.desktop_app.shutil.disk_usage", return_value=Usage(100 * GB, 0, free)):
            code = desktop_app.run_web_desktop({}, runtime_dir=Path("."))
        return code, str(notice.call_args)

    def test_a_full_disk_is_named(self) -> None:
        code, notice = self._start(100 * 1024)
        self.assertEqual(code, 3)
        self.assertIn("磁盘已满", notice)

    def test_other_faults_are_not_blamed_on_it(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            self._start(50 * GB)


class HeldOpenTests(GuardCase):
    def test_files_stay_while_it_runs(self) -> None:
        """On a full disk SQLite cannot even read once it has to create them again."""
        target = {"name": "a", "address": "b", "check_type": "ping"}
        shm = self.db.db_path.with_name(self.db.db_path.name + "-shm")
        self.db.save_result(target, {"status": "up", "check_time": "2026-12-25T10:00:00"})
        self.assertFalse(shm.exists())
        self.db.hold_open()
        self.db.hold_open()
        self.db.save_result(target, {"status": "up", "check_time": "2026-12-25T10:01:00"})
        self.assertTrue(shm.exists())
        with contextlib.closing(sqlite3.connect(self.db.db_path)) as con:  # it holds nothing back
            self.assertEqual(con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        self.db.release()
        self.db.release()
        self.assertFalse(shm.exists())

    def test_checks_go_on_once_there_is_room(self) -> None:
        target = {"name": "a", "address": "b", "check_type": "ping"}
        result = {"status": "up", "check_time": "2026-12-25T10:00:00", "detail": "x" * 9000}
        real, full = self.db._connect, True

        def connect() -> sqlite3.Connection:
            connection = real()
            if full:
                connection.execute(f"PRAGMA max_page_count = {connection.execute('PRAGMA page_count').fetchone()[0]}")
            return connection
        with mock.patch.object(self.db, "_connect", connect):
            with self.assertRaisesRegex(sqlite3.Error, "full"):
                for _ in range(50):
                    self.db.save_result(target, result)
            before = len(self.db.export_rows())
            full = False
            self.db.save_result(target, result)
            self.assertEqual(len(self.db.export_rows()), before + 1)


class SmallTests(unittest.TestCase):
    def test_settings(self) -> None:
        self.assertEqual(validate_settings(dict(DEFAULT_SETTINGS))["disk_protect_mb"], 500)
        for bad in ({"disk_warn_percent": 91}, {"disk_warn_mb": 100}, {"disk_protect_mb": -1}):
            with self.assertRaises(ValueError):
                validate_settings({**DEFAULT_SETTINGS, **bad})

    def test_part_of_a_snapshot_is_no_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path.write_text

            def full(path: Path, text: str, **more: Any) -> int:
                real(path, text[:3], **more)
                raise OSError(28, "No space left on device")
            with mock.patch.object(Path, "write_text", full), self.assertRaises(OSError):
                save_config_snapshot(Path(tmp), "SW1", "hostname a\ninterface b\n")
            self.assertEqual(list(Path(tmp).rglob("*.cfg")), [])

    def test_size_text(self) -> None:
        self.assertEqual((size_text(1.5 * GB), size_text(300 * MB)), ("1.5 GB", "300 MB"))


if __name__ == "__main__":
    unittest.main()
