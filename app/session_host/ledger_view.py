"""The login endpoints of the ledger, which is only read here. A password goes where the ledger says, not where a request says."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from app.session_host.errors import HostApiError


def endpoint_changed() -> HostApiError:
    return HostApiError(409, "ENDPOINT_CHANGED", "地址与台账中的登录入口不一致，请刷新后重试。")


def find_endpoint(data_dir: Path, asset_id: str, endpoint_id: str) -> sqlite3.Row:
    """The row of ``login_endpoint``, with the ``name`` of the asset and the ``config_json`` of its own template or None."""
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
    return row
