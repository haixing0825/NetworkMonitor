"""What this computer can do, and opening a login endpoint of the ledger. Mounted by ``local_app`` only."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body

from app.core import capabilities, login_launcher
from app.core.ledger_service import LedgerError
from app.web.routers.ledger import ledger_of


def build_launcher_router(runtime: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/capabilities")
    def get_capabilities() -> dict[str, Any]:
        return capabilities.report()

    @router.post("/launcher/open")
    def open_endpoint(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
        """Only by the id of an endpoint: the page cannot have any other address opened."""
        endpoint_id, asset_id, mode = body.get("endpoint_id"), body.get("asset_id"), body.get("mode", "auto")
        if not isinstance(endpoint_id, str) or not endpoint_id or not (asset_id is None or isinstance(asset_id, str)) or set(body) - {"endpoint_id", "asset_id", "mode"}:
            raise LedgerError(400, "INVALID_INPUT", "请选择要打开的登录入口。")
        if mode not in login_launcher.OPEN_MODES:
            raise LedgerError(400, "INVALID_INPUT", "打开方式只能是 auto、embedded 或 external。")
        ledger = ledger_of(runtime)
        endpoint, asset = ledger.find_endpoint(endpoint_id, asset_id)
        try:
            return login_launcher.open_login(endpoint, asset, capabilities.report()["features"], lambda: ledger.adapter_of(endpoint), mode)
        except login_launcher.LaunchError as error:
            raise LedgerError(409, "CLIENT_NOT_AVAILABLE", str(error)) from None

    return router
