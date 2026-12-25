"""The stability run must not pass without having tested anything (V4.2 R5.3)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import soak_g5  # noqa: E402


class JudgeTests(unittest.TestCase):
    def _judge(self, **changes: Any) -> set[str]:
        """What a run of an hour with 300 checks fails."""
        good: dict[str, Any] = {
            "interrupted": False, "checks": 300, "normal": 3600.0, "due": 18_000, "delays": [0.2] * 18_000, "up": 18_000,
            "overview": [0.1] * 3600, "failed_requests": 0, "heavy": [{"report": 1.0, "backup": 2.0, "cleanup": 3.0}],
            "lost": 0, "stored": 20_000, "done": 20_000, "sound": "ok", "errors": []}
        return {name for name, passed in soak_g5.judge(**{**good, **changes}).items() if not passed}

    def test_good(self) -> None:
        self.assertEqual(self._judge(), set())

    def test_interrupted(self) -> None:
        self.assertEqual(self._judge(interrupted=True), {"finished"})

    def test_checks_that_never_came_due(self) -> None:
        """The scheduler stood still for five minutes: what it did hand out was done in time."""
        self.assertEqual(self._judge(due=16_500, delays=[0.2] * 16_500, up=16_500), {"completion"})

    def test_due_but_not_done(self) -> None:
        self.assertEqual(self._judge(due=18_300), {"completion"})

    def test_a_kind_of_check_that_does_not_work_here(self) -> None:
        self.assertEqual(self._judge(up=10_800), {"up"})

    def test_one_round_much_too_late(self) -> None:
        self.assertEqual(self._judge(delays=[0.2] * 17_700 + [300.0] * 300), {"delay_max"})

    def test_without_report_backup_and_cleanup(self) -> None:
        self.assertEqual(self._judge(heavy=[]), {"heavy_work"})
        self.assertEqual(self._judge(heavy=[{"report": 1.0}]), {"heavy_work"})


if __name__ == "__main__":
    unittest.main()
