"""Root-cause and warning annotations shared by the local and LAN target rows.

Both use the alert engine's own rules (``find_down_ancestor`` and
``evaluate_performance_warnings``) so every view shows 受上游影响 / 变慢
exactly as alerts are decided.
"""
from __future__ import annotations

from typing import Any

from app.core.alert import evaluate_performance_warnings
from app.core.ops_reports import find_down_ancestor


def annotate_rows(
    rows: list[dict[str, Any]], targets: list[dict[str, Any]], settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """Add ``down_ancestor`` and ``warnings`` to rows that carry name/status/stale/latency/metrics."""
    status_by_name = {str(r.get("name", "")): str(r.get("status") or "unknown") for r in rows}
    targets_by_name = {str(t.get("name", "")): t for t in targets}
    for r in rows:
        target = targets_by_name.get(str(r.get("name", "")), r)
        enabled = bool(r.get("enabled", target.get("enabled", True)))
        status = str(r.get("status") or "unknown")
        r["down_ancestor"] = find_down_ancestor(target, status_by_name, targets_by_name) if status == "down" else None
        r["warnings"] = (
            evaluate_performance_warnings(target, r, settings)
            if enabled and status == "up" and not r.get("stale", False) else []
        )
    return rows
