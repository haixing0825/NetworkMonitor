"""Target management routes of the local service (spec §6: targets page,
context menu and detail drawer).

Routes are plain ``def`` so FastAPI runs them in its thread pool: probes,
SNMP inspection and SQLite reads never block the event loop.  Every
read-modify-write of the target list holds ``edit_lock`` so two quick edits
from the UI cannot overwrite each other.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

from app.core import snmp_check
from app.core.maintenance import Window
from app.core.assets import validate_warranty_date, warranty_days_left
from app.core.target_probe import extract_snmp_sys_name, probe_target_once
from app.core.target_schema import normalize_target, parse_batch_targets, validate_target
from app.utils.database import MonitorDatabase, downsample_history, extract_status_transitions
from app.web.derived_state import annotate_rows
from app.web.routers.maintenance import moved_windows, stored_windows, with_windows
from app.web.security_shared import mask_target_secrets, restore_target_secrets

DETAIL_HOURS = (1, 6, 24)
MAX_MUTE_MINUTES = 30 * 24 * 60
MAX_BATCH_TEXT_CHARS = 100_000
QUICK_META_FIELDS = ("snmp_critical_ports", "notes", "asset_tag", "location", "owner", "warranty_until")
# Fields a browser draft may set; live-state fields it echoes back are dropped.
TARGET_FIELDS = frozenset(normalize_target({}))
LIVE_FIELDS = (
    "status", "stale", "latency", "error_msg", "detail", "check_time", "metrics",
    "error_kind", "error_kind_label", "error_kind_hint",
)

JsonBody = Annotated[dict[str, Any], Body()]
OptionalJsonBody = Annotated[Optional[dict[str, Any]], Body()]

def target_key(target: dict[str, Any]) -> str:
    return MonitorDatabase.target_key(target)


def _draft_fields(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k in TARGET_FIELDS}


def _bad_request(error: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


def build_targets_router(runtime: Any, edit_lock: threading.Lock | None = None) -> APIRouter:
    """``edit_lock`` is shared with every other router that rewrites the target list."""
    router = APIRouter()
    edit_lock = edit_lock or threading.Lock()

    def current_targets() -> list[dict[str, Any]]:
        return runtime.get_state_snapshot()["targets"]

    def find(targets: list[dict[str, Any]], key: str) -> int:
        for index, target in enumerate(targets):
            if target_key(target) == key:
                return index
        raise HTTPException(status_code=404, detail="监控目标不存在或已被删除。")

    def save(targets: list[dict[str, Any]], old_key: str, new_key: str | None) -> None:
        """Its own maintenance windows follow a target that changes its key, and go with it."""
        settings = moved_windows(runtime.get_state_snapshot()["settings"], old_key, new_key) if new_key != old_key else None
        if settings is None:
            runtime.update_targets(targets)
        else:
            runtime.save_targets_and_settings(targets, settings)

    def row(target: dict[str, Any], live: dict[str, Any] | None) -> dict[str, Any]:
        enabled = bool(target.get("enabled", True))
        out = mask_target_secrets(target)
        out["key"] = target_key(target)
        out["baseline"] = bool(target.get("baseline", False))
        out["maintenance"] = maintenance = runtime.maintenance_of(target)
        out["muted"] = maintenance is not None
        live = live or {}
        out["status"] = str(live.get("status") or ("unknown" if enabled else "disabled"))
        out["stale"] = bool(live.get("stale", True))
        for field in LIVE_FIELDS[2:]:
            out[field] = live.get(field)
        for field in ("error_kind", "error_kind_label", "error_kind_hint"):
            out[field] = str(live.get(field) or "")
        out.setdefault("down_ancestor", None)
        out.setdefault("warnings", [])
        return out

    def rows_with_live(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        snapshot = runtime.database.get_dashboard_snapshot(targets)
        live = {str(r.get("key")): r for r in snapshot.get("targets", [])}
        rows = [row(t, live.get(target_key(t))) for t in targets]
        return annotate_rows(rows, targets, runtime.get_state_snapshot()["settings"])

    router.rows_with_live = rows_with_live  # type: ignore[attr-defined]  # reused by bootstrap-state

    @router.get("/targets")
    def list_targets() -> list[dict[str, Any]]:
        return rows_with_live(current_targets())

    @router.post("/targets/test-connection")
    def test_connection(body: JsonBody) -> dict[str, Any]:
        original = None
        source_key = str(body.get("source_key") or "")
        if source_key:
            original = next((t for t in current_targets() if target_key(t) == source_key), None)
        draft = restore_target_secrets(_draft_fields(body), original)
        try:
            probe = validate_target(draft, require_name=False)
        except ValueError as error:
            raise _bad_request(error) from None
        settings = runtime.get_state_snapshot()["settings"]
        result = probe_target_once(probe, settings)
        suggested = ""
        if probe["check_type"] == "snmp" and result.get("status") == "up":
            suggested = extract_snmp_sys_name(str(result.get("detail") or ""))
        return {"result": result, "suggested_name": suggested}

    @router.post("/targets/batch-import")
    def batch_import(body: JsonBody) -> dict[str, Any]:
        text = str(body.get("text") or "")
        if len(text) > MAX_BATCH_TEXT_CHARS:
            raise HTTPException(status_code=400, detail="导入内容过长，请分批导入。")
        with edit_lock:
            targets = current_targets()
            names = {str(t.get("name", "")) for t in targets}
            parsed, skipped, errors = parse_batch_targets(
                text, names,
                default_group=str(body.get("default_group") or ""),
                default_check_type=str(body.get("default_check_type") or "ping"),
                default_role=str(body.get("default_role") or "other"),
                default_snmp_community=str(body.get("default_snmp_community") or "public"),
            )
            created: list[dict[str, Any]] = []
            for candidate in parsed:
                try:
                    created.append(validate_target(candidate, existing_names=names))
                    names.add(candidate["name"])
                except ValueError as error:
                    errors.append(f"{candidate.get('name')}：{error}")
            if created:
                runtime.update_targets([*targets, *created])
        return {"created": [t["name"] for t in created], "skipped": skipped, "errors": errors}

    @router.post("/targets")
    def create_target(body: JsonBody) -> dict[str, Any]:
        with edit_lock:
            targets = current_targets()
            names = {str(t.get("name", "")) for t in targets}
            try:
                target = validate_target(restore_target_secrets(_draft_fields(body), None), existing_names=names)
            except ValueError as error:
                raise _bad_request(error) from None
            runtime.update_targets([*targets, target])
        return {"target": row(target, None)}

    @router.post("/targets/{key:path}/duplicate")
    def duplicate_target(key: str) -> dict[str, Any]:
        with edit_lock:
            targets = current_targets()
            original = targets[find(targets, key)]
            names = {str(t.get("name", "")) for t in targets}
            base = f"{original.get('name', '')} - 副本"
            name, counter = base, 2
            while name in names:
                name, counter = f"{base} {counter}", counter + 1
            clone = normalize_target({**original, "name": name})
            runtime.update_targets([*targets, clone])
        return {"target": row(clone, None)}

    @router.post("/targets/{key:path}/mute")
    def mute_target(key: str, body: OptionalJsonBody = None) -> dict[str, Any]:
        body = body or {}
        now = datetime.now(timezone.utc).replace(microsecond=0)
        until: datetime | None
        if "until_iso" in body:
            try:
                until = datetime.fromisoformat(str(body["until_iso"])).astimezone(timezone.utc)
            except (ValueError, OverflowError, OSError):  # OSError: Windows, far years
                raise HTTPException(status_code=400, detail="静默截止时间格式无效。") from None
            if until <= now:
                raise HTTPException(status_code=400, detail="静默截止时间必须晚于现在。")
        elif "minutes" in body:
            try:
                minutes = int(body["minutes"])
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(status_code=400, detail="静默时长必须是分钟数。") from None
            if not 0 <= minutes <= MAX_MUTE_MINUTES:
                raise HTTPException(status_code=400, detail="静默时长需在 0 到 30 天之间。")
            until = now + timedelta(minutes=minutes) if minutes else None
        else:
            raise HTTPException(status_code=400, detail="请提供 minutes 或 until_iso。")
        with edit_lock:
            state = runtime.get_state_snapshot()
            target = state["targets"][find(state["targets"], key)]
            # A quick window of its own; 0 minutes ends that one, not a maintenance of its group.
            windows = [window for window in stored_windows(state["settings"])
                       if not (window.quick and window.scope == "target" and window.ref == key)]
            if until is not None:
                windows.append(Window(uuid.uuid4().hex[:16], "target", key, now, until, quick=True))
            runtime.update_settings(with_windows(state["settings"], windows))
        return {"target": row(target, runtime.get_live_result(key))}

    @router.patch("/targets/{key:path}/quick-meta")
    def quick_meta(key: str, body: JsonBody) -> dict[str, Any]:
        changes = {k: str(v or "").strip() for k, v in body.items() if k in QUICK_META_FIELDS}
        if not changes:
            raise HTTPException(status_code=400, detail="没有可更新的字段。")
        if "warranty_until" in changes:
            try:
                changes["warranty_until"] = validate_warranty_date(changes["warranty_until"])
            except ValueError as error:
                raise _bad_request(error) from None
        with edit_lock:
            targets = [dict(t) for t in current_targets()]
            index = find(targets, key)
            targets[index] = normalize_target({**targets[index], **changes})
            runtime.update_targets(targets)
        return {"target": row(targets[index], runtime.get_live_result(key))}

    @router.get("/targets/{key:path}/detail")
    def target_detail(key: str, hours: int = Query(24), snmp_live: bool = Query(False)) -> dict[str, Any]:
        if hours not in DETAIL_HOURS:
            raise HTTPException(status_code=400, detail="hours 只能是 1、6 或 24。")
        targets = current_targets()
        target = targets[find(targets, key)]
        records = runtime.database.get_target_history(target, hours=hours, limit=None)
        up = sum(1 for r in records if r["status"] == "up")
        down = sum(1 for r in records if r["status"] == "down")
        latencies = [float(r["latency"]) for r in records if r.get("latency") is not None]
        now = datetime.now().replace(microsecond=0)
        shares = runtime.database.get_time_shares([target], start=now - timedelta(hours=hours), end=now)[target_key(target)]
        snmp: dict[str, Any] | None = None
        if snmp_live and target.get("check_type") == "snmp":
            snmp = snmp_check.inspect_device(
                str(target.get("address", "")),
                port=int(target.get("snmp_port", 161)),
                version=str(target.get("snmp_version", "v2c")),
                community=str(target.get("snmp_community", "public")),
                device_role=str(target.get("device_role", "other")),
                v3_user=str(target.get("snmp_v3_user", "")),
                v3_auth_proto=str(target.get("snmp_v3_auth_proto", "SHA")),
                v3_auth_key=str(target.get("snmp_v3_auth_key", "")),
                v3_priv_proto=str(target.get("snmp_v3_priv_proto", "AES")),
                v3_priv_key=str(target.get("snmp_v3_priv_key", "")),
            )
        return {
            "key": key,
            "hours": hours,
            "target": row(target, runtime.get_live_result(key)),
            "summary": {
                "total": len(records),
                "up": up,
                "down": down,
                **shares.summary(),
                "avg_latency": round(sum(latencies) / len(latencies), 1) if latencies else None,
            },
            "history": downsample_history(records),
            "transitions": extract_status_transitions(records)[:40],
            "critical_ports": snmp_check.parse_critical_ports(target.get("snmp_critical_ports", "")),
            "warranty_days_left": warranty_days_left(target.get("warranty_until")),
            "snmp": snmp,
        }

    @router.put("/targets/{key:path}")
    def update_target(key: str, body: JsonBody) -> dict[str, Any]:
        with edit_lock:
            targets = current_targets()
            index = find(targets, key)
            original = targets[index]
            others = {str(t.get("name", "")) for pos, t in enumerate(targets) if pos != index}
            merged = restore_target_secrets({**original, **_draft_fields(body)}, original)
            try:
                updated = validate_target(merged, existing_names=others)
            except ValueError as error:
                raise _bad_request(error) from None
            save([updated if pos == index else t for pos, t in enumerate(targets)], key, target_key(updated))
        return {"target": row(updated, None)}

    @router.delete("/targets/{key:path}")
    def delete_target(key: str) -> dict[str, Any]:
        with edit_lock:
            targets = current_targets()
            index = find(targets, key)
            save([t for pos, t in enumerate(targets) if pos != index], key, None)
        return {"deleted": key}

    return router
