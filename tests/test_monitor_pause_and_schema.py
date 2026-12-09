import datetime as dt
import importlib
import queue
import sys
import unittest
from unittest import mock


class SchemaAndPauseTests(unittest.TestCase):
    def test_target_schema_has_no_tkinter_dependency(self) -> None:
        with mock.patch.dict(sys.modules, {"tkinter": None}):
            sys.modules.pop("app.core.target_schema", None)
            mod = importlib.import_module("app.core.target_schema")
            item = mod.normalize_target({"name": "核心交换机", "address": "10.0.0.1", "check_type": "ping"})
            self.assertEqual(item["group"], mod.DEFAULT_GROUP)
            self.assertEqual(mod.extract_host("https://10.0.0.2:8443/login"), "10.0.0.2")

    def test_pause_defers_config_backup_until_same_day_resume_and_sends_annotated_daily_report(self) -> None:
        # Review Focus #5: 对齐现有 _check_config_backup_due / _check_daily_report_due / build_daily_report 真实签名
        from app.core.monitor import MonitorEngine

        backup_cb = mock.Mock()
        notifier = mock.Mock()
        notifier.send_markdown.return_value = True
        settings = {
            "daily_report_enabled": True,
            "daily_report_time": "08:00",
            "config_backup_enabled": True,
            "config_backup_time": "02:30",
            "warranty_warn_days": 30,
        }
        alert_engine = mock.Mock(settings=settings, notifier=notifier)
        db = mock.Mock()
        db.get_app_state.return_value = None
        db.get_first_failures_today.return_value = {}
        db.get_dashboard_snapshot.return_value = {
            "status_counts": {"total": 1, "up": 1, "down": 0, "unknown": 0},
            "exceptions": [],
            "trends": [],
            "today_inspection": {"status": "not_started", "total": 0},
            "targets": [],
        }
        engine = MonitorEngine(
            [{"name": "GW", "address": "127.0.0.1", "check_type": "ping", "interval": 5, "enabled": True}],
            db, alert_engine, queue.Queue(), mock.Mock(), config_backup_callback=backup_cb,
        )
        # 替换定时备份线程为同步调用以便确定性断言
        engine._launch_scheduled_config_backup = lambda: (engine._run_scheduled_config_backup(), True)[1]  # type: ignore[method-assign]
        engine._executor.submit = lambda fn, *a, **kw: fn(*a, **kw)  # type: ignore[method-assign]

        engine.pause(now=dt.datetime(2026, 12, 5, 2, 0, 0))
        self.assertTrue(engine.is_paused)

        # 1) 暂停期间跨过 02:30：不执行备份，也不把当天标记为已备份
        engine._check_config_backup_due(now=dt.datetime(2026, 12, 5, 2, 35, 0))
        backup_cb.assert_not_called()

        # 2) 暂停期间跨过 08:00：引擎照常发出日报，且发出的 Markdown 正文注明暂停时段
        engine._check_daily_report_due(now=dt.datetime(2026, 12, 5, 8, 5, 0))
        notifier.send_markdown.assert_called_once()
        sent_md = notifier.send_markdown.call_args.args[0]
        self.assertIn("暂停", sent_md)
        self.assertIn("02:00", sent_md)

        # 3) 同日 09:00 恢复监控：自动补做当日定时交换机配置备份
        engine.resume(now=dt.datetime(2026, 12, 5, 9, 0, 0))
        self.assertFalse(engine.is_paused)
        engine._check_config_backup_due(now=dt.datetime(2026, 12, 5, 9, 1, 0))
        backup_cb.assert_called_once()
