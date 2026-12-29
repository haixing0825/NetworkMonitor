"""The ledger as a table for others: fixed columns, never credentials, account hints or notes (V4.4)."""
from __future__ import annotations

import csv
import io
import re
from typing import Any

from app.core.ledger_model import endpoint_url
from app.core.target_schema import DEVICE_ROLE_LABELS
from app.utils.csv_cells import safe_row
from app.utils.redaction import without_login

HEADERS = ("名称", "分组", "设备类型", "管理 IP", "资产编号", "位置", "负责人", "维保到期日", "常用", "登录入口")
_NOT_IN_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def table(assets: list[Any], endpoints: dict[str, list[Any]]) -> list[list[str]]:
    rows = [[
        asset["name"], asset["group_name"], DEVICE_ROLE_LABELS.get(asset["device_type"], "其他"), asset["mgmt_ip"], asset["asset_tag"], asset["location"],
        asset["owner"], asset["warranty_until"], "是" if asset["frequent"] else "否",
        "；".join(re.split(r"[?#]", endpoint_url(endpoint))[0] for endpoint in endpoints.get(asset["asset_id"], []))] for asset in assets]
    return [list(HEADERS), *(safe_row([without_login(str(cell)) for cell in row]) for row in rows)]


def as_csv(rows: list[list[str]]) -> bytes:
    out = io.StringIO(newline="")
    csv.writer(out).writerows(rows)
    return out.getvalue().encode("utf-8-sig", "replace")


def as_xlsx(rows: list[list[str]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    book = Workbook(write_only=True)
    sheet = book.create_sheet("资产台账")
    for row in rows:
        cells = []
        for text in row:
            cell = WriteOnlyCell(sheet, value=_NOT_IN_XML.sub("", text))
            cell.data_type = "s"  # text, whatever it looks like
            cells.append(cell)
        sheet.append(cells)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
