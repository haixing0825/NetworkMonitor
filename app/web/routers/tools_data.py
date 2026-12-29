"""Troubleshooting tools and data/report routes of the local service (spec §6).

Blocking work (SNMP, SSH, socket scans, SQLite) runs off the event loop:
plain ``def`` routes use FastAPI's thread pool, and the two scans that can
take long (port test, SNMP discovery) run in a worker thread whose stop
event is set when the browser disconnects.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import queue
import tempfile
import threading
import uuid
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Iterable, Iterator, Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from starlette.requests import Request as StarletteRequest

from app.core import snmp_check
from app.core.assets import export_asset_ledger_csv
from app.core.config_backup import (
    VENDOR_BACKUP_COMMANDS,
    backup_targets_batch,
    diff_config_snapshots,
    forget_host_key,
    list_device_snapshots,
    read_snapshot_text,
    summarize_backup_results,
)
from app.core.endpoint_locator import locate_endpoint, parse_locator_query
from app.core.ops_reports import (
    build_baseline_snapshot,
    build_ops_report_data,
    diff_baseline,
    load_baseline,
    render_html_ops_report,
    save_baseline,
)
from app.core.availability import NO_DATA, local_spans
from app.core.import_conflicts import Matched, find_conflicts, mark, match_configuration, with_identity
from app.core.maintenance import absorb_muted_until, group_ref, parse_windows, window_to_dict
from app.core import port_scan
from app.core.snmp_inspection.readonly_guard import validate_config_bundle, validate_custom_profile_raw
from app.core.snmp_profiles import (
    VENDOR_PROFILES,
    load_custom_profiles,
    normalize_oid_profile,
    save_custom_profiles,
    serialize_oid_profile,
)
from app.core.ssh_credentials import load_ssh_credentials, save_ssh_credentials
from app.core.target_schema import DEFAULT_GROUP, expand_ip_range, normalize_target
from app.core.topology import apply_lldp_suggestions
from app.core.web_server import is_loopback_host
from app.utils.config import (
    REDACTED_SETTING_KEYS,
    REDACTED_TARGET_KEYS,
    export_config_bundle,
    import_config_bundle,
    migrate_targets_list,
)
from app.utils.address import AddressError, check_new_address, has_login
from app.utils.csv_cells import safe_row
from app.utils.database import MonitorDatabase
from app.utils.netutil import is_safe_host_argument
from app.utils.redaction import redact_row, redact_shown, redact_text, safe_address, without_login
from app.web.routers.maintenance import stored_windows
from app.web.diag_stream import DiagCapacityError, LiveDiagManager
from app.web.routers.settings_system import validate_settings

JsonBody = Annotated[Any, Body()]
OptionalJsonBody = Annotated[Optional[dict[str, Any]], Body()]
MAX_DISCOVERY_ADDRESSES = 1024
MAX_IMPORT_BYTES = 20 * 1024 * 1024
MAX_REVIEW_CHARS = 2000
REPORT_DAYS = (7, 30)
BACKUP_VENDORS = ("auto", *VENDOR_BACKUP_COMMANDS)
_CANCEL_POLL_SECONDS = 0.3


class _UploadTooLarge(Exception):
    pass


def _attachment(filename: str) -> dict[str, str]:
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}


def _csv_stream(headers: list[str], rows: list[tuple[Any, ...]], *, address_at: int | None = None) -> Iterator[bytes]:
    """Without the logins that addresses may hold. ``address_at``: the column with the address of a row,
    whose login is then taken out of the other columns as well."""
    def shown(row: Iterable[Any]) -> list[Any]:
        cells = list(row)
        address = cells[address_at] if address_at is not None else None
        if address and has_login(str(address)):
            cells = [safe_address(cell) if cell == address else redact_text(cell, address) for cell in cells]
        return safe_row([without_login(cell) if isinstance(cell, str) and "@" in cell else cell for cell in cells])

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    buffer.write("﻿")
    writer.writerow(headers)
    for start in range(0, max(len(rows), 1), 2000):
        writer.writerows(map(shown, rows[start:start + 2000]))
        yield buffer.getvalue().encode("utf-8")
        buffer.seek(0)
        buffer.truncate()


async def _run_cancellable(request: Request, work: Callable[[threading.Event], Any]) -> Any:
    """Run ``work(stop_event)`` in a thread; set the event if the client goes away."""
    stop = threading.Event()
    job = asyncio.ensure_future(asyncio.to_thread(work, stop))
    while not job.done():
        done, _pending = await asyncio.wait({job}, timeout=_CANCEL_POLL_SECONDS)
        if not done and await request.is_disconnected():
            stop.set()
    return job.result()


def _drain(results: "queue.Queue[dict[str, Any]]") -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        try:
            item = results.get_nowait()
        except queue.Empty:
            return items
        if not item.get("done"):
            items.append(item)


_SECRET_SETTING_LABELS = {
    "wechat_webhook": "企业微信 Webhook",
    "dingtalk_webhook": "钉钉 Webhook",
    "dingtalk_secret": "钉钉加签密钥",
    "feishu_webhook": "飞书 Webhook",
    "feishu_secret": "飞书签名密钥",
    "custom_webhook_url": "自定义 Webhook 地址",
    "custom_webhook_headers": "自定义 Webhook Headers",
    "web_dashboard_password": "局域网大屏访问密码",
}


def _secrets_cleared_by(
    current_settings: dict[str, Any], current_targets: list[dict[str, Any]],
    new_settings: dict[str, Any], new_targets: list[dict[str, Any]],
) -> list[str]:
    """Warnings for secrets set now that the bundle would blank (a 脱敏导出 bundle)."""
    def filled(value: Any) -> bool:
        return bool(str(value or "").strip())

    settings_lost = [
        _SECRET_SETTING_LABELS.get(key, key) for key in REDACTED_SETTING_KEYS
        if filled(current_settings.get(key)) and not filled(new_settings.get(key))
    ]
    current_by_key = {MonitorDatabase.target_key(t): t for t in current_targets}
    targets_lost = []
    for target in new_targets:
        old = current_by_key.get(MonitorDatabase.target_key(target))
        if old is not None and any(filled(old.get(k)) and not filled(target.get(k)) for k in REDACTED_TARGET_KEYS):
            targets_lost.append(redact_text(str(target.get("name") or target.get("address") or ""), target.get("address")))
    notes_lost = [target for target in new_targets if filled((current_by_key.get(MonitorDatabase.target_key(target)) or {}).get("notes"))
                  and not filled(target.get("notes"))]
    warnings = []
    if settings_lost:
        warnings.append(f"配置包中没有{'、'.join(settings_lost)}（可能是脱敏导出），恢复后当前填写的这些密钥会被清空。")
    if targets_lost:
        shown = "、".join(targets_lost[:5]) + (f" 等 {len(targets_lost)} 个" if len(targets_lost) > 5 else "")
        warnings.append(f"配置包中 {shown} 监控目标的 SNMP 团体名或 v3 密钥为空（可能是脱敏导出），恢复后会被清空。")
    if notes_lost:
        warnings.append(f"配置包中有 {len(notes_lost)} 个监控目标没有运维备注（可能是脱敏导出），恢复后当前的备注会被清空。")
    return warnings


def _without_bad_addresses(
    new: list[dict[str, Any]], current: list[dict[str, Any]], decisions: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], list[int], list[str]]:
    """A bundle may hold addresses that are not taken in any more: each is left out and named, the rest
    goes on. Those that are monitored now, under the same name, stay as they are.

    Returns the targets, the decisions for them, where each one was in the bundle, and the warnings."""
    present = {MonitorDatabase.target_key(target) for target in current}
    kept, places, warnings = [], [], []
    for index, target in enumerate(new):
        try:
            if MonitorDatabase.target_key(target) not in present:
                check_new_address(str(target.get("address") or ""))
        except AddressError as error:
            name = redact_text(str(target.get("name") or f"第 {index + 1} 个目标"), target.get("address"))
            warnings.append(f"「{name}」未导入：{error}")
            continue
        kept.append(target)
        places.append(index)
    return kept, {str(at): decisions[str(index)] for at, index in enumerate(places) if str(index) in decisions}, places, warnings


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def build_tools_data_router(runtime: Any, diag: LiveDiagManager, edit_lock: threading.Lock) -> APIRouter:
    router = APIRouter()
    config = runtime.config
    database = runtime.database
    oid_lock = threading.Lock()
    cred_lock = threading.Lock()

    def snapshot() -> dict[str, Any]:
        return runtime.get_state_snapshot()

    def targets_by_key(keys: list[Any]) -> list[dict[str, Any]]:
        wanted = {str(k) for k in keys}
        return [t for t in snapshot()["targets"] if MonitorDatabase.target_key(t) in wanted]

    def credentials() -> list[dict[str, Any]]:
        return load_ssh_credentials(config.ssh_credentials_path)

    def public_credential(cred: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": cred["id"], "name": cred["name"], "username": cred["username"], "port": cred["port"],
            "vendor": cred.get("vendor", "auto"), "has_password": bool(cred.get("password_enc")),
        }

    # -- topology / LLDP ------------------------------------------------------
    @router.post("/tools/lldp-discover")
    def lldp_discover() -> dict[str, Any]:
        suggestions, scanned = snmp_check.discover_lldp_links(snapshot()["targets"])
        return {"suggestions": suggestions, "scanned": scanned}

    @router.post("/tools/lldp-apply")
    def lldp_apply(body: JsonBody) -> dict[str, Any]:
        raw = body.get("suggestions") if isinstance(body, dict) else None
        if not isinstance(raw, list):
            raise _bad("缺少要应用的 LLDP 建议。")
        selected = [
            {
                "child": item.get("child") or item.get("child_name"),
                "suggested_parent": item.get("suggested_parent") or item.get("parent_name"),
                "local_port": item.get("local_port", ""),
                "remote_port": item.get("remote_port", ""),
            }
            for item in raw if isinstance(item, dict)
        ]
        with edit_lock:
            updated, applied = apply_lldp_suggestions(snapshot()["targets"], selected)
            if applied:
                runtime.update_targets(updated)
        return {"applied": applied}

    # -- endpoint locator -----------------------------------------------------
    @router.post("/tools/locator")
    def locator(body: JsonBody) -> dict[str, Any]:
        query = str((body or {}).get("query") or "").strip()
        try:
            parse_locator_query(query)
            threshold = max(2, int((body or {}).get("trunk_mac_threshold", 8)))
        except (TypeError, ValueError) as error:
            raise _bad(str(error) or "请输入终端 IP 或 MAC 地址。") from None
        return locate_endpoint(query, snapshot()["targets"], trunk_mac_threshold=threshold)

    # -- custom OID profiles --------------------------------------------------
    @router.get("/tools/oid-profiles")
    def list_oid_profiles() -> list[dict[str, Any]]:
        return [serialize_oid_profile(p) for p in load_custom_profiles(config.custom_oid_profiles_path)]

    @router.get("/tools/oid-profiles/builtin")
    def builtin_oid_profiles() -> list[dict[str, Any]]:
        return [serialize_oid_profile(normalize_oid_profile(p)) for p in VENDOR_PROFILES]

    def save_profile(profile_id: str | None, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise _bad("模板格式无效。")
        with oid_lock:
            profiles = load_custom_profiles(config.custom_oid_profiles_path)
            index = next((i for i, p in enumerate(profiles) if p["id"] == profile_id), None)
            if profile_id is not None and index is None:
                raise HTTPException(status_code=404, detail="模板不存在。")
            new_id = profile_id or f"custom_{uuid.uuid4().hex[:8]}"
            try:
                validate_custom_profile_raw({**body, "id": new_id})
                draft = normalize_oid_profile({**body, "id": new_id})
            except ValueError as error:
                raise _bad(str(error)) from None
            if index is None:
                profiles.append(draft)
            else:
                profiles[index] = draft
            saved = save_custom_profiles(config.custom_oid_profiles_path, profiles)
        return {"profile": serialize_oid_profile(next(p for p in saved if p["id"] == new_id))}

    @router.post("/tools/oid-profiles/probe")
    def probe_oid_profile(body: JsonBody) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        address = str(body.get("address") or "").strip()
        if not is_safe_host_argument(address):
            raise _bad("设备地址不合法。")
        try:
            raw = body.get("profile") or {}
            validate_custom_profile_raw(raw)  # before anything is sent to the device
            profile = normalize_oid_profile(raw)
            port = int(body.get("port", 161))
        except (TypeError, ValueError) as error:
            raise _bad(str(error)) from None
        community = str(body.get("community") or "public").strip() or "public"
        return snmp_check.probe_oid_profile(address, profile, port=port, community=community)

    @router.post("/tools/oid-profiles")
    def create_oid_profile(body: JsonBody) -> dict[str, Any]:
        return save_profile(None, body)

    @router.put("/tools/oid-profiles/{profile_id}")
    def update_oid_profile(profile_id: str, body: JsonBody) -> dict[str, Any]:
        return save_profile(profile_id, body)

    @router.delete("/tools/oid-profiles/{profile_id}")
    def delete_oid_profile(profile_id: str) -> dict[str, Any]:
        with oid_lock:
            profiles = load_custom_profiles(config.custom_oid_profiles_path)
            remaining = [p for p in profiles if p["id"] != profile_id]
            if len(remaining) == len(profiles):
                raise HTTPException(status_code=404, detail="模板不存在。")
            save_custom_profiles(config.custom_oid_profiles_path, remaining)
        return {"deleted": profile_id}

    # -- SSH credentials and config backup -----------------------------------
    @router.get("/tools/ssh-credentials")
    def list_credentials() -> list[dict[str, Any]]:
        return [public_credential(c) for c in credentials()]

    def save_credential(cred_id: str | None, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise _bad("凭据格式无效。")
        draft = {
            "name": str(body.get("name") or "").strip(),
            "username": str(body.get("username") or "").strip(),
            "password": str(body.get("password") or ""),
            "port": body.get("port", 22),
            "vendor": str(body.get("vendor") or "auto").lower(),
        }
        if draft["vendor"] not in BACKUP_VENDORS:
            raise _bad("不支持的设备厂商。")
        with cred_lock:
            existing = credentials()
            index = next((i for i, c in enumerate(existing) if c["id"] == cred_id), None)
            if cred_id is not None and index is None:
                raise HTTPException(status_code=404, detail="凭据模板不存在。")
            if index is None:
                if not draft["password"]:
                    raise _bad("新建 SSH 凭据模板时必须填写密码。")
                existing.append(draft)
            else:
                draft["id"] = cred_id
                draft["password_enc"] = existing[index].get("password_enc", "")
                existing[index] = draft
            try:
                saved = save_ssh_credentials(config.ssh_credentials_path, existing)
            except ValueError as error:
                raise _bad(str(error)) from None
        return {"credential": public_credential(saved[index if index is not None else -1])}

    @router.post("/tools/ssh-credentials")
    def create_credential(body: JsonBody) -> dict[str, Any]:
        return save_credential(None, body)

    @router.put("/tools/ssh-credentials/{cred_id}")
    def update_credential(cred_id: str, body: JsonBody) -> dict[str, Any]:
        return save_credential(cred_id, body)

    @router.delete("/tools/ssh-credentials/{cred_id}")
    def delete_credential(cred_id: str) -> dict[str, Any]:
        with cred_lock:
            existing = credentials()
            remaining = [c for c in existing if c["id"] != cred_id]
            if len(remaining) == len(existing):
                raise HTTPException(status_code=404, detail="凭据模板不存在。")
            save_ssh_credentials(config.ssh_credentials_path, remaining)
        return {"deleted": cred_id}

    @router.post("/tools/config-backup/bind")
    def bind_backup(body: JsonBody) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        keys = body.get("target_keys")
        cred_id = str(body.get("credential_id") or "")
        vendor = str(body.get("vendor") or "auto").lower()
        if not isinstance(keys, list) or not keys:
            raise _bad("请选择要绑定的设备。")
        if cred_id and cred_id not in {c["id"] for c in credentials()}:
            raise _bad("凭据模板不存在。")
        if vendor not in BACKUP_VENDORS:
            raise _bad("不支持的设备厂商。")
        wanted = {str(k) for k in keys}
        with edit_lock:
            updated = []
            for target in snapshot()["targets"]:
                if MonitorDatabase.target_key(target) in wanted:
                    target = {**target, "ssh_credential_id": cred_id, "ssh_vendor": vendor}
                updated.append(target)
            runtime.update_targets(updated)
        return {"updated": len(wanted)}

    @router.post("/tools/config-backup/run")
    def run_backup(body: OptionalJsonBody = None) -> dict[str, Any]:
        keys = (body or {}).get("target_keys")
        subset = targets_by_key(keys) if isinstance(keys, list) else snapshot()["targets"]
        cred_by_id = {c["id"]: c for c in credentials()}
        eligible = [t for t in subset if str(t.get("ssh_credential_id") or "") in cred_by_id]
        if not eligible:
            raise _bad("所选设备都没有绑定 SSH 凭据模板。")
        room_for()
        results = backup_targets_batch(eligible, cred_by_id, config.ssh_credentials_path.parent, config.config_backups_dir)
        return {"results": results, "summary": summarize_backup_results(results)}

    @router.get("/tools/config-backup/snapshots/{device_name}")
    def snapshots(device_name: str) -> list[dict[str, Any]]:
        return list_device_snapshots(config.config_backups_dir, device_name)

    @router.get("/tools/config-backup/snapshots/{device_name}/{filename}")
    def snapshot_text(device_name: str, filename: str) -> PlainTextResponse:
        text = read_snapshot_text(config.config_backups_dir, device_name, filename)
        if not text:
            raise HTTPException(status_code=404, detail="配置快照不存在。")
        return PlainTextResponse(text, headers=_attachment(filename))

    @router.get("/tools/config-backup/diff")
    def config_diff(device: str = Query(...), old: str = Query(...), new: str = Query(...)) -> dict[str, Any]:
        old_text = read_snapshot_text(config.config_backups_dir, device, old)
        new_text = read_snapshot_text(config.config_backups_dir, device, new)
        if not old_text or not new_text:
            raise HTTPException(status_code=404, detail="配置快照不存在。")
        return {"lines": diff_config_snapshots(old_text, new_text, old_label=old, new_label=new)}

    @router.post("/tools/config-backup/forget-host-key")
    def forget_keys(body: JsonBody) -> dict[str, Any]:
        keys = (body or {}).get("target_keys") if isinstance(body, dict) else None
        if not isinstance(keys, list) or not keys:
            raise _bad("请选择设备。")
        cred_by_id = {c["id"]: c for c in credentials()}
        removed, errors = 0, []
        for target in targets_by_key(keys):
            cred = cred_by_id.get(str(target.get("ssh_credential_id") or ""))
            port = int(cred["port"]) if cred else 22
            try:
                if forget_host_key(config.ssh_credentials_path.parent, str(target.get("address") or ""), port):
                    removed += 1
            except Exception as error:  # report every device's outcome
                errors.append(f"{target.get('name')}：{error}")
        return {"removed": removed, "errors": errors}

    # -- maintenance baseline -------------------------------------------------
    @router.get("/tools/baseline")
    def baseline_info() -> dict[str, Any]:
        baseline = load_baseline(database)
        if not baseline:
            return {"exists": False}
        return {"exists": True, "label": baseline.get("label", ""), "created_at": baseline.get("created_at", ""),
                "count": len(baseline.get("items", {}))}

    @router.post("/tools/baseline/capture")
    def capture_baseline(body: OptionalJsonBody = None) -> dict[str, Any]:
        label = str((body or {}).get("label") or "").strip()[:100]
        baseline = build_baseline_snapshot(database.get_dashboard_snapshot(snapshot()["targets"]), label=label)
        save_baseline(database, baseline)
        return {"label": baseline.get("label", ""), "created_at": baseline.get("created_at", ""), "count": len(baseline["items"])}

    @router.post("/tools/baseline/compare")
    def compare_baseline() -> dict[str, Any]:
        baseline = load_baseline(database)
        if not baseline:
            raise HTTPException(status_code=409, detail="请先拍基线快照，保存维护前状态。")
        return diff_baseline(baseline, database.get_dashboard_snapshot(snapshot()["targets"]))

    # -- SNMP discovery -------------------------------------------------------
    @router.post("/tools/snmp-discover")
    async def snmp_discover(request: Request, body: JsonBody) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        addresses: list[str] = []
        seen: set[str] = set()
        for token in str(body.get("ranges") or "").replace("\n", ",").split(","):
            for _name, address in expand_ip_range(token.strip()) if token.strip() else []:
                if address not in seen:
                    if not is_safe_host_argument(address):
                        raise _bad("有地址不合法，请检查输入的网段。" if "@" in address else f"地址不合法：{address}")
                    seen.add(address)
                    addresses.append(address)
                    if len(addresses) > MAX_DISCOVERY_ADDRESSES:
                        raise _bad(f"单次最多扫描 {MAX_DISCOVERY_ADDRESSES} 个地址，请缩小网段。")
        if not addresses:
            raise _bad("请输入至少一个 IP 或网段范围。")
        try:
            port = int(body.get("port", 161))
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535:
            raise _bad("SNMP 端口必须在 1-65535 之间。")
        community = str(body.get("community") or "public").strip() or "public"
        version = "v1" if body.get("version") == "v1" else "v2c"

        def work(stop: threading.Event) -> list[dict[str, Any]]:
            return snmp_check.discover_snmp_devices(
                addresses=addresses, port=port, version=version, community=community, timeout=1.0, stop_event=stop,
            )

        devices = await _run_cancellable(request, work)
        existing = {str(t.get("address", "")).strip() for t in snapshot()["targets"]}
        return {"devices": [{**d, "existing": d.get("address") in existing} for d in devices], "scanned": len(addresses)}

    @router.post("/tools/snmp-discover/import")
    def snmp_import(body: JsonBody) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        devices = body.get("devices")
        if not isinstance(devices, list) or not devices:
            raise _bad("请先勾选至少一台待导入的设备。")
        group = str(body.get("group") or "").strip() or DEFAULT_GROUP
        community = str(body.get("community") or "public").strip() or "public"
        version = "v1" if body.get("version") == "v1" else "v2c"
        try:
            port = int(body.get("port", 161))
        except (TypeError, ValueError):
            raise _bad("SNMP 端口必须是数字。") from None
        with edit_lock:
            targets = snapshot()["targets"]
            used = {str(t.get("name", "")) for t in targets}
            created: list[dict[str, Any]] = []
            for dev in devices:
                address = str((dev or {}).get("address") or "").strip()
                if not is_safe_host_argument(address):
                    continue
                base = str(dev.get("sys_name") or address).strip()
                name = base if base not in used else f"{base} ({address})"
                used.add(name)
                created.append(normalize_target({
                    "name": name, "address": address, "check_type": "snmp",
                    "device_role": str(dev.get("device_role") or "other"), "group": group, "interval": 60,
                    "alert_enabled": True, "enabled": True,
                    "snmp_port": port, "snmp_version": version, "snmp_community": community,
                }))
            if created:
                created = [with_identity(target) for target in created]
                created = [mark(target, found) for target, found in zip(created, find_conflicts(created, targets), strict=True)]
                runtime.update_targets([*targets, *created])
        return {"created": [t["name"] for t in created], "unclaimed": [t["name"] for t in created if t.get("unclaimed")]}

    # -- port test and live diagnostics ---------------------------------------
    @router.post("/tools/port-test")
    async def port_test(request: Request, body: JsonBody) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        host = str(body.get("host") or "").strip()
        if not host or not is_safe_host_argument(host):
            raise _bad("主机地址不合法。")
        try:
            ports = port_scan.parse_ports(str(body.get("ports") or ""))
            timeout = float(body.get("timeout", 1.5))
            if not 0 < timeout <= 10:
                raise ValueError("超时时间需在 0-10 秒之间。")
        except (TypeError, ValueError) as error:
            raise _bad(str(error)) from None

        def work(stop: threading.Event) -> list[dict[str, Any]]:
            results: queue.Queue[dict[str, Any]] = queue.Queue()
            port_scan.scan_ports(host, ports, timeout, stop, results)
            return sorted(_drain(results), key=lambda item: int(item.get("port", 0)))

        return {"host": host, "results": await _run_cancellable(request, work)}

    @router.post("/tools/diag/start")
    def diag_start(body: JsonBody) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        try:
            task_id = diag.start_task(body.get("kind"), str(body.get("host") or "").strip())
        except DiagCapacityError as error:
            raise HTTPException(status_code=429, detail=str(error)) from None
        except ValueError as error:
            raise _bad(str(error)) from None
        return {"task_id": task_id}

    @router.get("/tools/diag/{task_id}/stream")
    async def diag_stream(task_id: str, request: Request) -> StreamingResponse:
        if task_id not in diag._tasks:
            raise HTTPException(status_code=404, detail="诊断任务不存在或已结束。")

        async def events() -> Any:
            lines = diag.stream_lines(task_id)
            try:
                async for line in lines:
                    if await request.is_disconnected():
                        return
                    yield f"event: line\ndata: {json.dumps({'text': line}, ensure_ascii=False)}\n\n"
                yield "event: end\ndata: {}\n\n"
            finally:
                await lines.aclose()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @router.post("/tools/diag/{task_id}/stop")
    def diag_stop(task_id: str) -> dict[str, bool]:
        return {"stopped": diag.stop_task(task_id)}

    # -- data exports, incident reviews, config bundle -------------------------
    def no_room(name: str = "") -> str:
        # A third of the database is about what the text of the history takes without the indexes.
        return runtime.storage.refuse_large(database.used_bytes() // 3 if name == "history" else 0)

    @router.get("/data/room")
    def room(file: str) -> dict[str, str]:
        """For links: a browser shows nothing of a download that is refused."""
        return {"refused": no_room(file)}

    def room_for(name: str = "") -> None:
        refused = no_room(name)
        if refused:
            raise HTTPException(status_code=507, detail=refused)

    @router.get("/data/export-history.csv")
    def export_history() -> StreamingResponse:
        room_for("history")
        headers = ["名称", "地址", "检测类型", "状态", "延迟(ms)", "错误信息", "检测时间", "详情", "检查项标识", "维护期间"]
        spans = {
            key: [(start.isoformat(), end.isoformat()) for start, end in local_spans(stored, datetime.min, datetime.max)]
            for key, stored in database.load_maintenance_spans("", "~").items()}

        starts = {key: [start for start, _end in own] for key, own in spans.items()}

        def rows() -> Any:
            keys = database.keys_now()
            for *record, check in database.export_rows():
                key = keys.get(check, f"{record[0]}|{record[1]}|{record[2]}")
                last = bisect_right(starts.get(key, ()), record[6]) - 1
                yield (*record, check or "", "是" if last >= 0 and record[6] < spans[key][last][1] else "")

        return StreamingResponse(_csv_stream(headers, list(rows()), address_at=1), media_type="text/csv; charset=utf-8",
                                 headers=_attachment("monitor_report.csv"))

    @router.get("/data/export-today-inspection.csv")
    def export_today_inspection() -> StreamingResponse:
        run = database.get_latest_inspection_run()
        run_id = (run or {}).get("run_id") or runtime.monitor.last_inspection_run_id
        if not run_id:
            raise HTTPException(status_code=404, detail="今天尚未生成网页巡检记录。")
        headers = ["名称", "地址", "检测类型", "状态", "延迟(ms)", "错误信息", "检测时间", "详情", "检测次数"]
        return StreamingResponse(_csv_stream(headers, database.inspection_export_rows(str(run_id)), address_at=1),
                                 media_type="text/csv; charset=utf-8", headers=_attachment("today_web_inspection.csv"))

    @router.get("/data/export-assets.csv")
    def export_assets() -> Response:
        targets = snapshot()["targets"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "assets.csv"
            export_asset_ledger_csv(path, targets, snapshot=database.get_dashboard_snapshot(targets), assets=database.list_assets())
            data = path.read_bytes()
        name = f"network_monitor_assets_{datetime.now().strftime('%Y%m%d')}.csv"
        return Response(data, media_type="text/csv; charset=utf-8", headers=_attachment(name))

    def report_data(days: int) -> dict[str, Any]:
        if days not in REPORT_DAYS:
            raise _bad("days 只能是 7 或 30。")
        data = build_ops_report_data(database, snapshot()["targets"], days=days)
        for incident in data.get("incidents", []):
            incident["incident_key"] = f"{incident.get('target_key')}|{incident.get('started_at')}"
        return data

    @router.get("/data/incidents")
    def incidents(days: int = Query(30)) -> dict[str, Any]:
        data = report_data(days)
        return {**data, **{part: [redact_shown(row) for row in data.get(part) or []] for part in ("targets", "incidents")}}

    @router.get("/data/export-availability.csv")
    def export_availability(days: int = Query(30)) -> StreamingResponse:
        room_for()
        if days not in (1, *REPORT_DAYS):
            raise _bad("days 只能是 1、7 或 30。")
        targets, now = snapshot()["targets"], datetime.now().replace(microsecond=0)
        start = now - timedelta(days=days)
        shares = database.get_time_shares(targets, start=start, end=now)

        def rows() -> Any:
            for target in targets:
                own = shares[database.target_key(target)]
                figures = own.summary()
                yield (target.get("name", ""), target.get("address", ""), str(target.get("check_type", "")).upper(),
                       group_ref(target), (now - timedelta(seconds=own.total)).isoformat(sep=" ") if own.total else "",
                       *(NO_DATA if figures[name] is None else f"{figures[name]:.2f}" for name in (
                           "coverage", "unknown_share", "maintenance_share", "availability", "clear_availability")),
                       target.get("check_id", ""))

        headers = ["名称", "地址", "类型", "分组", "统计起点", "覆盖率(%)", "未知占比(%)", "维护占比(%)",
                   "已观测可用率(%)", "扣除维护后可用率(%)", "检查项标识"]
        return StreamingResponse(_csv_stream(headers, list(rows()), address_at=1), media_type="text/csv; charset=utf-8",
                                 headers=_attachment(f"network_monitor_availability_{days}d_{now.strftime('%Y%m%d')}.csv"))

    @router.put("/data/incidents/{incident_key:path}/review")
    def review_incident(incident_key: str, body: JsonBody) -> dict[str, Any]:
        conclusion = str((body or {}).get("conclusion") or "") if isinstance(body, dict) else ""
        if len(conclusion) > MAX_REVIEW_CHARS:
            raise _bad(f"处理结论不能超过 {MAX_REVIEW_CHARS} 字。")
        database.save_incident_note(incident_key, conclusion)
        return {"incident_key": incident_key, "conclusion": conclusion.strip()}

    @router.get("/data/ops-report.html")
    def ops_report(days: int = Query(30), include_resolution: bool = Query(False)) -> HTMLResponse:
        """``include_resolution``: with the conclusions of the incident reviews, which are for internal use."""
        room_for()
        page = render_html_ops_report(report_data(days), include_resolution=include_resolution)
        name = f"network_ops_report_{days}d_{datetime.now().strftime('%Y%m%d')}.html"
        return HTMLResponse(page, headers=_attachment(name))

    @router.get("/data/config-bundle.zip")
    def config_bundle(redacted: bool = Query(False)) -> Response:
        snap = snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            export_config_bundle(path, snap["targets"], snap["settings"], redact_secrets=redacted,
                                 topology_layout=snap["topology_positions"])
            data = path.read_bytes()
        name = f"network_monitor_backup_{datetime.now().strftime('%Y%m%d')}.zip"
        return Response(data, media_type="application/zip", headers=_attachment(name))

    @router.post("/data/config-bundle/import")
    async def import_bundle(request: Request, dry_run: bool = Query(False)) -> dict[str, Any]:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_IMPORT_BYTES + 64 * 1024:
            raise HTTPException(status_code=413, detail="配置包不能超过 20 MB。")
        received = 0
        original_receive = request.receive

        async def capped_receive() -> Any:
            nonlocal received
            message = await original_receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_IMPORT_BYTES + 64 * 1024:
                    raise _UploadTooLarge
            return message

        try:
            form = await StarletteRequest(request.scope, capped_receive).form(max_files=1, max_fields=4)
        except _UploadTooLarge:
            raise HTTPException(status_code=413, detail="配置包不能超过 20 MB。") from None
        upload = form.get("file")
        try:
            decisions = json.loads(str(form.get("decisions") or "{}"))
        except (ValueError, RecursionError):
            decisions = None
        if not isinstance(decisions, dict):
            raise _bad("对冲突的选择格式无效，请重新预检。")

        def match(new: list[dict[str, Any]], current: list[dict[str, Any]], chosen: dict[str, Any]) -> Matched:
            try:
                return match_configuration(new, current, chosen)
            except ValueError as error:
                raise _bad(str(error)) from None

        if upload is None or isinstance(upload, str):
            raise _bad("请选择配置包文件。")
        data = await upload.read(MAX_IMPORT_BYTES + 1)
        if len(data) > MAX_IMPORT_BYTES:
            raise HTTPException(status_code=413, detail="配置包不能超过 20 MB。")

        def parse() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "bundle.zip"
                path.write_bytes(data)
                validate_config_bundle(path, max_member_bytes=MAX_IMPORT_BYTES)
                return import_config_bundle(path, max_member_bytes=MAX_IMPORT_BYTES)

        try:
            new_targets, new_settings = await asyncio.to_thread(parse)
        except Exception as error:  # zipfile.BadZipFile, JSON errors, ValueError
            raise _bad(f"无法读取配置包：{without_login(str(error))}") from None
        warnings: list[str] = []
        host = str(new_settings.get("web_dashboard_host") or "127.0.0.1")
        if new_settings.get("web_dashboard_enabled") and not str(new_settings.get("web_dashboard_password") or "").strip() \
                and not is_loopback_host(host):
            new_settings["web_dashboard_enabled"] = False
            warnings.append("配置包中的局域网只读大屏对外开放但没有访问密码，已自动关闭，请设置密码后再启用。")
        windows = new_settings.get("maintenance_windows")
        new_targets, windows, _changed = absorb_muted_until(
            new_targets, windows if isinstance(windows, list) else [], datetime.now(timezone.utc))
        usable, problems = parse_windows(windows)
        new_settings["maintenance_windows"] = [window_to_dict(window) for window in usable]
        warnings += problems
        try:
            new_settings = validate_settings(new_settings)
        except ValueError as error:
            raise _bad(f"配置包中的系统设置无效：{error}") from None
        in_bundle = [normalize_target(t) for t in migrate_targets_list(new_targets)]
        snapshot = runtime.get_state_snapshot()
        current = snapshot["targets"]
        normalized, chosen, places, left_out = _without_bad_addresses(in_bundle, current, decisions)
        matched = await asyncio.to_thread(match, normalized, current, chosen)
        warnings += _secrets_cleared_by(snapshot["settings"], snapshot["targets"], new_settings, normalized)
        lost = [window for window in stored_windows(snapshot["settings"]) if window not in usable]
        if lost:
            warnings.append(f"当前的 {len(lost)} 个维护窗口不在配置包中，恢复后会失效")
        if not dry_run:
            with edit_lock:
                current = runtime.get_state_snapshot()["targets"]
                normalized, chosen, places, left_out = _without_bad_addresses(in_bundle, current, decisions)
                matched = match(normalized, current, chosen)
                runtime.save_targets_and_settings(matched.targets, new_settings)
        warnings += [f"「{name}」与「{first}」是同一台设备，资产信息以「{first}」为准" for name, first in matched.overruled]
        warnings += left_out
        present = {id(target) for target in current}
        conflicts = [
            {"index": places[index], **redact_row({name: normalized[index][name] for name in ("name", "address", "check_type")}),
             "conflicts": [found.view(present=id(found.other) in present) for found in own]}
            for index, own in enumerate(matched.conflicts) if own]
        return {"targets": len(normalized), "applied": not dry_run, "warnings": warnings, "conflicts": conflicts,
                "kept": matched.kept, "added": len(normalized) - matched.kept, "gone": matched.gone}

    return router
