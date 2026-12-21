"""Classification of check results by error_kind (V4.2 R2.1).

Device-side failures (timeout, refused) mean the target is down; collector-side
problems (DNS, missing tool, permission, internal) leave the target unknown.
"""
from __future__ import annotations

from typing import Any

OK, TIMEOUT, REFUSED, DNS_FAIL, TOOL_MISSING, PERMISSION, INTERNAL = (
    "ok", "timeout", "refused", "dns_fail", "tool_missing", "permission", "internal")

DEVICE_KINDS = frozenset({TIMEOUT, REFUSED})
COLLECTOR_KINDS = frozenset({DNS_FAIL, TOOL_MISSING, PERMISSION, INTERNAL})

KIND_LABELS: dict[str, tuple[str, str]] = {
    OK: ("正常", ""),
    TIMEOUT: ("无响应", "目标在超时时间内没有响应"),
    REFUSED: ("拒绝或不可达", "目标拒绝连接、不可达，或返回内容不符合要求"),
    DNS_FAIL: ("域名解析失败", "本机无法解析该域名，请检查本机 DNS 设置；这不代表设备故障"),
    TOOL_MISSING: ("缺少系统命令", "本机缺少 ping 命令，请安装后重试，或改用 TCP 检测"),
    PERMISSION: ("权限不足", "当前账户没有发送 ICMP 的权限，请以管理员身份运行或授予相应权限"),
    INTERNAL: ("采集异常", "采集器内部错误或执行超时，详见日志"),
}


def status_for_kind(kind: str) -> str:
    if kind == OK:
        return "up"
    if kind in DEVICE_KINDS:
        return "down"
    return "unknown"


def make_result(kind: str, *, latency: float | None = None, error_msg: str = "", **extra: Any) -> dict[str, Any]:
    return {"status": status_for_kind(kind), "latency": latency, "error_msg": error_msg, "error_kind": kind, **extra}


def ensure_kind(result: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of result with error_kind filled in when missing."""
    fixed = dict(result)
    if not fixed.get("error_kind"):
        status = fixed.get("status")
        fixed["error_kind"] = OK if status == "up" else REFUSED if status == "down" else INTERNAL
    return fixed
