"""Check that a release tag matches app/version.py and print the version.

Usage:  python scripts/check_release_version.py v4.0.0
Prints ``4.0.0`` and exits 0 when the tag (with or without a leading "v")
equals APP_VERSION; otherwise prints an error to stderr and exits 1.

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


def check(tag: str, root: Path) -> tuple[bool, str]:
    """Return (ok, version_or_error_message)."""
    version = tag.strip()
    version = version[1:] if version.startswith("v") else version
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return False, f"发布标签 {tag!r} 不是 vX.Y.Z 格式"
    expected = read_app_version(root)
    if version != expected:
        return False, f"发布标签 {tag!r} 与 app/version.py 中的 APP_VERSION={expected!r} 不一致"
    return True, version


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    ok, message = check(argv[1], Path(__file__).resolve().parents[1])
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
