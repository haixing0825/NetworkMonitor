"""slow_warning_consecutive requires N consecutive slow results (B3)."""
from __future__ import annotations

import logging
import unittest

from app.core.alert import AlertEngine


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_markdown(self, content: str) -> bool:
        self.messages.append(content)
        return True


TARGET = {"name": "portal", "address": "10.0.0.5", "check_type": "ping", "alert_enabled": True}


def _engine(consecutive: object = 3) -> tuple[AlertEngine, _Recorder]:
    notifier = _Recorder()
    settings = {
        "slow_warning_threshold_ms": 200,
        "slow_warning_consecutive": consecutive,
        "cooldown_minutes": 5,
        "failure_threshold": 3,
    }
    return AlertEngine(settings, notifier, logging.getLogger("test-slow")), notifier


def _feed(engine: AlertEngine, latencies: list[float | None]) -> list[str | None]:
    out = []
    for latency in latencies:
        status = "down" if latency is None else "up"
        out.append(engine.process(TARGET, {"status": status, "latency": latency, "error_msg": ""}))
    return out


class SlowWarningStreakTests(unittest.TestCase):
    def test_warns_only_on_the_nth_consecutive_slow_result(self) -> None:
        engine, notifier = _engine(3)
        self.assertEqual(_feed(engine, [300, 300]), [None, None])
        self.assertEqual(notifier.messages, [])
        self.assertEqual(_feed(engine, [300]), ["warning"])
        self.assertIn("响应缓慢", notifier.messages[0])

    def test_a_fast_or_failed_result_resets_the_streak(self) -> None:
        engine, notifier = _engine(3)
        _feed(engine, [300, 300, 50, 300, 300, None, 300, 300])
        self.assertEqual(notifier.messages, [])

    def test_one_or_zero_warns_at_once_and_invalid_falls_back_to_three(self) -> None:
        for value in (1, 0, "bad"):
            with self.subTest(value=value):
                engine, _notifier = _engine(value)
                expected = ["warning"] if value in (1, 0) else [None]
                self.assertEqual(_feed(engine, [300]), expected)


if __name__ == "__main__":
    unittest.main()
