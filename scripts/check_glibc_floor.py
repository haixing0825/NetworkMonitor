"""Fail a Linux build whose binaries need a newer glibc than the target machines have.

A PyInstaller bundle copies shared libraries from the *build* machine; any of
them linked against e.g. GLIBC_2.34 refuses to load on a Kylin release with
glibc 2.28.  This scans every ELF file in the onedir output with
``objdump -T`` and reports the highest ``GLIBC_x.y`` symbol version.

Usage:
    python scripts/check_glibc_floor.py dist/NetworkMonitor --max-glibc 2.28

The default floor is 2.28 (Kylin V10 SP1 baseline); confirm it against the
oldest target with ``ldd --version`` (plan Task 10, step 1).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_MAX_GLIBC = "2.28"
_GLIBC_RE = re.compile(r"GLIBC_(\d+(?:\.\d+)+)")
_ELF_MAGIC = b"\x7fELF"


def parse_max_glibc_from_objdump(output: str) -> tuple[int, ...]:
    """Highest ``GLIBC_x.y[.z]`` version in ``objdump -T`` output, compared numerically."""
    versions = [tuple(int(part) for part in match.split(".")) for match in _GLIBC_RE.findall(output)]
    return max(versions) if versions else ()


def _is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == _ELF_MAGIC
    except OSError:
        return False


def scan_dir(dist_dir: Path) -> dict[Path, tuple[int, ...]]:
    """Map every ELF file under ``dist_dir`` that references glibc to its highest version."""
    found: dict[Path, tuple[int, ...]] = {}
    for path in sorted(p for p in Path(dist_dir).rglob("*") if p.is_file() and not p.is_symlink()):
        if not _is_elf(path):
            continue
        proc = subprocess.run(["objdump", "-T", str(path)], capture_output=True, text=True, check=False)
        version = parse_max_glibc_from_objdump(proc.stdout)
        if version:
            found[path] = version
    return found


def max_glibc_version_in_dir(dist_dir: Path) -> tuple[int, ...]:
    versions = scan_dir(dist_dir).values()
    return max(versions) if versions else ()


def _fmt(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def _say(text: str, stream=None) -> None:
    """print() that cannot fail on a console without CJK support (e.g. Windows cp1252 in CI):
    characters the stream cannot encode are written as \\uXXXX escapes instead of raising."""
    stream = stream or sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding), file=stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail a Linux build that needs a newer glibc than the targets have.")
    parser.add_argument("dist_dir", type=Path, help="PyInstaller onedir output, e.g. dist/NetworkMonitor")
    parser.add_argument("--max-glibc", default=DEFAULT_MAX_GLIBC, help=f"highest allowed glibc (default {DEFAULT_MAX_GLIBC})")
    args = parser.parse_args(argv)
    limit = tuple(int(part) for part in args.max_glibc.split("."))
    report = scan_dir(args.dist_dir)
    if not report:
        _say(f"未在 {args.dist_dir} 中找到引用 glibc 的 ELF 文件（目录错误或 objdump 不可用）。", sys.stderr)
        return 2
    offenders = {path: version for path, version in report.items() if version > limit}
    highest = max(report.values())
    if offenders:
        _say(f"glibc 门槛检查失败：要求 <= {_fmt(limit)}，产物最高需要 {_fmt(highest)}。")
        for path, version in sorted(offenders.items(), key=lambda item: item[1], reverse=True):
            _say(f"  GLIBC_{_fmt(version)}  {path}")
        return 1
    _say(f"glibc 门槛检查通过：{len(report)} 个 ELF 文件最高需要 GLIBC_{_fmt(highest)}（门槛 {_fmt(limit)}）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
