"""Every hard-coded copy of the version matches app/version.py (M1).

The version lives in five files; a release that bumps only some of them
ships an installer or .deb labelled with the wrong version.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from app.version import APP_VERSION

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _expected_copies(version: str) -> dict[str, list[str]]:
    """File -> the exact strings that must carry ``version``."""
    dotted4 = f"{version}.0"
    tuple4 = ", ".join(version.split(".") + ["0"])
    return {
        "scripts/build_kylin.sh": [f'APP_VERSION="{version}"'],
        "installer/NetworkMonitor.iss": [
            f'#define MyAppVersion "{version}"',
            f"OutputBaseFilename=NetworkMonitor-Setup-{version}",
            f"VersionInfoVersion={dotted4}",
        ],
        "installer/version_info.txt": [
            f"filevers=({tuple4})",
            f"prodvers=({tuple4})",
            f"StringStruct('FileVersion', '{dotted4}')",
            f"StringStruct('ProductVersion', '{version}')",
        ],
        "README.md": [f"badge/Version-v{version}-"],
    }


def find_version_mismatches(version: str = APP_VERSION) -> list[str]:
    problems = []
    for relative, needles in _expected_copies(version).items():
        text = _read(relative)
        problems += [f"{relative}: missing {needle!r}" for needle in needles if needle not in text]
    return problems


class VersionConsistencyTests(unittest.TestCase):
    def test_app_version_is_semver(self) -> None:
        self.assertRegex(APP_VERSION, r"^\d+\.\d+\.\d+$")

    def test_all_hard_coded_versions_match_app_version(self) -> None:
        self.assertEqual(find_version_mismatches(), [])

    def test_a_partial_bump_is_detected(self) -> None:
        major, minor, patch = (int(part) for part in APP_VERSION.split("."))
        bumped = f"{major}.{minor}.{patch + 1}"
        problems = find_version_mismatches(bumped)
        # Every one of the 9 expected copies is reported for a version that
        # was not propagated.
        self.assertEqual(len(problems), sum(len(v) for v in _expected_copies(bumped).values()), problems)
        self.assertEqual(len(problems), 9, problems)
        self.assertTrue(any(p.startswith("installer/version_info.txt") for p in problems))


if __name__ == "__main__":
    unittest.main()
