"""The login endpoints of the ledger, which is only read here. A password goes where the ledger says, not where a request says."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from app.session_host.errors import HostApiError

GENERAL_ADAPTERS = ("", "generic_password", "generic_captcha")  # for any page: nobody has tried them on this device


def endpoint_changed() -> HostApiError:
    return HostApiError(409, "ENDPOINT_CHANGED", "地址与台账中的登录入口不一致，请刷新后重试。")


def auto_submit_allowed(endpoint: Any, adapter: dict[str, Any]) -> bool:
    """May the form be sent without a click? Only if the user has turned it on for this way in, with a template made for the device
    that says what a login looks like that went well. ``adapter``: that very template, checked. The daemon asks this too, so that
    the page is told the same."""
    success = adapter.get("success") or {}
    return (endpoint["scheme"] in ("http", "https") and endpoint["auto_submit"] == 1 and (endpoint["adapter_id"] or "") not in GENERAL_ADAPTERS
            and bool(success.get("selector_present") or success.get("text_contains")))


def find_endpoint(data_dir: Path, asset_id: str, endpoint_id: str) -> dict[str, Any]:
    """The row of ``login_endpoint``, with the ``name`` of the asset and the ``config_json`` of its own template or None.
    ``auto_submit`` is 0 in a ledger that the daemon has not yet given this column."""
    path, row = data_dir / "ledger.db", None
    if path.is_file():
        try:
            with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=2.0)) as connection:
                connection.row_factory = sqlite3.Row
                row = connection.execute(
                    """SELECT e.*, a.name, t.config_json FROM login_endpoint e JOIN asset a USING (asset_id) LEFT JOIN login_adapter t ON t.adapter_id = e.adapter_id
                    WHERE e.endpoint_id = ? AND e.asset_id = ?""", (endpoint_id, asset_id)).fetchone()
        except sqlite3.Error:
            raise HostApiError(503, "LEDGER_UNAVAILABLE", "暂时无法读取台账，请稍后重试。") from None
    if row is None:
        raise HostApiError(404, "ENDPOINT_NOT_FOUND", "台账中没有这个登录入口，请刷新后重试。")
    return {"auto_submit": 0, **dict(row)}
