"""The report's overall figure is labelled as the per-device mean it is (C2)."""
from __future__ import annotations

import unittest

from app.core.ops_reports import render_html_ops_report
from app.core.web_server import _render_dashboard_html

_DATA = {
    "generated_at": "2026-12-03T10:00:00", "days": 30, "total_targets": 2,
    "overall_availability": 99.5, "total_incidents": 0, "targets": [], "incidents": [],
}


class AvailabilityLabelTests(unittest.TestCase):
    def test_html_report_names_and_explains_the_unweighted_mean(self) -> None:
        html = render_html_ops_report(_DATA)
        self.assertIn("各设备平均可用率", html)
        self.assertIn("每台设备权重相同", html)
        self.assertNotIn("整体平均可用率", html)

    def test_web_dashboard_uses_the_same_label(self) -> None:
        page = _render_dashboard_html(auth_enabled=False, script_nonce="n")
        self.assertIn("各设备平均可用率", page)
        self.assertNotIn("整体可用率", page)


if __name__ == "__main__":
    unittest.main()
