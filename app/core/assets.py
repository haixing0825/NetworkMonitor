"""Asset ledger utilities: warranty tracking and UTF-8 BOM CSV export."""
from __future__ import annotations

import csv
from datetime import date
from pathlib import Path
from typing import Any

from app.utils.csv_cells import safe_row
from app.utils.redaction import redact_text, safe_address

ASSET_FIELDS = ("asset_tag", "location", "owner", "warranty_until")

_DEVICE_ROLE_LABELS = {"switch": "交换机", "server": "服务器", "other": "其他"}
_STATUS_LABELS = {"up": "正常", "down": "异常", "unknown": "未知"}


def parse_warranty_date(raw: Any) -> date | None:
    """Parse an optional YYYY-MM-DD warranty expiry string; return None if blank or invalid."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def validate_warranty_date(raw: Any) -> str:
    """Validate and normalize an optional YYYY-MM-DD warranty date string."""
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = parse_warranty_date(text)
    if parsed is None:
        raise ValueError("维保到期日格式必须为 YYYY-MM-DD（例如 2028-12-31），或留空。")
    return parsed.isoformat()


def warranty_days_left(raw: Any, *, today: date | None = None) -> int | None:
    """Return signed days remaining until warranty_until, or None when unset/invalid."""
    expiry = parse_warranty_date(raw)
    if expiry is None:
        return None
    ref = today or date.today()
    return (expiry - ref).days


def collect_warranty_warnings(
    targets: list[dict[str, Any]],
    *,
    warn_days: int = 30,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return targets whose warranty is already expired or expiring within warn_days."""
    limit = max(0, int(warn_days or 0))
    if limit <= 0:
        return []
    ref = today or date.today()
    warnings: list[dict[str, Any]] = []
    for target in targets:
        raw_date = str(target.get("warranty_until") or "").strip()
        days = warranty_days_left(raw_date, today=ref)
        if days is None or days > limit:
            continue
        if days < 0:
            label = f"已过保 {abs(days)} 天（{raw_date}）"
        elif days == 0:
            label = f"今日到期（{raw_date}）"
        else:
            label = f"剩余 {days} 天（{raw_date}）"
        warnings.append(
            {
                "name": redact_text(str(target.get("name") or "-"), target.get("address")),
                "address": safe_address(target.get("address")),
                "asset_tag": str(target.get("asset_tag") or ""),
                "location": str(target.get("location") or ""),
                "owner": str(target.get("owner") or ""),
                "warranty_until": raw_date,
                "days_left": days,
                "label": label,
            }
        )
    warnings.sort(key=lambda item: (item["days_left"], item["name"]))
    return warnings


def export_asset_ledger_csv(
    destination: Path,
    targets: list[dict[str, Any]],
    *,
    snapshot: dict[str, Any] | None = None,
    today: date | None = None,
    assets: list[dict[str, Any]] | None = None,
) -> int:
    """Export all managed targets and their asset ledger metadata to UTF-8 BOM CSV.

    ``assets``: every device there is or was; those that were replaced come last. Logins in addresses are
    not written, wherever they stand."""
    def shown(cells: list[Any], address: Any) -> list[Any]:
        return safe_row([safe_address(address) if cell == address else redact_text(cell, address) for cell in cells])

    ref = today or date.today()
    status_by_key: dict[str, str] = {}
    if isinstance(snapshot, dict):
        for row in snapshot.get("targets", []):
            key = str(row.get("key") or f"{row.get('name')}|{row.get('address')}|{row.get('check_type')}")
            status_by_key[key] = str(row.get("status", "unknown"))

    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "名称",
                "分组",
                "地址",
                "检测类型",
                "设备类型",
                "当前状态",
                "上游设备",
                "资产编号",
                "机房/机柜/U位",
                "负责人",
                "维保到期日",
                "维保剩余天数",
                "运维备注",
                "设备标识",
                "检查项标识",
                "更换时间",
                "更换为（设备标识）",
            ]
        )
        for target in targets:
            key = f"{target.get('name', '')}|{target.get('address', '')}|{target.get('check_type', '')}"
            if not target.get("enabled", True):
                status_text = "已禁用"
            else:
                status_text = _STATUS_LABELS.get(status_by_key.get(key, "unknown"), "未知")
            days = warranty_days_left(target.get("warranty_until"), today=ref)
            days_text = "" if days is None else (f"已过保{abs(days)}天" if days < 0 else f"{days}天")
            address = str(target.get("address") or "")
            writer.writerow(shown(
                [
                    str(target.get("name") or ""),
                    str(target.get("group") or "默认"),
                    address,
                    str(target.get("check_type") or "").upper(),
                    _DEVICE_ROLE_LABELS.get(str(target.get("device_role") or "other"), "其他"),
                    status_text,
                    str(target.get("parent") or ""),
                    str(target.get("asset_tag") or ""),
                    str(target.get("location") or ""),
                    str(target.get("owner") or ""),
                    str(target.get("warranty_until") or ""),
                    days_text,
                    str(target.get("notes") or "").replace("\r\n", " ").replace("\n", " "),
                    str(target.get("asset_id") or ""),
                    str(target.get("check_id") or ""),
                    "",
                    "",
                ], address,
            ))
        for asset in assets or []:
            if asset["replaced_by"]:
                writer.writerow(shown([
                    asset["name"], "", asset["address"], "", "", "已更换", "", asset["asset_tag"], asset["location"], asset["owner"],
                    asset["warranty_until"], "", "", asset["asset_id"], "", asset["retired_at"], asset["replaced_by"]], asset["address"]))
    return len(targets)
