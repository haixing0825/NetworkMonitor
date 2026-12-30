"""The asset ledger and the ticket for the session host. Mounted by ``local_app`` only, never for the LAN."""
from __future__ import annotations

import importlib.util
from datetime import date
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Body, FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.ledger_export import as_csv, as_xlsx, table
from app.core.ledger_service import DEFAULT_PAGE, MAX_PAGE, LedgerError, LedgerService
from app.core.session_host_client import HostError

JsonBody = Annotated[dict[str, Any], Body()]
OptionalJsonBody = Annotated[Optional[dict[str, Any]], Body()]


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """``detail.message`` is what the page shows, ``code`` what it decides by."""
    return {"code": code, "detail": {"code": code, "message": message, **extra}}


def add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LedgerError)
    async def ledger_error(_request: Request, error: LedgerError) -> JSONResponse:
        return JSONResponse(error_body(error.code, error.message, **error.extra), status_code=error.status)

    @app.exception_handler(HostError)
    async def host_error(_request: Request, error: HostError) -> JSONResponse:
        return JSONResponse(error_body(error.code, error.message), status_code=error.http_status)


def ledger_of(runtime: Any) -> LedgerService:
    ledger = getattr(runtime, "ledger", None)
    if not isinstance(ledger, LedgerService):
        raise LedgerError(503, "LEDGER_UNAVAILABLE", "台账未启用，监控不受影响。")
    return ledger


def build_ledger_router(runtime: Any, app: FastAPI) -> APIRouter:
    router = APIRouter()

    @router.get("/ledger/assets")
    def list_assets(q: Annotated[str, Query(max_length=200)] = "", group: Optional[str] = None, frequent: Optional[bool] = None, cursor: str = "",
                    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = DEFAULT_PAGE, archived: bool = False) -> JSONResponse:
        # Straight to JSON: these are plain values, and a thousand assets need no second look.
        return JSONResponse(ledger_of(runtime).list_assets(q, group, frequent, cursor, limit, archived))

    @router.get("/ledger/assets/{asset_id}")
    def get_asset(asset_id: str) -> dict[str, Any]:
        return {"asset": ledger_of(runtime).get_asset(asset_id)}

    @router.post("/ledger/assets")
    def create_asset(body: JsonBody) -> dict[str, Any]:
        return {"asset": ledger_of(runtime).create_asset(body)}

    @router.patch("/ledger/assets/{asset_id}")
    def update_asset(asset_id: str, body: JsonBody) -> dict[str, Any]:
        return {"asset": ledger_of(runtime).update_asset(asset_id, body)}

    @router.delete("/ledger/assets/{asset_id}")
    def delete_asset(asset_id: str, delete_monitor: bool = False, delete_credentials: bool = False) -> dict[str, Any]:
        return ledger_of(runtime).delete_asset(asset_id, delete_monitor=delete_monitor, delete_credentials=delete_credentials)

    @router.post("/ledger/conflicts/ack")
    def acknowledge_conflicts(body: OptionalJsonBody = None) -> dict[str, Any]:
        return {"ok": True, "acknowledged": ledger_of(runtime).acknowledge_conflicts(body or {})}

    @router.get("/ledger/round-groups")
    def list_round_groups() -> dict[str, Any]:
        return {"items": ledger_of(runtime).list_round_groups()}

    @router.post("/ledger/round-groups", status_code=201)
    def create_round_group(body: JsonBody) -> dict[str, Any]:
        return {"group": ledger_of(runtime).create_round_group(body)}

    @router.patch("/ledger/round-groups/{group_id}")
    def update_round_group(group_id: str, body: JsonBody) -> dict[str, Any]:
        return {"group": ledger_of(runtime).update_round_group(group_id, body)}

    @router.delete("/ledger/round-groups/{group_id}")
    def delete_round_group(group_id: str) -> dict[str, Any]:
        ledger_of(runtime).delete_round_group(group_id)
        return {"deleted": True}

    @router.get("/ledger/adapters")
    def list_adapters() -> dict[str, Any]:
        return {"items": ledger_of(runtime).list_adapters()}

    @router.put("/ledger/adapters/{adapter_id}")
    def put_adapter(adapter_id: str, body: JsonBody) -> dict[str, Any]:
        return {"adapter": ledger_of(runtime).put_adapter(adapter_id, body)}

    @router.delete("/ledger/adapters/{adapter_id}")
    def delete_adapter(adapter_id: str) -> dict[str, Any]:
        ledger_of(runtime).delete_adapter(adapter_id)
        return {"deleted": True}

    @router.get("/ledger/export")
    def export(format: Literal["csv", "xlsx"] = "csv") -> Response:
        ledger = ledger_of(runtime)
        ledger.ready()
        if format == "xlsx" and importlib.util.find_spec("openpyxl") is None:
            raise LedgerError(501, "XLSX_NOT_AVAILABLE", "当前安装缺少 Excel 组件，请改用 CSV 导出。")
        with ledger.db.read() as connection:
            assets = connection.execute("SELECT * FROM asset WHERE archived = 0 ORDER BY name, asset_id").fetchall()
            rows = table(assets, ledger.endpoints_of(connection))
        kind = "text/csv; charset=utf-8" if format == "csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(as_csv(rows) if format == "csv" else as_xlsx(rows), media_type=kind,
                        headers={"Content-Disposition": f'attachment; filename="asset_ledger_{date.today():%Y%m%d}.{format}"'})

    @router.post("/ledger/imports/{import_id}/precheck")
    def precheck(import_id: str, _body: OptionalJsonBody = None) -> JSONResponse:
        return JSONResponse(ledger_of(runtime).imports.precheck(import_id))

    @router.post("/ledger/imports/{import_id}/commit")
    def commit(import_id: str, body: JsonBody) -> dict[str, Any]:
        return ledger_of(runtime).imports.commit(import_id, body)

    @router.post("/session-host/ticket")
    def ticket(request: Request, _body: OptionalJsonBody = None) -> dict[str, Any]:
        """The page takes this to ``host_url`` itself: passwords never pass through here."""
        ledger = ledger_of(runtime)
        found = ledger.host.ticket(request.headers["origin"])
        if not ledger.problem:
            ledger.settle_host()
        # The page was allowed to reach the port that the host had when the page was loaded.
        return {**found, "reload_required": app.state.session_host_url != found["host_url"]}

    return router
