"""Check the release tag and all packaged versions, then print the version.

Usage:  python scripts/check_release_version.py v4.0.0
Prints ``4.0.0`` and exits 0 when the tag (with or without a leading "v")
matches APP_VERSION and the release files; otherwise exits 1 with an error on stderr.

Used by .github/workflows/release.yml so a mistyped tag or a forgotten
version bump fails the release instead of shipping mislabelled packages.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_VERSION_RE = re.compile(r'^APP_VERSION\s*=\s*"([^"]+)"', re.MULTILINE)


def read_app_version(root: Path) -> str:
    match = _VERSION_RE.search((root / "app" / "version.py").read_text(encoding="utf-8"))
    if not match:
        raise ValueError("app/version.py 中找不到 APP_VERSION")
    return match.group(1)


def find_version_mismatches(root: Path, version: str) -> list[str]:
    """Match entire declarations so the offline name cannot stand in for both installers."""
    numbers = ", ".join([*version.split("."), "0"])
    base = f"OutputBaseFilename=NetworkMonitor-Setup-{version}"
    expected = {
        "installer/NetworkMonitor.iss": [
            f'#define MyAppVersion "{version}"', base, f"{base}-offline", f"VersionInfoVersion={version}.0",
        ],
        "installer/version_info.txt": [
            f"filevers=({numbers}),", f"prodvers=({numbers}),",
            f"StringStruct('FileVersion', '{version}.0'),", f"StringStruct('ProductVersion', '{version}'),",
        ],
        "scripts/build_kylin.sh": [f'APP_VERSION="{version}"'],
    }
    problems = []
    for relative, declarations in expected.items():
        lines = [line.strip() for line in (root / relative).read_text(encoding="utf-8-sig").splitlines()]
        for declaration in declarations:
            if lines.count(declaration) != 1:
                problems.append(f"{relative} 版本不一致，应恰好有一行 {declaration}")
    badges = re.findall(r"badge/Version-v([^-\s]+)-", (root / "README.md").read_text(encoding="utf-8"))
    if badges != [version]:
        problems.append(f"README.md 版本徽章不一致，应为 v{version}")
    return problems


def check(tag: str, root: Path) -> tuple[bool, str]:
    """Return (ok, version_or_error_message)."""
    version = tag.strip()
    version = version[1:] if version.startswith("v") else version
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return False, f"发布标签 {tag!r} 不是 vX.Y.Z 格式"
    try:
        expected = read_app_version(root)
        if version != expected:
            return False, f"发布标签 {tag!r} 与 app/version.py 中的 APP_VERSION={expected!r} 不一致"
        problems = find_version_mismatches(root, version)
    except (OSError, ValueError) as error:
        return False, f"发布版本校验失败：{error}"
    if problems:
        return False, "\n".join(problems)
    return True, version


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    ok, message = check(argv[1], Path(__file__).resolve().parents[1])
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
