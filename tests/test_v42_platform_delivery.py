"""R2.2: whether a platform event's open notification got through survives a restart.

The alert channel often depends on the same network that just failed, so an open
notification that could not be delivered is retried (at most once a minute), also
by the next process after a restart. Delivery is recorded on the event's own row.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.core.alert import AlertEngine
from app.utils.database import SCHEMA_VERSION, MonitorDatabase, apply_schema
from tests.test_v42_platform_events import _LOG, SETTINGS, FakeClock, _Recorder, _res, _target

TARGETS = [_target(name) for name in ("A", "B", "C")]


class PersistedDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = MonitorDatabase(Path(self._tmp.name) / "monitor.db")

    def _start(self) -> tuple[AlertEngine, _Recorder, FakeClock]:
        """One process start: a fresh engine over the same database."""
        notifier, clock = _Recorder(), FakeClock()
        engine = AlertEngine(dict(SETTINGS), notifier, _LOG, state_store=self.db, platform_clock=clock)
        engine.update_targets_topology(TARGETS)
        return engine, notifier, clock

    @staticmethod
    def _cycle(engine: AlertEngine, kind: str) -> None:
        for target in TARGETS:
            engine.process(target, _res(kind))

    def _rows(self) -> list[dict[str, Any]]:
        return self.db.list_platform_events(limit=10)

    def test_undelivered_open_is_sent_once_after_a_restart(self) -> None:
        engine, notifier, _ = self._start()
        notifier.fail = True
        self._cycle(engine, "dns_fail")  # opens; the webhook needs the broken DNS too
        self.assertEqual((notifier.attempts, notifier.messages), (1, []))
        self.assertEqual([r["open_notified"] for r in self._rows()], [False])

        engine, notifier, clock = self._start()  # restart; the channel works again
        self._cycle(engine, "dns_fail")
        clock.advance(30)
        self._cycle(engine, "dns_fail")
        self.assertEqual(notifier.messages, [])  # still under the 60 s retry limit
        clock.advance(30)
        self._cycle(engine, "dns_fail")
        self.assertEqual(len(notifier.messages), 1)
        self.assertTrue(notifier.messages[0].startswith("【平台事件】域名解析失败"))
        for _ in range(5):
            clock.advance(60)
            self._cycle(engine, "dns_fail")
        self.assertEqual(len(notifier.messages), 1)
        self.assertEqual([r["open_notified"] for r in self._rows()], [True])

        engine, notifier, clock = self._start()  # a further restart does not send it again
        for _ in range(5):
            self._cycle(engine, "dns_fail")
            clock.advance(60)
        self.assertEqual(notifier.messages, [])

    def test_delivered_open_is_not_sent_again_after_a_restart(self) -> None:
        engine, notifier, _ = self._start()
        self._cycle(engine, "dns_fail")
        self.assertEqual(len(notifier.messages), 1)
        self.assertEqual([r["open_notified"] for r in self._rows()], [True])
        engine, notifier, clock = self._start()
        for _ in range(5):
            self._cycle(engine, "dns_fail")
            clock.advance(60)
        self.assertEqual((notifier.attempts, notifier.messages), (0, []))
        self._cycle(engine, "ok")
        self.assertEqual(len(notifier.messages), 1)
        self.assertTrue(notifier.messages[0].startswith("【平台恢复】"))
        self.assertNotIn("未能送达", notifier.messages[0])

    def test_close_after_an_undelivered_open_across_a_restart_sends_one_combined_recovery(self) -> None:
        engine, notifier, _ = self._start()
        notifier.fail = True
        self._cycle(engine, "dns_fail")
        engine, notifier, clock = self._start()
        self._cycle(engine, "ok")  # recovered before any retry was due
        for _ in range(3):
            clock.advance(60)
            self._cycle(engine, "ok")
        self.assertEqual(len(notifier.messages), 1)
        self.assertTrue(notifier.messages[0].startswith("【平台恢复】"))
        self.assertIn("（此前的平台事件通知未能送达）", notifier.messages[0])
        self.assertEqual([(r["open_notified"], r["closed_at"] is not None) for r in self._rows()], [(False, True)])

    def test_a_stale_delivery_never_marks_a_reopened_event(self) -> None:
        engine, notifier, clock = self._start()
        notifier.fail = True
        self._cycle(engine, "dns_fail")  # episode 1 opens, undelivered
        clock.advance(60)
        stale = [engine.platform_events.claim_notice()]  # a retry starts for episode 1 ...
        self.assertEqual(stale[0].action, "open")
        self._cycle(engine, "ok")  # ... episode 1 closes and episode 2 opens meanwhile
        self._cycle(engine, "dns_fail")
        notifier.fail = False
        engine._notify_platform_event("open", stale[0].event, "2026-12-22T10:00:00")  # the old retry succeeds late
        reopened = engine.platform_events.open_events()
        self.assertEqual(len(reopened), 1)
        self.assertFalse(reopened[0].open_notified)  # episode 2 was never delivered
        rows = self._rows()  # newest first
        self.assertEqual([(r["closed_at"] is None, r["open_notified"]) for r in rows], [(True, False), (False, True)])
        clock.advance(60)
        self._cycle(engine, "dns_fail")  # so episode 2 is still retried
        self.assertTrue(notifier.messages[-1].startswith("【平台事件】"))
        self.assertEqual([r["open_notified"] for r in self._rows()], [True, True])


class DeliveryColumnSchemaTests(unittest.TestCase):
    def test_dev_database_without_the_column_gains_it_without_a_version_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monitor.db"
            con = sqlite3.connect(path)
            try:
                con.execute("""CREATE TABLE platform_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, rule_key TEXT NOT NULL, title TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '[]', opened_at TEXT NOT NULL, closed_at TEXT)""")
                con.execute("INSERT INTO platform_events (rule_key, title, opened_at) VALUES ('unknown:global', 't', 'x')")
                con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                con.commit()
            finally:
                con.close()
            db = MonitorDatabase(path)  # runs apply_schema
            con = sqlite3.connect(path)
            try:
                apply_schema(con)  # idempotent
                columns = {row[1]: row for row in con.execute("PRAGMA table_info(platform_events)")}
                self.assertEqual(int(con.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            finally:
                con.close()
            self.assertIn("open_notified", columns)
            self.assertEqual(columns["open_notified"][3], 1)  # NOT NULL
            self.assertEqual([r["open_notified"] for r in db.list_platform_events()], [False])


if __name__ == "__main__":
    unittest.main()
