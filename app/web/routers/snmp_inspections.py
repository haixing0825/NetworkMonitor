"""Routes of the SNMP inspection (design §6). Local session only; never mounted on the read-only LAN app.

Plain ``def``, so that SQLite and the robots never block the event loop. Fixed paths come before those with
``{plan_id}``.
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

from app.core.snmp_inspection.service import Conflict, NotFound, SnmpInspectionService

JsonBody = Annotated[dict[str, Any], Body()]
OptionalJsonBody = Annotated[Optional[dict[str, Any]], Body()]


@contextmanager
def _answers() -> Iterator[None]:
    try:
        yield
    except NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except Conflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


def _options(body: dict[str, Any] | None, *names: str) -> dict[str, Any]:
    """The fields of a body that a route knows."""
    return {name: value for name, value in (body or {}).items() if name in names}


def build_snmp_inspections_router(runtime: Any, edit_lock: threading.Lock) -> APIRouter:
    """``edit_lock`` is that of the target list: what is confirmed must not change in the meantime."""
    router = APIRouter(prefix="/snmp-inspections")

    def service() -> SnmpInspectionService:
        found = getattr(runtime, "snmp_inspections", None)
        if found is None:
            raise HTTPException(status_code=503, detail="SNMP 巡检服务未启动。")
        return found

    @router.get("/readonly-status")
    def readonly_status() -> dict[str, Any]:
        return {"items": service().readonly_status()}

    @router.post("/readonly-confirm")
    def readonly_confirm(body: JsonBody) -> dict[str, Any]:
        with _answers(), edit_lock:
            return service().confirm_readonly(body.get("target_refs"), body.get("note") or "")

    @router.post("/readonly-revoke")
    def readonly_revoke(body: JsonBody) -> dict[str, Any]:
        with _answers():
            return service().revoke_readonly(body.get("target_refs"))

    @router.get("/plans/template/morning")
    def morning_template() -> dict[str, Any]:
        return {"template": service().morning_template()}

    @router.post("/plans/check-conflict")
    def check_conflict(body: JsonBody) -> dict[str, Any]:
        with _answers():
            return service().check_conflict(body)

    @router.get("/plans")
    def list_plans() -> dict[str, Any]:
        return service().list_plans()

    @router.post("/plans")
    def create_plan(body: JsonBody) -> dict[str, Any]:
        with _answers():
            return {"plan": service().create_plan(body)}

    @router.put("/plans/{plan_id}")
    def update_plan(plan_id: str, body: JsonBody) -> dict[str, Any]:
        with _answers():
            return {"plan": service().update_plan(plan_id, body)}

    @router.post("/plans/{plan_id}/toggle")
    def toggle_plan(plan_id: str, body: JsonBody) -> dict[str, Any]:
        with _answers():
            return {"plan": service().toggle_plan(plan_id, body.get("enabled"))}

    @router.delete("/plans/{plan_id}")
    def delete_plan(plan_id: str) -> dict[str, Any]:
        with _answers():
            return service().delete_plan(plan_id)

    @router.post("/plans/{plan_id}/run-now")
    def run_now(plan_id: str, body: OptionalJsonBody = None) -> dict[str, Any]:
        with _answers():
            return service().run_now(plan_id, **_options(body, "send_after"))

    @router.post("/plans/{plan_id}/preview")
    def preview(plan_id: str, body: OptionalJsonBody = None) -> dict[str, Any]:
        with _answers():
            return service().preview(plan_id, **_options(body, "run_id", "report_mode", "hide_address"))

    @router.post("/channels/test-push")
    def test_push(body: JsonBody) -> dict[str, Any]:
        with _answers():
            return service().test_push(body.get("channels"), body.get("plan_name"))

    @router.post("/runs/{run_id}/resend")
    def resend(run_id: str, body: OptionalJsonBody = None) -> dict[str, Any]:
        with _answers():
            return service().resend(run_id, **_options(body, "channels", "failed_only", "include_unknown", "confirm_webhook_change"))

    @router.get("/runs")
    def list_runs(
        plan_id: str = "", date_from: str = "", date_to: str = "", collection_status: str = "", delivery_status: str = "",
        limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return {"runs": service().list_runs({
            "plan_id": plan_id, "date_from": date_from, "date_to": date_to, "collection_status": collection_status,
            "delivery_status": delivery_status, "limit": limit, "offset": offset})}

    @router.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        with _answers():
            return {"run": service().get_run(run_id)}

    return router
