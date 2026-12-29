"""All release artifacts carry the version declared in app/version.py."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from app.version import APP_VERSION
from scripts.check_release_version import find_version_mismatches

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = "installer/NetworkMonitor.iss"


class VersionConsistencyTests(unittest.TestCase):
    def test_app_version_is_semver(self) -> None:
        self.assertRegex(APP_VERSION, r"^\d+\.\d+\.\d+$")

    def test_all_hard_coded_versions_match_app_version(self) -> None:
        self.assertEqual(find_version_mismatches(ROOT, APP_VERSION), [])
        lines = (ROOT / INSTALLER).read_text(encoding="utf-8").splitlines()
        base = f"OutputBaseFilename=NetworkMonitor-Setup-{APP_VERSION}"
        self.assertCountEqual([line for line in lines if line.startswith("OutputBaseFilename=")], [base, base + "-offline"])

    def test_a_partial_bump_is_detected(self) -> None:
        major, minor, patch = APP_VERSION.split(".")
        problems = find_version_mismatches(ROOT, f"{major}.{minor}.{int(patch) + 1}")
        self.assertEqual(len(problems), 10, problems)

    def test_release_command_rejects_each_missing_variant_and_version_drift(self) -> None:
        script = "scripts/check_release_version.py"
        base = f"OutputBaseFilename=NetworkMonitor-Setup-{APP_VERSION}"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in (script, "app/version.py", INSTALLER, "installer/version_info.txt", "scripts/build_kylin.sh", "README.md"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, root / name)
            for name, field in (
                (INSTALLER, base), (INSTALLER, base + "-offline"), (INSTALLER, "#define MyAppVersion"),
                (INSTALLER, "VersionInfoVersion="), ("scripts/build_kylin.sh", f'APP_VERSION="{APP_VERSION}"'),
                ("installer/version_info.txt", "filevers="), ("installer/version_info.txt", "prodvers="),
                ("installer/version_info.txt", "'FileVersion'"), ("installer/version_info.txt", "'ProductVersion'"),
                ("README.md", "badge/Version-v"),
            ):
                with self.subTest(field=field):
                    original = (root / name).read_text(encoding="utf-8")
                    # Remove exactly one declaration, keeping the other installer intact.
                    lines = original.splitlines(keepends=True)
                    if field.startswith("Output"):
                        line = next(s for s in lines if s.strip() == field)
                    else:
                        line = next(s for s in lines if field in s)
                    (root / name).write_text(original.replace(line, "", 1), encoding="utf-8")
                    result = subprocess.run([sys.executable, str(root / script), f"v{APP_VERSION}"],
                                            capture_output=True, text=True, encoding="utf-8",
                                            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}, check=False)
                    (root / name).write_text(original, encoding="utf-8")
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(name, result.stderr)
                    self.assertIn("不一致", result.stderr)


if __name__ == "__main__":
    unittest.main()
