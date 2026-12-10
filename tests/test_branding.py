"""Tests for personal branding metadata, privacy hygiene, and packaging assets."""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from unittest import mock

from app.core.ops_reports import render_html_ops_report
from app.version import (
    APP_AUTHOR,
    APP_COPYRIGHT,
    APP_LICENSE,
    APP_NAME,
    APP_REPO_URL,
    APP_VERSION,
    build_about_message,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
# The 关于 text with default contact details.
ABOUT_MESSAGE = build_about_message()


class BrandingAndPrivacyTests(unittest.TestCase):
    def test_about_message_contains_brand_and_no_private_phone(self) -> None:
        self.assertIn(APP_NAME, ABOUT_MESSAGE)
        self.assertIn(APP_VERSION, ABOUT_MESSAGE)
        self.assertIn(APP_AUTHOR, ABOUT_MESSAGE)
        self.assertIn(APP_REPO_URL, ABOUT_MESSAGE)
        self.assertIn(APP_LICENSE, ABOUT_MESSAGE)
        self.assertIn(APP_COPYRIGHT, ABOUT_MESSAGE)
        # Ensure no Chinese 11-digit mobile phone number leaks into default About text.
        self.assertIsNone(re.search(r"(?<!\d)1[3-9]\d{9}(?!\d)", ABOUT_MESSAGE))

    def test_build_about_message_supports_optional_contact_injection(self) -> None:
        with mock.patch.dict(os.environ, {"NETMON_CONTACT": "ops-desk@internal.local"}, clear=False):
            msg = build_about_message()
        self.assertIn("联系维护：ops-desk@internal.local", msg)

        clean_msg = build_about_message(extra_contact="")
        self.assertNotIn("联系维护：", clean_msg)

    def test_ops_report_html_includes_brand_footer(self) -> None:
        sample = {
            "days": 7,
            "generated_at": "2026-11-25T18:00:00",
            "total_targets": 1,
            "overall_availability": 99.5,
            "total_incidents": 0,
            "targets": [],
            "incidents": [],
        }
        html_text = render_html_ops_report(sample)
        self.assertIn(APP_NAME, html_text)
        self.assertIn(APP_AUTHOR, html_text)
        self.assertIn(APP_COPYRIGHT, html_text)

    def test_legal_and_packaging_assets_exist(self) -> None:
        for rel in (
            "LICENSE",
            "NOTICE",
            "assets/app_icon.png",
            "assets/app_icon.ico",
            "installer/version_info.txt",
        ):
            path = REPO_ROOT / rel
            self.assertTrue(path.exists(), f"Missing expected asset: {rel}")
            self.assertGreater(path.stat().st_size, 0, f"Empty asset: {rel}")

        version_info = (REPO_ROOT / "installer/version_info.txt").read_text(encoding="utf-8")
        self.assertIn("CompanyName", version_info)
        self.assertIn("LegalCopyright", version_info)
        self.assertIn(APP_AUTHOR, version_info)


if __name__ == "__main__":
    unittest.main()
