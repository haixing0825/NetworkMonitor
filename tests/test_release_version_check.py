"""The release workflow refuses tags that do not match app/version.py (C6)."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from app.version import APP_VERSION

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release_version.py"


def _run(tag: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), tag], capture_output=True, text=True, check=False)


class ReleaseVersionCheckTests(unittest.TestCase):
    def test_matching_tag_prints_the_version(self) -> None:
        for tag in (f"v{APP_VERSION}", APP_VERSION):
            with self.subTest(tag=tag):
                result = _run(tag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), APP_VERSION)

    def test_mismatched_or_malformed_tags_fail(self) -> None:
        major, minor, patch = APP_VERSION.split(".")
        # "main" is what github.ref_name is on a manual run; it used to fall
        # back silently to a stale hard-coded "2.1.0".
        for tag in (f"v{major}.{minor}.{int(patch) + 1}", "v2.1.0", "main", "v4.0", ""):
            with self.subTest(tag=tag):
                result = _run(tag)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.strip())


if __name__ == "__main__":
    unittest.main()
