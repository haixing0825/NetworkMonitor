"""Tests for the daily WeCom inspection report scheduling logic."""
from __future__ import annotations

import logging
import queue
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from app.core.alert import AlertEngine
from app.core.monitor import (
    LAST_BACKUP_DATE_KEY,
    LAST_REPORT_DATE_KEY,
    MonitorEngine,
    _parse_report_time,
    should_send_daily_report,
)
from app.utils.database import MonitorDatabase


class RecordingNotifier:
    """Minimal notification boundary for observable report behavior."""

    def __init__(self, succeed: bool = True) -> None:
        self.messages: list[str] = []
        self.succeed = succeed

    def send_markdown(self, content: str) -> bool:
        self.messages.append(content)
        return self.succeed


class ParseReportTimeTests(unittest.TestCase):
    def test_valid_hhmm(self) -> None:
        self.assertEqual(_parse_report_time("08:30"), (8, 30))
        self.assertEqual(_parse_report_time("23:59"), (23, 59))

    def test_invalid_values_return_none(self) -> None:
        self.assertIsNone(_parse_report_time("8点"))
        self.assertIsNone(_parse_report_time("25:00"))
        self.assertIsNone(_parse_report_time("-1:00"))
        self.assertIsNone(_parse_report_time(""))


class DailyReportDecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.today = datetime(2026, 10, 22, 8, 0, 0)

    def test_disabled_never_sends(self) -> None:
        self.assertFalse(
            should_send_daily_report(self.today, "08:00", None, False, False)
        )

    def test_already_sent_today_skips(self) -> None:
        self.assertFalse(
            should_send_daily_report(self.today, "08:00", self.today.date(), False, True)
        )

    def test_suppressed_today_skips(self) -> None:
        self.assertFalse(
            should_send_daily_report(self.today, "08:00", None, True, True)
        )

    def test_before_due_time_waits(self) -> None:
        before = datetime(2026, 10, 22, 7, 59)
        self.assertFalse(should_send_daily_report(before, "08:00", None, False, True))

    def test_at_due_time_fires(self) -> None:
        self.assertTrue(should_send_daily_report(self.today, "08:00", None, False, True))

    def test_after_due_time_fires_when_not_sent(self) -> None:
        after = datetime(2026, 10, 22, 9, 30)
        self.assertTrue(should_send_daily_report(after, "08:00", None, False, True))

    def test_yesterday_sent_fires_today(self) -> None:
        yesterday = date(2026, 10, 21)
        self.assertTrue(should_send_daily_report(self.today, "08:00", yesterday, False, True))

    def test_malformed_report_time_never_fires(self) -> None:
        self.assertFalse(
            should_send_daily_report(self.today, "not-a-time", None, False, True)
        )
        self.assertFalse(
            should_send_daily_report(self.today, "25:00", None, False, True)
        )


class DailyReportSendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.database = MonitorDatabase(Path(self._tmp.name) / "monitor.db")
        self.settings: dict = {
            "daily_report_enabled": True,
            "daily_report_time": "08:00",
        }
        self.notifier = RecordingNotifier()
        self.alert = AlertEngine(self.settings, self.notifier, logging.getLogger("test"))
        self.engine = MonitorEngine(
            targets=[],
            database=self.database,
            alert_engine=self.alert,
            event_queue=queue.Queue(),
            logger=logging.getLogger("test"),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_send_writes_last_report_date_on_success(self) -> None:
        self.engine._send_daily_report()
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertIn("巡检报告", self.notifier.messages[0])
        state = self.database.load_app_state()
        self.assertEqual(state.get(LAST_REPORT_DATE_KEY), date.today().isoformat())

    def test_send_failure_does_not_raise_or_persist(self) -> None:
        self.notifier.succeed = False
        # Must not raise even when the webhook returns failure.
        self.engine._send_daily_report()
        self.assertEqual(len(self.notifier.messages), 1)
        state = self.database.load_app_state()
        self.assertNotIn(LAST_REPORT_DATE_KEY, state)

    def test_init_state_marks_today_as_sent_when_persisted(self) -> None:
        self.database.save_app_state(LAST_REPORT_DATE_KEY, date.today().isoformat())
        self.engine._init_daily_report_state()
        self.assertEqual(self.engine._last_report_date, date.today())
        self.assertTrue(self.engine._report_suppressed_today)

    def test_restart_after_report_sent_still_restores_backup_state(self) -> None:
        # Regression: when today's report was already sent, init returned
        # early and never restored the backup date, so a restart after the
        # backup time re-ran the SSH backup of every switch immediately.
        now = datetime(2026, 11, 30, 9, 0, 0)
        self.settings["config_backup_time"] = "02:30"
        self.database.save_app_state(LAST_REPORT_DATE_KEY, now.date().isoformat())
        self.database.save_app_state(LAST_BACKUP_DATE_KEY, now.date().isoformat())

        self.engine._init_daily_report_state(now=now)

        self.assertEqual(self.engine._last_backup_date, now.date())
        self.assertTrue(self.engine._backup_suppressed_today)

    def test_late_boot_suppresses_backup_even_when_report_time_is_invalid(self) -> None:
        now = datetime(2026, 11, 30, 9, 0, 0)
        self.settings["daily_report_time"] = "not-a-time"
        self.settings["config_backup_time"] = "02:30"

        self.engine._init_daily_report_state(now=now)

        self.assertFalse(self.engine._report_suppressed_today)
        self.assertIsNone(self.engine._last_backup_date)
        self.assertTrue(self.engine._backup_suppressed_today)

    def test_late_boot_does_not_back_fill_report_or_backup_until_tomorrow(self) -> None:
        # Regression: the midnight-reset check compared against the last
        # *sent* date, so on a late boot it cleared the suppression at once
        # and fired the 08:00 report / 02:30 SSH backup on every startup.
        from unittest.mock import Mock

        self.settings.update({"config_backup_enabled": True, "config_backup_time": "02:30"})
        backup = Mock()
        engine = MonitorEngine(
            targets=[], database=self.database, alert_engine=self.alert, event_queue=queue.Queue(),
            logger=logging.getLogger("test"), config_backup_callback=backup,
        )
        engine._executor = Mock()
        engine._launch_scheduled_config_backup = Mock()
        boot = datetime(2026, 11, 30, 15, 45, 0)
        engine._init_daily_report_state(now=boot)

        engine._check_daily_report_due(now=boot)
        engine._check_config_backup_due(now=boot)
        engine._check_daily_report_due(now=datetime(2026, 11, 30, 23, 59, 0))
        engine._check_config_backup_due(now=datetime(2026, 11, 30, 23, 59, 0))
        engine._executor.submit.assert_not_called()
        engine._launch_scheduled_config_backup.assert_not_called()

        # Next day: the suppression lapses and each job fires once at its time.
        engine._check_config_backup_due(now=datetime(2026, 12, 1, 2, 0, 0))
        engine._launch_scheduled_config_backup.assert_not_called()
        engine._check_config_backup_due(now=datetime(2026, 12, 1, 2, 31, 0))
        engine._check_daily_report_due(now=datetime(2026, 12, 1, 8, 0, 30))
        engine._check_daily_report_due(now=datetime(2026, 12, 1, 8, 1, 0))
        engine._launch_scheduled_config_backup.assert_called_once_with()
        submitted = [call.args[0] for call in engine._executor.submit.call_args_list]
        self.assertEqual(submitted, [engine._send_daily_report])

    def test_scheduled_backup_runs_off_the_check_pool_and_single_flight(self) -> None:
        # Regression: the backup ran on the 8-worker check pool and held a
        # worker for the whole batch.
        import threading

        release = threading.Event()
        started = threading.Event()
        seen: list[str] = []

        def slow_backup() -> None:
            seen.append(threading.current_thread().name)
            started.set()
            release.wait(5)

        engine = MonitorEngine(
            targets=[], database=self.database, alert_engine=self.alert, event_queue=queue.Queue(),
            logger=logging.getLogger("test"), config_backup_callback=slow_backup,
        )
        self.addCleanup(engine.shutdown)
        self.assertTrue(engine._launch_scheduled_config_backup())
        self.assertTrue(started.wait(5))
        self.assertEqual(seen, ["config-backup"])
        self.assertFalse(engine._launch_scheduled_config_backup(), "second run must not overlap")
        release.set()

        def wait_until_idle() -> None:
            # The run also persists its date after the callback returns; wait
            # for the whole run so tearDown never races its SQLite write.
            self.assertTrue(engine._backup_running.acquire(timeout=5))
            engine._backup_running.release()

        wait_until_idle()
        self.assertTrue(engine._launch_scheduled_config_backup())
        wait_until_idle()

    def _run_report_checks(self, times: list[datetime]) -> None:
        from concurrent.futures import Future

        class _SyncExecutor:
            def submit(self, fn, *args, **kwargs):  # run inline, like a finished future
                future: Future = Future()
                future.set_result(fn(*args, **kwargs))
                return future

        self.engine._executor = _SyncExecutor()
        for moment in times:
            self.engine._check_daily_report_due(now=moment)

    def test_failed_report_is_retried_after_backoff_up_to_the_daily_cap(self) -> None:
        # Regression: one webhook failure suppressed the report for the rest
        # of the day.
        from app.core.monitor import REPORT_MAX_ATTEMPTS_PER_DAY

        self.notifier.succeed = False
        self.engine._init_daily_report_state(now=datetime(2026, 12, 1, 7, 0))
        day = [datetime(2026, 12, 1, 8, m) for m in (0, 5, 10, 15, 20, 30, 59)]
        self._run_report_checks(day)
        # 08:00 fails, 08:05 waits, 08:10 and 08:20 retry, then the cap holds.
        self.assertEqual(len(self.notifier.messages), REPORT_MAX_ATTEMPTS_PER_DAY)
        self.assertNotIn(LAST_REPORT_DATE_KEY, self.database.load_app_state())

        # The cap is per day: tomorrow's report is attempted normally.
        self._run_report_checks([datetime(2026, 12, 2, 8, 0)])
        self.assertEqual(len(self.notifier.messages), REPORT_MAX_ATTEMPTS_PER_DAY + 1)

    def test_delivery_is_credited_to_the_claimed_day_not_the_finish_day(self) -> None:
        # Regression: success was recorded with the real date.today(), so a
        # report claimed just before midnight and delivered after it marked
        # the *next* day as sent and that day's report was skipped.
        self.engine._init_daily_report_state(now=datetime(2026, 12, 1, 7, 0))
        self.settings["daily_report_time"] = "23:59"
        self._run_report_checks([datetime(2026, 12, 1, 23, 59, 30)])
        self.assertEqual(self.engine._last_report_date, date(2026, 12, 1))
        self.assertEqual(self.database.load_app_state()[LAST_REPORT_DATE_KEY], "2026-12-01")

        self.settings["daily_report_time"] = "08:00"
        self._run_report_checks([datetime(2026, 12, 2, 8, 0)])
        self.assertEqual(len(self.notifier.messages), 2)

    def test_retry_stops_once_a_report_is_delivered(self) -> None:
        self.notifier.succeed = False
        self.engine._init_daily_report_state(now=datetime(2026, 12, 1, 7, 0))
        self._run_report_checks([datetime(2026, 12, 1, 8, 0)])
        self.notifier.succeed = True
        self._run_report_checks([datetime(2026, 12, 1, 8, 10), datetime(2026, 12, 1, 8, 20), datetime(2026, 12, 1, 9, 0)])
        self.assertEqual(len(self.notifier.messages), 2)

    def test_early_boot_leaves_both_jobs_due_later_today(self) -> None:
        now = datetime(2026, 11, 30, 1, 0, 0)
        self.settings["config_backup_time"] = "02:30"

        self.engine._init_daily_report_state(now=now)

        self.assertFalse(self.engine._report_suppressed_today)
        self.assertFalse(self.engine._backup_suppressed_today)


if __name__ == "__main__":
    unittest.main()
