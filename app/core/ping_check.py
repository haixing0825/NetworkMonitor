"""Cross-platform ping connectivity check."""
from __future__ import annotations

import platform
import re
import subprocess
import time

from app.core.result_kinds import (
    DNS_FAIL, INTERNAL, OK, PERMISSION, REFUSED, TIMEOUT, TOOL_MISSING, make_result,
)
from app.utils.proc_env import clean_subprocess_env

# On Windows, ping.exe is itself a console app; without this flag it flashes
# a black console window on every single check even though the GUI app has
# no console (build.spec sets console=False).
_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0

_MAX_COUNT = 10
_MIN_TIMEOUT_MS = 100
_MAX_TIMEOUT_MS = 10000

# Windows summary line, e.g. "Average = 12ms" / "平均 = 12ms".
_SUMMARY_AVERAGE_PATTERN = re.compile(r"(?:Average|平均)\s*=\s*(\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)
# POSIX summary line, e.g. "rtt min/avg/max/mdev = 0.023/0.030/0.041/0.007 ms" — 2nd number is the average.
_POSIX_RTT_PATTERN = re.compile(r"=\s*[\d.]+/([\d.]+)/[\d.]+")
# Per-packet reply line, used as a fallback when no summary block is present.
_PER_PACKET_TIME_PATTERN = re.compile(r"(?:time|时间)[=<]\s*(\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)
_WINDOWS_LOSS_PATTERN = re.compile(r"(\d+)%\s*(?:loss|丢失)", re.IGNORECASE)
_POSIX_LOSS_PATTERN = re.compile(r"(\d+)%\s*packet loss", re.IGNORECASE)
_DNS_FAIL_PATTERN = re.compile(
    r"unknown host|name or service not known|temporary failure in name resolution|could not find host|找不到主机|nodename nor servname",
    re.IGNORECASE,
)
_REPLY_TIME_PATTERN = re.compile(r"(?:time|时间)\s*[=<]", re.IGNORECASE)
_UNREACHABLE_PATTERN = re.compile(r"unreachable|无法访问目标|ttl expired|传输中过期", re.IGNORECASE)
_PERMISSION_PATTERN = re.compile(r"operation not permitted|permission denied|must be root", re.IGNORECASE)


def check(address: str, *, count: int = 1, timeout_ms: int = 2000) -> dict[str, object]:
    """Ping an address, sending `count` packets with a `timeout_ms` per-packet timeout.

    Windows and POSIX ping both exit 0 only when at least one reply was
    received, so the existing returncode check already gives "reachable if
    any packet got through" semantics even when count > 1 — no extra
    packet-loss threshold logic is needed to decide status.
    """
    address = str(address or "").strip()
    if not address or address.startswith("-"):
        # A leading "-" would be parsed by ping as an option, not a host.
        return make_result(INTERNAL, error_msg=f"无效的 Ping 地址：{address!r}")
    count = max(1, min(_MAX_COUNT, int(count)))
    timeout_ms = max(_MIN_TIMEOUT_MS, min(_MAX_TIMEOUT_MS, int(timeout_ms)))
    if platform.system() == "Windows":
        command = ["ping", "-n", str(count), "-w", str(timeout_ms), address]
    else:
        command = ["ping", "-c", str(count), "-W", str(max(1, round(timeout_ms / 1000))), address]
    # Worst case every packet times out back-to-back (ping spaces packets >= 1 s apart); add a fixed buffer for process startup/teardown.
    process_timeout = count * max(1.0, timeout_ms / 1000) + 3
    start = time.perf_counter()
    try:
        # errors="replace": on a codepage/encoding mismatch (e.g. the OS console
        # page differs from Python's assumed text encoding), decoding must not
        # raise inside subprocess's internal reader thread, which would silently
        # drop the captured output instead of surfacing a decode error here.
        completed = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=process_timeout, check=False,
            creationflags=_CREATE_NO_WINDOW,
            # Frozen Linux build: system ping must not load the bundle's shared libraries.
            env=clean_subprocess_env(),
        )
    except FileNotFoundError:
        return make_result(TOOL_MISSING, error_msg="系统未找到 ping 命令")
    except PermissionError:
        return make_result(PERMISSION, error_msg="没有权限执行 ping 命令")
    except subprocess.TimeoutExpired:
        return make_result(INTERNAL, error_msg="Ping 命令执行超时")

    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode != 0:
        message = output.strip()[-300:] or "Ping 失败"
        if _DNS_FAIL_PATTERN.search(output):
            return make_result(DNS_FAIL, error_msg=message)
        if _PERMISSION_PATTERN.search(output):
            return make_result(PERMISSION, error_msg=message)
        return make_result(TIMEOUT, error_msg=message)

    # Windows ping exits 0 for "Reply from X: Destination host unreachable".
    # A genuine reply carries a time field (IPv6 replies on Windows have no TTL);
    # without one, trust the exit code unless the output says unreachable.
    if not _REPLY_TIME_PATTERN.search(output) and _UNREACHABLE_PATTERN.search(output):
        return make_result(REFUSED, error_msg=output.strip()[-300:] or "Ping 失败")

    latency = _extract_latency(output, start)
    detail = _extract_loss_detail(output, count) if count > 1 else ""
    return make_result(OK, latency=latency, detail=detail)


def _extract_latency(output: str, start: float) -> float:
    """Prefer the summary average (covers multi-packet runs); fall back to a
    single reply line, then to wall-clock elapsed time as a last resort."""
    for pattern in (_SUMMARY_AVERAGE_PATTERN, _POSIX_RTT_PATTERN, _PER_PACKET_TIME_PATTERN):
        match = pattern.search(output)
        if match:
            return float(match.group(1))
    return round((time.perf_counter() - start) * 1000, 2)


def _extract_loss_detail(output: str, count: int) -> str:
    match = _WINDOWS_LOSS_PATTERN.search(output) or _POSIX_LOSS_PATTERN.search(output)
    if not match:
        return ""
    return f"发送 {count} 个包，丢包 {match.group(1)}%"
