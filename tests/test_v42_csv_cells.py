"""Text from devices and people must not run as a formula in a spreadsheet."""
from __future__ import annotations

import csv
import io
import tempfile
import unittest
from pathlib import Path

from app.core.assets import export_asset_ledger_csv
from app.utils.csv_cells import safe_row
from app.web.routers.tools_data import _csv_stream

FORMULAS = ("=cmd|' /C calc'!A0", "+1+cmd", "-2+3+cmd", "@SUM(A1)", "\t=1+1", "\r=1+1", "  =1+1", "\ufeff=1+1", "＝1+1")


class CsvCellTests(unittest.TestCase):
    def test_formulas_become_text(self) -> None:
        self.assertEqual(safe_row(FORMULAS), ["'" + text for text in FORMULAS])

    def test_everything_else_stays(self) -> None:
        row = ["核心SW", "10.0.0.1", "", None, -3.5, 7, "-70", "+8.5", "-1e3", "2026-12-23T10:00:00", "a=b", "https://x.test/?q=-1"]
        self.assertEqual(safe_row(row), row)

    def test_web_exports(self) -> None:
        text = b"".join(_csv_stream(["名称", "延迟"], [(FORMULAS[0], -1.5)])).decode("utf-8-sig")
        self.assertEqual(list(csv.reader(io.StringIO(text)))[1], ["'" + FORMULAS[0], "-1.5"])

    def test_asset_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "assets.csv"
            export_asset_ledger_csv(path, [{"name": "=1+1", "address": "10.0.0.1", "check_type": "ping", "notes": "@x"}], assets=[
                {"asset_id": "a", "replaced_by": "b", "retired_at": "2026-12-23 10:00:00", "name": "=2", "address": "10.0.0.1",
                 "asset_tag": "@3", "location": "", "owner": "-x", "warranty_until": ""}])
            row, old = csv.DictReader(io.StringIO(path.read_text("utf-8-sig")))
        self.assertEqual((row["名称"], row["运维备注"]), ("'=1+1", "'@x"))
        self.assertEqual((old["名称"], old["资产编号"], old["负责人"]), ("'=2", "'@3", "'-x"))


if __name__ == "__main__":
    unittest.main()
