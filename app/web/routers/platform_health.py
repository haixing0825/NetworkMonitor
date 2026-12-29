"""Platform-health route of the local service (V4.2 R2.1): is the monitor itself healthy?

Local session only; it is deliberately not mounted on the read-only LAN app.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query

from app.core.result_kinds import KIND_LABELS
from app.integrations.notifiers import MESSAGE_KINDS
from app.utils.address import has_login
from app.utils.redaction import redact_text, without_login
from app.utils.upgrade_guard import default_restore, is_config_only

RECENT_EVENT_LIMIT = 20
UNKNOWN_CHECK_LIMIT = 100


def _latest_backup(runtime: Any) -> dict[str, Any] | None:
    """What a default ``--restore-pre-upgrade`` would do right now, by the same decision."""
    choice = default_restore(runtime.config.root)
    if choice.path is None and choice.blocked is None:
        return None
    manifest = choice.manifest or {}
    problem = choice.blocked.reason if choice.blocked else "上次升级已经恢复过，之后没有新的升级" if choice.done else ""
    return {
        "path": str(choice.path or ""), "created_at": manifest.get("created_at"),
        "app_version": manifest.get("app_version"),
        "config_only": is_config_only(manifest),  # restores the config files only
        "restorable": not problem, "problem": problem,
    }


def _collection(runtime: Any, targets: list[dict[str, Any]]) -> dict[str, Any]:
    enabled = [target for target in targets if target.get("enabled", True)]
    rows = runtime.database.get_dashboard_snapshot(enabled)["targets"]
    by_kind = dict.fromkeys(KIND_LABELS, 0)
    stale = 0
    unknown: list[dict[str, str]] = []
    for row in rows:
        if not row.get("check_time"):
            continue  # never checked: pending, neither stale nor counted
        if row.get("stale"):
            stale += 1
            continue
        kind = str(row.get("error_kind") or "")
        if kind in by_kind:
            by_kind[kind] += 1
        if row.get("status") == "unknown" and len(unknown) < UNKNOWN_CHECK_LIMIT:
            unknown.append({
                "name": redact_text(row["name"], row["address"]), "check_type": row["check_type"], "error_kind": kind,
                "label": row.get("error_kind_label", ""), "hint": row.get("error_kind_hint", ""),
            })
    return {"by_kind": by_kind, "stale": stale, "unknown_checks": unknown}


def _credential_urls(targets: list[dict[str, Any]]) -> dict[str, Any]:
    """Old targets whose address holds a login, by name: the user moves these to the vault one by one."""
    names = [redact_text(str(target.get("name") or ""), target.get("address")) for target in targets
             if has_login(str(target.get("address") or ""))]
    return {"count": len(names), "names": names}


def build_platform_health_router(runtime: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/platform-health")
    def platform_health() -> dict[str, Any]:
        targets = runtime.get_state_snapshot()["targets"]
        open_events = [
            {"rule_key": without_login(e.rule_key), "title": without_login(e.title), "affected": without_login(list(e.affected)),
             "open_notified": e.open_notified}
            for e in runtime.alert_engine.platform_events.open_events()
        ]
        inspections = getattr(runtime, "snmp_inspections", None)
        return {
            "scheduler": runtime.monitor.health(),
            "last_success_at": runtime.database.last_success_time(datetime.now()),
            "storage_errors": runtime.storage_error_summary(),
            "disk": {**runtime.storage.snapshot(), "cleanup": runtime.database.cleanup_status()},
            "latest_backup": _latest_backup(runtime),
            "notifications": runtime.notifier.failure_summary(),
            "collection": _collection(runtime, targets),
            "credential_url_warnings": _credential_urls(targets),
            "platform_events": {
                "open": [*runtime.storage.open_events(), *(inspections.open_events() if inspections is not None else ()), *open_events],
                "recent": without_login(runtime.database.list_platform_events(closed_only=True, limit=RECENT_EVENT_LIMIT)),
            },
        }

    @router.get("/notifications")
    def notifications(
        failed_only: bool = Query(False), limit: int = Query(100, ge=1, le=500),
    ) -> dict[str, Any]:
        """What was sent through which channel, the newest first."""
        rows = runtime.database.list_notifications(limit, failed_only=failed_only)
        return {"notifications": [
            {**row, "kind_label": MESSAGE_KINDS.get(row["kind"], MESSAGE_KINDS["other"])} for row in rows]}

    return router
