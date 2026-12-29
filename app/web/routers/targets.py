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
from app.core.maintenance import Window, parse_utc, read_iso
from app.core.assets import validate_warranty_date, warranty_days_left
from app.core.identity import LEDGER_FIELDS, new_id, triple_of, without_ids
from app.core.import_conflicts import (
    already_there, claimed, find_conflicts, join_asset, merge, redirect_marks, resolve, share_ledger, unclaimed_view,
)
from app.core.target_probe import extract_snmp_sys_name, probe_target_once
from app.core.target_schema import normalize_target, parse_batch_targets, validate_target
from app.utils.address import LOGIN_REFUSED, has_login
from app.utils.database import MonitorDatabase, downsample_history, extract_status_transitions
from app.utils.redaction import redact_shown, redact_text, safe_address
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


def with_real_address(draft: dict[str, Any], original: dict[str, Any] | None) -> dict[str, Any]:
    """The page only knows ``***@`` for the login of an old address; sent back as it was, it means no change."""
    if original and str(draft.get("address") or "").strip() == safe_address(original.get("address")):
        return {**draft, "address": original.get("address")}
    return draft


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

    def saved(target: dict[str, Any], live: bool = False) -> dict[str, Any]:
        """The row of a target that has just been stored: only now it has its ids."""
        targets = current_targets()
        key = target_key(target)
        return with_asset(row(targets[find(targets, key)], runtime.get_live_result(key) if live else None), targets)

    def with_asset(shown: dict[str, Any], targets: list[dict[str, Any]]) -> dict[str, Any]:
        """The other checks of the same device."""
        shown["asset_checks"] = [
            {"key": target_key(t), "name": t["name"], "address": safe_address(t["address"]), "check_type": t["check_type"]}
            for t in targets if t.get("asset_id") and t.get("asset_id") == shown.get("asset_id") and target_key(t) != shown["key"]]
        return shown

    def row(target: dict[str, Any], live: dict[str, Any] | None) -> dict[str, Any]:
        enabled = bool(target.get("enabled", True))
        out = mask_target_secrets(target)
        out["key"] = target_key(target)
        out["name_display"] = redact_text(str(target.get("name") or ""), target.get("address"))
        out["credential_url"] = has_login(str(target.get("address") or ""))
        out["unclaimed"] = unclaimed_view(target)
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
        return redact_shown(out)

    def rows_with_live(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        snapshot = runtime.database.get_dashboard_snapshot(targets)
        live = {str(r.get("key")): r for r in snapshot.get("targets", [])}
        rows = [row(t, live.get(target_key(t))) for t in targets]
        devices: dict[str, list[dict[str, Any]]] = {}
        for shown in rows:
            devices.setdefault(str(shown.get("asset_id") or shown["key"]), []).append(shown)
        for own in devices.values():
            for shown in own:
                shown["asset_checks"] = [{name: other[name] for name in ("key", "name", "address", "check_type")}
                                         for other in own if other is not shown]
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
        draft = with_real_address(restore_target_secrets(_draft_fields(body), original), original)
        try:
            probe = validate_target(draft, require_name=False, unchanged_address=original["address"] if original else None)
        except ValueError as error:
            raise _bad_request(error) from None
        settings = runtime.get_state_snapshot()["settings"]
        result = probe_target_once(probe, settings)
        suggested = ""
        if probe["check_type"] == "snmp" and result.get("status") == "up":
            suggested = extract_snmp_sys_name(str(result.get("detail") or ""))
        return {"result": result, "suggested_name": suggested}

    def parsed_import(body: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        text = str(body.get("text") or "")
        if len(text) > MAX_BATCH_TEXT_CHARS:
            raise HTTPException(status_code=400, detail="导入内容过长，请分批导入。")
        parsed, repeated, errors = parse_batch_targets(
            text, set(),
            default_group=str(body.get("default_group") or ""),
            default_check_type=str(body.get("default_check_type") or "ping"),
            default_role=str(body.get("default_role") or "other"),
            default_snmp_community=str(body.get("default_snmp_community") or "public"),
            same_names=True,
        )
        return parsed, repeated, errors

    @router.post("/targets/batch-import/preview")
    def preview_import(body: JsonBody) -> dict[str, Any]:
        """What an import would meet; nothing is stored. ``index`` counts the lines that were understood."""
        parsed, repeated, errors = parsed_import(body)
        targets = current_targets()
        places, present, items = {triple_of(t): at for at, t in enumerate(targets)}, {id(t) for t in targets}, []
        for index, (target, conflicts) in enumerate(zip(parsed, find_conflicts(parsed, targets), strict=True)):
            there = already_there(target, places) is not None
            places.setdefault(triple_of(target), index)
            items.append({"index": index, "name": target["name"], "address": target["address"], "check_type": target["check_type"],
                          "exists": there, "conflicts": [] if there else [
                              found.view(present=id(found.other) in present, skip=True) for found in conflicts]})
        return {"items": items, "repeated": len(repeated), "errors": errors}

    @router.post("/targets/batch-import")
    def batch_import(body: JsonBody) -> dict[str, Any]:
        """``decisions`` for the conflicts of the preview, see ``app.core.import_conflicts``; without one
        a target is taken in on its own and marked as unclaimed."""
        parsed, repeated, errors = parsed_import(body)
        decisions = body.get("decisions") if isinstance(body.get("decisions"), dict) else {}
        with edit_lock:
            targets = current_targets()
            addresses = {t["check_id"]: t["address"] for t in targets if t.get("check_id")}
            done = merge(parsed, targets, decisions, lambda target, names: validate_target(
                target, existing_names=names, unchanged_address=addresses.get(target.get("check_id"))))
            settings = runtime.get_state_snapshot()["settings"]
            for old, new in zip(targets, done.targets, strict=False):  # new ones are at the end
                settings = moved_windows(settings, target_key(old), target_key(new)) or settings
            if done.created or done.updated:
                runtime.save_targets_and_settings(done.targets, settings)
        return {"created": done.created, "updated": done.updated, "unclaimed": done.unclaimed, "skipped": repeated + done.skipped,
                "errors": errors + done.errors}

    @router.post("/targets/unclaimed/resolve")
    def resolve_unclaimed(body: JsonBody) -> dict[str, Any]:
        """``items``: ``{"key", "action": separate | same_asset | update, "check_id": which of its hints}``."""
        items = body.get("items")
        if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
            raise HTTPException(status_code=400, detail="请选择要确认的目标。")
        with edit_lock:
            settings = runtime.get_state_snapshot()["settings"]
            try:
                targets, changed = resolve(current_targets(), items)
            except ValueError as error:
                raise _bad_request(error) from None
            for old, new in changed:
                settings = moved_windows(settings, old, new) or settings
            runtime.save_targets_and_settings(targets, settings)
        return {"resolved": len(items)}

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
            return {"target": saved(target)}

    @router.post("/targets/{key:path}/duplicate")
    def duplicate_target(key: str) -> dict[str, Any]:
        with edit_lock:
            targets = current_targets()
            original = targets[find(targets, key)]
            if has_login(str(original.get("address") or "")):
                raise HTTPException(status_code=400, detail=LOGIN_REFUSED)
            names = {str(t.get("name", "")) for t in targets}
            base = f"{original.get('name', '')} - 副本"
            name, counter = base, 2
            while name in names:
                name, counter = f"{base} {counter}", counter + 1
            clone = normalize_target({**claimed(without_ids(original)), "name": name})
            runtime.update_targets([*targets, clone])
            return {"target": saved(clone)}

    @router.post("/targets/{key:path}/mute")
    def mute_target(key: str, body: OptionalJsonBody = None) -> dict[str, Any]:
        body = body or {}
        now = datetime.now(timezone.utc).replace(microsecond=0)
        until: datetime | None
        if "until_iso" in body:
            try:
                until = read_iso(str(body["until_iso"])).astimezone(timezone.utc)
            except (ValueError, OverflowError, OSError):  # OSError: Windows, far years
                raise HTTPException(status_code=400, detail="静默截止时间格式无效。") from None
            if parse_utc(until.isoformat()) is None:  # so far away that it could not be read again
                raise HTTPException(status_code=400, detail="静默截止时间格式无效。")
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
            runtime.update_targets(share_ledger(targets, index) if set(changes) & set(LEDGER_FIELDS) else targets)
            return {"target": saved(targets[index], live=True)}

    @router.put("/targets/{key:path}/asset")
    def set_asset(key: str, body: JsonBody) -> dict[str, Any]:
        """``with``: the key of another check of the same device, or null for a device of its own."""
        with edit_lock:
            targets = current_targets()
            index = find(targets, key)
            other = targets[find(targets, str(body["with"]))] if body.get("with") else None
            if other is targets[index]:
                raise HTTPException(status_code=400, detail="请选择另一个目标。")
            if other is not None:
                targets = join_asset(targets, index, str(other["asset_id"]), other)
            else:
                targets = [{**claimed(t), "asset_id": new_id()} if at == index else t for at, t in enumerate(targets)]
            runtime.update_targets(targets)
            return {"target": saved(targets[index], live=True)}

    @router.post("/targets/{key:path}/replace-hardware")
    def replace_hardware(key: str, body: JsonBody) -> dict[str, Any]:
        """Another device under the same name and address: new ids for all its checks. The old one stays
        in the ledger with its history, as replaced by the new one."""
        changes = {name: str(body.get(name) or "").strip() for name in ("asset_tag", "warranty_until")}
        try:
            changes["warranty_until"] = validate_warranty_date(changes["warranty_until"])
        except ValueError as error:
            raise _bad_request(error) from None
        with edit_lock:
            targets = current_targets()
            old, asset = targets[find(targets, key)].get("asset_id"), new_id()
            replaced = [
                {**claimed(t), **changes, "asset_id": asset, "check_id": new_id()}
                if target_key(t) == key or old and t.get("asset_id") == old else t for t in targets]
            successors = {before["check_id"]: now for before, now in zip(targets, replaced, strict=True) if before is not now}
            runtime.update_targets(redirect_marks(replaced, successors))
            inspections = getattr(runtime, "snmp_inspections", None)
            if inspections is not None:  # the plans follow; whether the new device is read-only is to be confirmed
                inspections.replace_refs({ref: now["check_id"] for ref, now in successors.items()})
            return {"target": saved(targets[find(targets, key)])}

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
            "target": with_asset(row(target, runtime.get_live_result(key)), targets),
            "replaces": [asset for asset in runtime.database.list_assets()
                         if asset["replaced_by"] and asset["replaced_by"] == target.get("asset_id")],
            "summary": {
                "total": len(records),
                "up": up,
                "down": down,
                **shares.summary(),
                "avg_latency": round(sum(latencies) / len(latencies), 1) if latencies else None,
            },
            "history": [redact_shown(record, target.get("address")) for record in downsample_history(records)],
            "transitions": [redact_shown(change, target.get("address")) for change in extract_status_transitions(records)[:40]],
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
            draft = _draft_fields(body)
            merged = with_real_address(restore_target_secrets({**original, **draft}, original), original)
            try:
                updated = validate_target(merged, existing_names=others, unchanged_address=original.get("address"))
            except ValueError as error:
                raise _bad_request(error) from None
            changed = [updated if pos == index else t for pos, t in enumerate(targets)]
            if any(updated.get(name) != original.get(name) for name in LEDGER_FIELDS):
                changed = share_ledger(changed, index)
            save(changed, key, target_key(updated))
            return {"target": saved(updated)}

    @router.delete("/targets/{key:path}")
    def delete_target(key: str) -> dict[str, Any]:
        with edit_lock:
            targets = current_targets()
            index = find(targets, key)
            save([t for pos, t in enumerate(targets) if pos != index], key, None)
        return {"deleted": key}

    return router
