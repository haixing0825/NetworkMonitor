"""Checks with the same interval must not all come due in the same moment: they wait for each other,
and the last ones begin much too late (V4.2 R5.3)."""
from __future__ import annotations

import logging
import queue
import unittest
from collections import Counter
from typing import Any
from unittest import mock

from app.core.monitor import MonitorEngine


def _targets(count: int, interval: int = 60) -> list[dict[str, Any]]:
    return [{"name": f"T{n}", "address": f"10.0.{n // 250}.{n % 250}", "check_type": "ping", "interval": interval, "enabled": True} for n in range(count)]


class SpreadTests(unittest.TestCase):
    def _engine(self, targets: list[dict[str, Any]], threshold: int = 3) -> MonitorEngine:
        alert = mock.Mock(settings={"failure_threshold": threshold})
        engine = MonitorEngine(targets, mock.Mock(), alert, queue.Queue(), logging.getLogger("test"))
        self.addCleanup(engine.shutdown)
        return engine

    @staticmethod
    def _run(engine: MonitorEngine, seconds: float, begin: float = 1000.0) -> dict[str, list[float]]:
        runs: dict[str, list[float]] = {}
        for tick in range(int(seconds / 0.3)):
            now = begin + tick * 0.3
            for target in engine._due(now):
                runs.setdefault(target["name"], []).append(now - begin)
        return runs

    def test_after_the_first_round_they_are_spread(self) -> None:
        runs = self._run(self._engine(_targets(300)), 600)
        self.assertEqual({times[0] for times in runs.values()}, {0.0})  # at the start everything at once: somebody waits for it
        a_second = Counter(int(moment) for times in runs.values() for moment in times[1:])
        self.assertLessEqual(max(a_second.values()), 20)  # 10 on average, in steps of 0.3 s
        gaps = [b - a for times in runs.values() for a, b in zip(times, times[1:], strict=False)]
        self.assertGreaterEqual(min(gaps), 29.9)
        self.assertLessEqual(max(gaps), 60.4)
        # Only the first gap is shorter, the interval stays what it is.
        later = [b - a for times in runs.values() for a, b in zip(times[1:], times[2:], strict=False)]
        self.assertGreaterEqual(min(later), 59.9)

    def test_neighbours_in_the_list_do_not_follow_each_other(self) -> None:
        """60 slow checks in a row would else be a crowd of their own."""
        runs = self._run(self._engine(_targets(300)), 70)
        slow = Counter(int(runs[f"T{n}"][1]) for n in range(240, 300))
        self.assertLessEqual(max(slow.values()), 4)

    def test_never_more_than_half_a_minute(self) -> None:
        """The rules for common causes look at the failures of the last minutes."""
        runs = self._run(self._engine(_targets(50, interval=600)), 1300)
        second = [times[1] for times in runs.values()]
        self.assertLessEqual(max(second) - min(second), 30.3)

    def test_few_checks_stay_as_they_are(self) -> None:
        runs = self._run(self._engine(_targets(8)), 70)
        self.assertEqual(len({times[1] for times in runs.values()}), 1)

    def test_alert_at_the_first_failure(self) -> None:
        """Then a device is judged at once by what is known of the one above it, which must not be old."""
        runs = self._run(self._engine(_targets(300), threshold=1), 70)
        self.assertEqual(len({times[1] for times in runs.values()}), 1)

    def test_many_do_not_run_more_often(self) -> None:
        runs = self._run(self._engine(_targets(1500)), 600)
        self.assertLessEqual(max(len(times) for times in runs.values()), 11)


if __name__ == "__main__":
    unittest.main()
