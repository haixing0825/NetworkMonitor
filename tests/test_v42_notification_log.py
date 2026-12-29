"""Every delivery is recorded per channel, and outlives a restart (V4.2 R3.2)."""
from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from app.core.alert import AlertEngine
from app.integrations.notifiers import DeliveryOutcome, MultiChannelNotifier
from app.utils.database import MonitorDatabase
from tests.test_local_tools_and_data_api import ToolsDataHarness
from tests.test_v42_platform_events import SETTINGS, _res, _target

SECRET = "SECRETTOKEN42"
A = _target("A")


class LogCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "monitor.db"
        self.db = MonitorDatabase(self.path)
        self.notifier = self._notifier()

    def _notifier(self) -> MultiChannelNotifier:
        notifier = MultiChannelNotifier({"dingtalk_webhook": f"https://oapi.example.com/send?access_token={SECRET}"},
                                        logging.getLogger("test"), log=self.db)
        self.good, self.bad = mock.Mock(), mock.Mock()
        self.good.send_markdown_detailed.return_value = DeliveryOutcome("sent", False)
        self.bad.send_markdown_detailed.return_value = DeliveryOutcome("failed", True, "发送失败")
        notifier._active_adapters = lambda: [("企业微信", self.good), ("钉钉", self.bad)]  # type: ignore[method-assign]
        return notifier

    def _rows(self) -> list[tuple[Any, ...]]:
        return [(r["kind"], r["subject"], r["channel"], r["ok"]) for r in reversed(self.db.list_notifications())]


class NotificationLogTests(LogCase):
    def test_one_channel_works_and_one_does_not(self) -> None:
        self.assertTrue(self.notifier.send_markdown("# <font color=\"warning\">网哨告警</font>\n> **故障对象**：SW1\n"))
        self.assertEqual(self._rows(), [("alert", "SW1", "企业微信", True), ("alert", "SW1", "钉钉", False)])
        summary = self.notifier.failure_summary()
        self.assertEqual((summary["count_24h"], summary["last"]["channel"], summary["last"]["error"]), (1, "钉钉", "发送失败"))
        self.assertEqual({row["channel"]: row["failing"] for row in summary["channels"]}, {"企业微信": False, "钉钉": True})

    def test_a_channel_that_works_again(self) -> None:
        self.notifier.send_markdown("x")
        self.bad.send_markdown_detailed.return_value = DeliveryOutcome("sent", False)
        self.notifier.send_markdown("x")
        channel = next(row for row in self.notifier.failure_summary()["channels"] if row["channel"] == "钉钉")
        self.assertFalse(channel["failing"])
        self.assertTrue(channel["last_ok"] and channel["last_failed"])

    def test_kinds_of_the_real_messages(self) -> None:
        engine = AlertEngine({**SETTINGS, "failure_threshold": 1}, self.notifier, mock.Mock())
        engine.update_targets_topology([A])
        for kind in ("timeout", "ok"):
            engine.process(A, _res(kind))
        result = {**_res("timeout"), "check_time": "2026-12-23T10:00:00"}
        event = mock.Mock(title="域名解析失败", affected=("A",), open_notified=True, in_flight=False, remaining=(), unseen=())
        for text in (engine._failure_message(A, result, None), engine._correlation_message(["A", "B"], ""),
                     engine._warning_message(A, result, ["响应缓慢"]), engine._platform_message("open", event, "now"),
                     engine._platform_message("close", event, "now"), "# <font color=\"info\">网哨每日巡检报告</font>\n", "hello", ""):
            self.notifier.send_markdown(text)
        self.assertEqual([(kind, subject) for kind, subject, channel, _ok in self._rows() if channel == "企业微信"], [
            ("alert", "A"), ("recovery", "A"), ("follow_up", "A"), ("correlation", "网哨关联告警（防刷屏合并）"),
            ("warning", f"A（{A['address']}）"),
            ("platform_open", "域名解析失败"), ("platform_close", "域名解析失败"), ("report", "网哨每日巡检报告"),
            ("other", "hello"), ("other", "网哨通知")])

    def test_no_secret_is_stored(self) -> None:
        self.bad.send_markdown_detailed.side_effect = RuntimeError(f"POST https://oapi.example.com/send?access_token={SECRET} failed")
        self.notifier.send_markdown("x")
        self.assertNotIn(SECRET.encode(), b"".join(p.read_bytes() for p in self.path.parent.iterdir()))
        self.assertIn("已隐藏", self.notifier.failure_summary()["last"]["error"])

    def test_a_restart_keeps_it(self) -> None:
        self.notifier.send_markdown("x")
        self.assertEqual(self._notifier().failure_summary()["count_24h"], 1)

    def test_an_unwritable_log_changes_nothing_and_is_filled_later(self) -> None:
        with mock.patch.object(self.db, "add_notifications", side_effect=OSError("locked")), self.assertLogs("test"):
            self.assertTrue(self.notifier.send_markdown("one"))
            self.assertEqual(self.notifier.failure_summary()["count_24h"], 1)
        self.assertEqual(self._rows(), [])
        self.notifier.send_markdown("two")
        self.assertEqual([subject for _k, subject, _c, _ok in self._rows()], ["one", "one", "two", "two"])
        self.assertEqual(self.notifier.failure_summary()["count_24h"], 2)

    def test_an_unreadable_log(self) -> None:
        with mock.patch.object(self.db, "notification_failures", side_effect=OSError("locked")), self.assertLogs("test"):
            self.assertEqual(self.notifier.failure_summary(), {"count_24h": 0, "last": None, "channels": []})


class NotificationApiTests(ToolsDataHarness):
    def test_list(self) -> None:
        row = {"sent_at": "2026-12-23T10:00:00", "kind": "alert", "subject": "SW1", "channel": "钉钉", "ok": False, "error": "发送失败"}
        self.db.add_notifications([row, {**row, "ok": True, "error": ""}])
        found = self.client.get("/api/local/notifications").json()["notifications"]
        self.assertEqual([(r["ok"], r["kind_label"]) for r in found], [(True, "故障告警"), (False, "故障告警")])
        found = self.client.get("/api/local/notifications?failed_only=true&limit=5").json()["notifications"]
        self.assertEqual([r["ok"] for r in found], [False])
        self.assertEqual(self.client.get("/api/local/notifications?limit=0").status_code, 422)
        self.assertNotIn("access_token", json.dumps(found))
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/local/notifications").status_code, 401)


if __name__ == "__main__":
    unittest.main()
