"""Whether a message arrived, could be sent again, or nobody knows; and alerts before reports (Task 5)."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import requests
import urllib3
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from app.integrations import delivery
from app.integrations.notifiers import (
    CHANNEL_LABELS,
    ChannelRateLimiter,
    CustomWebhookNotifier,
    DeliveryOutcome,
    DingTalkNotifier,
    FeishuNotifier,
    MultiChannelNotifier,
)
from app.integrations.wechat import WeChatNotifier

TOKEN = "tok-5f3c9a77d1"
OK = {"errcode": 0, "code": 0, "errmsg": "ok"}
LOGGER = logging.getLogger("test.delivery")


class Robot(BaseHTTPRequestHandler):
    """Does what ``server.behave`` says, over a real connection."""

    def do_POST(self) -> None:
        self.server.bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        self.server.behave(self)

    do_GET = do_POST

    def log_message(self, *_args: object) -> None:
        pass


def answer(status: int, body: object = b"", **headers: str):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()

    def behave(robot: Robot) -> None:
        robot.send_response(status)
        for name, value in headers.items():
            robot.send_header(name.replace("_", "-"), value)
        if status != 204:
            robot.send_header("Content-Length", str(len(data)))
        robot.end_headers()
        robot.wfile.write(data)
    return behave


class RobotCase(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Robot)
        self.server.daemon_threads = True
        self.server.bodies = []
        self.server.behave = answer(200, OK)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook/{TOKEN}"
        for patch in (mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}),
                      mock.patch.object(delivery, "TIMEOUT_SECONDS", 0.5)):
            patch.start()
            self.addCleanup(patch.stop)
        LOGGER.setLevel(logging.CRITICAL)
        self.addCleanup(LOGGER.setLevel, logging.NOTSET)

    def adapters(self, url: str = ""):
        url = url or self.url
        return {"wechat": WeChatNotifier(url, LOGGER), "dingtalk": DingTalkNotifier(url, LOGGER, secret="SECsign-key"),
                "feishu": FeishuNotifier(url, LOGGER, secret="SECsign-key"), "custom": CustomWebhookNotifier(url, LOGGER)}

    def expect(self, state: str, retryable: bool, channels=("wechat", "dingtalk", "feishu", "custom"), url: str = "") -> None:
        for channel, adapter in self.adapters(url).items():
            if channel in channels:
                with self.subTest(channel=channel, state=state):
                    outcome = adapter.send_markdown_detailed("# 标题\n正文")
                    self.assertEqual((outcome.state, outcome.retryable), (state, retryable), outcome)
                    self.assertIs(adapter.send_markdown("# 标题\n正文"), state == "sent")
                    self.assertNotIn(TOKEN, outcome.error)
                    self.assertNotIn("SECsign-key", outcome.error)
                    self.assertEqual(bool(outcome.error), state != "sent")


GROUPS = ("wechat", "dingtalk", "feishu")


class ClassificationTests(RobotCase):
    def test_a_retry_after_date_without_a_zone_is_utc(self):
        when = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=120)
        # What the standard library makes of a date without a zone, or with "-0000": no tzinfo.
        with mock.patch.object(delivery, "parsedate_to_datetime", return_value=when), \
                mock.patch.object(delivery.time, "time", return_value=when.replace(tzinfo=timezone.utc).timestamp() - 120):
            for zone in ("CST-8", "EST5", "UTC0"):  # no zone files needed
                with self.subTest(zone), mock.patch.dict(os.environ, {"TZ": zone}):
                    if hasattr(time, "tzset"):
                        time.tzset()
                        self.addCleanup(time.tzset)
                    response = mock.Mock(headers={"Retry-After": "Mon, 28 Dec 2026 10:00:00 -0000"})
                    self.assertAlmostEqual(delivery._retry_after(response, 60.0), 120.0, delta=1)

    def test_exception_classification_strict_unknown_default(self):
        reason = NewConnectionError(mock.Mock(), "Failed to establish a new connection")
        resolution = getattr(urllib3.exceptions, "NameResolutionError", None)
        never_sent = [requests.ConnectTimeout("x"), requests.ConnectionError(MaxRetryError(mock.Mock(), "/x", reason))]
        if resolution is not None:
            never_sent.append(requests.ConnectionError(MaxRetryError(mock.Mock(), "/x", resolution("h", mock.Mock(), OSError("x")))))
        nobody_knows = [
            requests.ConnectionError(ProtocolError("Connection aborted.", OSError("RemoteDisconnected"))), requests.ReadTimeout("x"),
            requests.Timeout("x"), requests.exceptions.ChunkedEncodingError("x"), requests.ConnectionError("NewConnectionError"),
            requests.exceptions.SSLError("x"), RuntimeError("x"), requests.ConnectionError(ProtocolError("x", reason)),
        ]
        misconfigured = [requests.exceptions.MissingSchema("x"), requests.exceptions.InvalidURL("x"), requests.exceptions.InvalidHeader("x")]
        for errors, state, retryable in ((never_sent, "failed", True), (nobody_knows, "unknown", False), (misconfigured, "failed", False)):
            for error in errors:
                with self.subTest(error=repr(error)), mock.patch("requests.post", side_effect=error):
                    self.expect(state, retryable)

    def test_an_exception_that_is_only_being_handled_proves_nothing(self):
        try:
            raise NewConnectionError(mock.Mock(), "another message, some time ago")
        except NewConnectionError:
            try:
                raise requests.ReadTimeout("x")
            except requests.ReadTimeout as error:
                self.assertIsNotNone(error.__context__)
                self.assertEqual(delivery.classify_exception(error).state, "unknown")

    def test_real_connections_that_fail(self):
        closed = ThreadingHTTPServer(("127.0.0.1", 0), Robot)
        port = closed.server_port
        closed.server_close()
        self.expect("failed", True, url=f"http://127.0.0.1:{port}/hook/{TOKEN}")
        self.expect("failed", True, url=self.url.replace("http:", "https:"))  # no TLS there

        self.server.behave = lambda robot: robot.connection.shutdown(2)
        self.expect("unknown", False)

        def half(robot: Robot) -> None:
            robot.send_response(200)
            robot.send_header("Transfer-Encoding", "chunked")
            robot.end_headers()
            robot.wfile.write(b"ff\r\n{")
        self.server.behave = half
        self.expect("unknown", False)

        release = threading.Event()
        self.addCleanup(release.set)
        self.server.behave = lambda robot: release.wait(5)
        self.expect("unknown", False, channels=("wechat",))

    def test_http_answers(self):
        for behave, state, retryable, channels in (
            (answer(200, OK), "sent", False, (*GROUPS, "custom")),
            (answer(200, []), "unknown", False, GROUPS), (answer(200, {}), "unknown", False, GROUPS),
            (answer(200, {"errcode": None, "code": None}), "unknown", False, GROUPS), (answer(200, b"<html>"), "unknown", False, GROUPS),
            (answer(200, {"errcode": False, "code": False}), "unknown", False, GROUPS), (answer(204), "unknown", False, GROUPS),
            (answer(200, {"errcode": -1, "code": -1}), "unknown", False, GROUPS),
            (answer(200, {"errcode": 310000, "code": 19021, "errmsg": "sign not match"}), "failed", False, GROUPS),
            (answer(200, []), "sent", False, ("custom",)), (answer(204), "sent", False, ("custom",)),
            (answer(401), "failed", False, (*GROUPS, "custom")), (answer(403, OK), "failed", False, (*GROUPS, "custom")),
            (answer(500), "unknown", False, (*GROUPS, "custom")), (answer(502, OK), "unknown", False, (*GROUPS, "custom")),
            (answer(500, {"errcode": 93000, "code": 19001}), "failed", False, GROUPS),
        ):
            self.server.behave = behave
            self.expect(state, retryable, channels)

    def test_a_redirect_is_not_followed(self):
        self.server.behave = answer(302, Location=self.url + "/elsewhere")
        self.expect("failed", False)
        self.assertEqual(len(self.server.bodies), 8)  # two for each channel, and nothing went elsewhere
        with mock.patch("requests.post", side_effect=requests.ReadTimeout) as post:
            for adapter in self.adapters().values():
                adapter.send_markdown_detailed("x")
        self.assertEqual([call.kwargs["allow_redirects"] for call in post.call_args_list], [False] * 4)

    def test_limits_say_when_to_go_on(self):
        self.server.behave = answer(429, Retry_After="45")
        for adapter in self.adapters().values():
            outcome = adapter.send_markdown_detailed("x")
            self.assertEqual((outcome.state, outcome.retryable, outcome.retry_after_seconds), ("failed", True, 45.0))
        for channel, code, seconds in (("wechat", 45009, 60), ("dingtalk", 130101, 600), ("feishu", 11232, 60)):
            self.server.behave = answer(200, {"errcode": code, "code": code})
            outcome = self.adapters()[channel].send_markdown_detailed("x")
            self.assertEqual((outcome.state, outcome.retryable, outcome.retry_after_seconds), ("failed", True, seconds), channel)
        for header, seconds in (("999999999", 3600), ("0", 1), ("nan", 60), ("-5", 60), ("soon", 60),
                                ("Wed, 21 Oct 2015 07:28:00 GMT", 1)):
            self.server.behave = answer(429, Retry_After=header)
            self.assertEqual(self.adapters()["wechat"].send_markdown_detailed("x").retry_after_seconds, seconds, header)

    def test_words_of_the_address_are_not_taken_for_a_secret(self):
        self.server.behave = answer(200, {"errcode": 40058, "errmsg": "cannot send this"})
        url = self.url.replace(f"/hook/{TOKEN}", f"/cgi-bin/webhook/send?key={TOKEN}")
        self.assertIn("cannot send this", WeChatNotifier(url, LOGGER).send_markdown_detailed("x").error)

    def test_settings_that_cannot_work(self):
        self.assertEqual(WeChatNotifier("", LOGGER).send_markdown_detailed("x").state, "failed")
        for broken in ({"headers_raw": "no colon"}, {"headers_raw": "{damaged"}, {"template_raw": "[1]"}):
            outcome = CustomWebhookNotifier(self.url, LOGGER, **broken).send_markdown_detailed("x")
            self.assertEqual((outcome.state, outcome.retryable), ("failed", False), broken)
        self.assertEqual(self.server.bodies, [])


def settings(url: str, **changes):
    return {"wechat_enabled": True, "wechat_webhook": url, "dingtalk_enabled": True, "dingtalk_webhook": url,
            "feishu_enabled": False, "feishu_webhook": url, "custom_webhook_enabled": True, "custom_webhook_url": "", **changes}


class ChannelTests(RobotCase):
    def setUp(self):
        super().setUp()
        self.log = mock.Mock()
        self.notifier = MultiChannelNotifier(settings(self.url), LOGGER, log=self.log)
        self.rows: list[dict] = []
        self.log.add_notifications.side_effect = lambda rows: self.rows.extend(rows)

    def test_one_channel_is_sent_to_and_logged(self):
        outcome = self.notifier.send_channel_detailed("wechat", "# 早班巡检\n正文")
        self.assertEqual((outcome.state, outcome.webhook_hash), ("sent", self.notifier.channel_webhook_hash("wechat")))
        self.assertEqual(len(self.server.bodies), 1)
        self.assertEqual([(row["kind"], row["channel"], row["subject"], row["ok"]) for row in self.rows],
                         [("report", "企业微信", "早班巡检", True)])
        self.server.behave = answer(502)
        self.assertEqual(self.notifier.send_channel_detailed("dingtalk", "x", log_kind="other").state, "unknown")
        self.assertEqual((self.rows[-1]["kind"], self.rows[-1]["ok"]), ("other", False))
        self.assertIn("未知", self.rows[-1]["error"])

    def test_channels_that_are_not_ready(self):
        self.assertEqual(self.notifier.channel_readiness(), {"wechat": True, "dingtalk": True, "feishu": False, "custom": False})
        self.assertEqual(set(CHANNEL_LABELS), {"wechat", "dingtalk", "feishu", "custom"})
        for channel in ("feishu", "custom", "nope"):
            outcome = self.notifier.send_channel_detailed(channel, "x")
            self.assertEqual((outcome.state, outcome.retryable), ("failed", False))
        self.assertEqual((self.server.bodies, self.rows), ([], []))

    def test_the_hash_tells_a_changed_address_and_not_the_address(self):
        before = self.notifier.channel_webhook_hash("wechat")
        self.assertNotIn(TOKEN, before)
        self.assertEqual(self.notifier.channel_webhook_hash("wechat"), before)
        self.notifier.update_settings(settings(self.url + "x"))
        self.assertNotEqual(self.notifier.channel_webhook_hash("wechat"), before)
        self.assertEqual((self.notifier.channel_webhook_hash("custom"), self.notifier.channel_webhook_hash("nope")), ("", ""))

    def test_secret_values_redacts_json_custom_headers(self):
        for raw in ('{"Authorization": "Bearer jwt-secret-1", "X-Api-Key": "api-secret-2"}',
                    "Authorization: Bearer jwt-secret-1\nX-Api-Key: api-secret-2",
                    '{"Authorization": "Bearer jwt-secret-1", "X-Api-Key": "api-secret-2"'):  # damaged
            with self.subTest(raw):
                self.notifier.update_settings(settings(self.url, custom_webhook_headers=raw))
                failing = mock.Mock()
                failing.send_markdown_detailed.side_effect = RuntimeError("sent jwt-secret-1 and api-secret-2")
                with mock.patch.object(self.notifier, "_active_adapters", return_value=[("自定义Webhook", failing)]):
                    self.assertFalse(self.notifier.send_markdown("x"))
                self.assertNotIn("jwt-secret-1", self.rows[-1]["error"])
                self.assertNotIn("api-secret-2", self.rows[-1]["error"])

    def test_the_old_interface_still_sends_to_every_channel(self):
        self.assertTrue(self.notifier.send_markdown("# 网哨告警\n> **故障对象**：SW1"))
        self.assertEqual(len(self.server.bodies), 2)
        self.server.behave = answer(500)
        self.assertFalse(self.notifier.send_markdown("x"))

    def test_all_channels_together(self):
        sent, unknown = DeliveryOutcome("sent", False), DeliveryOutcome("unknown", False, "u")
        limited, refused = DeliveryOutcome("failed", True, "l", 30), DeliveryOutcome("failed", False, "r")
        for outcomes, state, retryable, wait in (
            ((sent, unknown, limited), "sent", False, None), ((limited, unknown), "unknown", False, None),
            ((refused, limited), "failed", True, 30), ((refused, refused), "failed", False, None), ((), "failed", False, None),
        ):
            adapters = [(label, mock.Mock(**{"send_markdown_detailed.return_value": outcome}))
                        for label, outcome in zip(CHANNEL_LABELS.values(), outcomes, strict=False)]
            with self.subTest(outcomes=outcomes), mock.patch.object(self.notifier, "_active_adapters", return_value=adapters):
                outcome = self.notifier.send_markdown_detailed("x")
                self.assertEqual((outcome.state, outcome.retryable, outcome.retry_after_seconds), (state, retryable, wait))
                self.assertEqual(bool(outcome.error), state != "sent")
                self.assertIs(self.notifier.send_markdown("x"), state == "sent")


class RateLimitTests(RobotCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.notifier = MultiChannelNotifier(settings(self.url), LOGGER)
        self.notifier.limiter = ChannelRateLimiter(clock=lambda: self.now)

    def report(self, channel="wechat") -> DeliveryOutcome:
        return self.notifier.send_channel_detailed(channel, "x")

    def alert(self, channel="wechat") -> DeliveryOutcome:
        return self.notifier.send_channel_detailed(channel, "x", priority="alert", log_kind="alert")

    def test_shared_rate_limiter_prioritizes_alerts_over_reports(self):
        for channel in ("wechat", "dingtalk"):
            self.server.bodies.clear()
            for _ in range(10):
                self.assertEqual(self.report(channel).state, "sent")
                self.now += 1
            held = self.report(channel)
            self.assertEqual((held.state, held.retryable, held.retry_after_seconds), ("failed", True, 50.0))
            self.assertEqual(self.notifier.report_wait_seconds(channel), 50.0)
            self.assertEqual(len(self.server.bodies), 10)
            self.assertEqual(self.alert(channel).state, "sent")
            self.now += 50
            self.assertEqual(self.report(channel).retry_after_seconds, 1.0)  # the alert took the place that got free
            self.now += 1
            self.assertEqual(self.report(channel).state, "sent")

    def test_alerts_use_up_the_room_of_reports(self):
        for _ in range(8):
            self.assertTrue(self.notifier.send_markdown("# 网哨告警"))
        self.assertEqual([self.report().state for _ in range(3)], ["sent", "sent", "failed"])
        self.assertEqual([self.alert().state for _ in range(15)], ["sent"] * 15)

    def test_a_limit_of_the_platform_pauses_the_whole_channel_for_reports(self):
        self.server.behave = answer(200, {"errcode": 130101, "errmsg": "send too fast"})
        self.assertEqual(self.report("dingtalk").retry_after_seconds, 600)
        self.server.behave = answer(200, OK)
        self.now += 100
        sent = len(self.server.bodies)
        self.assertEqual(self.report("dingtalk").retry_after_seconds, 500)
        self.assertEqual(len(self.server.bodies), sent)
        self.assertEqual(self.report("wechat").state, "sent")
        self.assertEqual(self.alert("dingtalk").state, "sent")  # a real fault is never held back by us
        self.now += 500
        self.assertEqual(self.report("dingtalk").state, "sent")

    def test_an_alert_that_is_refused_pauses_the_reports_too(self):
        self.server.behave = answer(429, Retry_After="30")
        self.assertFalse(self.notifier.send_markdown("# 网哨告警"))
        self.server.behave = answer(200, OK)
        self.assertEqual(self.report().retry_after_seconds, 30)

    def test_limits_of_the_other_channels(self):
        limiter = self.notifier.limiter
        self.assertEqual([limiter.acquire("feishu", "report") for _ in range(3)], [0.0, 0.0, 1.0])
        for _ in range(28):
            self.now += 1
            self.assertEqual(limiter.acquire("feishu", "report"), 0.0)
        self.now += 1
        self.assertEqual(limiter.acquire("feishu", "report"), 31.0)
        self.assertEqual({limiter.acquire("custom", "report") for _ in range(100)}, {0.0})

    def test_a_shorter_pause_does_not_end_a_longer_one(self):
        limiter = self.notifier.limiter
        limiter.pause("wechat", 100)
        limiter.pause("wechat", 10)
        self.assertEqual(limiter.wait_seconds("wechat"), 100)

    def test_many_threads_do_not_exceed_the_limit(self):
        got: list[float] = []
        threads = [threading.Thread(target=lambda: got.append(self.notifier.limiter.acquire("wechat", "report"))) for _ in range(30)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(got.count(0.0), 10)


if __name__ == "__main__":
    unittest.main()
