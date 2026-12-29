"""V4.4 module 5: an Excel or CSV file on its way through the host into the ledger and the vault. All data is made up."""
import asyncio
import http.client
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from openpyxl import Workbook
from openpyxl.chart import BarChart
from openpyxl.reader.excel import ExcelReader

from app.core.session_host_client import HostError as DaemonHostError
from app.core.session_host_client import SessionHostClient
from app.core.session_host_protocol import DISCOVERY_FILE, ROW_FIELDS
from app.session_host import backup_file, imports, table_reader
from app.session_host.errors import HostApiError
from app.session_host.web import create_host_app
from tests._local_session import page_token
from tests.test_v44_session_host_and_vault import FAST, MASTER, ORIGIN, PORT, SECRET, HostCase

REPO = Path(__file__).resolve().parents[1]
HEADERS = ["设备名称", "管理地址", "登录协议", "端口", "登录账号", "密码", "备用密码", "分组", "备注", "内部编号"]
ROWS = [["核心交换机", "192.0.2.1", "ssh", 22, "admin", "Pw-Secret-1", "Pw-Secret-2", "机房", "一楼", "INTERN-1"],
        ["防火墙", "https://192.0.2.2:8443/login", None, None, "root", 20240501, None, "机房", None, "INTERN-2"],
        ["无密码", "192.0.2.3", "https", None, "ops", None, None, None, None, None]]
SECRETS = ("Pw-Secret-1", "Pw-Secret-2", "20240501")


def xlsx(rows=None, sheets: dict[str, list] | None = None) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for name, content in (sheets or {"设备": rows if rows is not None else [HEADERS, *ROWS]}).items():
        sheet = book.create_sheet(name)
        for row in content:
            sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def repacked(raw: bytes, change) -> bytes:
    """The same archive with other contents: ``change`` gets a name and its bytes."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name in source.namelist():
            target.writestr(name, change(name, source.read(name)))
    return out.getvalue()


class ReaderTests(unittest.TestCase):
    def refused(self, code: str, raw: bytes, name: str = "a.xlsx", status: int = 422) -> HostApiError:
        with self.assertRaises(HostApiError) as caught:
            source = table_reader.open_table(raw, name)
            source.read(source.sheets[0])
        self.assertEqual((caught.exception.code, caught.exception.status), (code, status))
        return caught.exception

    def test_old_excel_and_backups_are_sent_elsewhere(self) -> None:
        self.refused("XLS_NOT_SUPPORTED", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(100), "a.xlsx", 415)
        self.refused("XLS_NOT_SUPPORTED", b"anything", "A.XLS", 415)
        self.refused("UNSUPPORTED_FILE", b"\x89PNG", "a.png", 415)
        backup = backup_file.pack({"sets": []}, "backup-password", FAST, "4.4")
        for name in ("x.nmvault", "x.csv", "x.xlsx"):
            self.refused("VAULT_BACKUP_FILE", backup, name)
        self.refused("VAULT_BACKUP_FILE", b"broken", "x.nmvault")

    def test_no_entities_in_any_encoding(self) -> None:
        for evil in (b'<!DOCTYPE x [<!ENTITY a "b">]>', b"<!doctype x>", b'<!ENTITY a SYSTEM "file:///etc/passwd">'):
            for part in ("xl/workbook.xml", "xl/worksheets/sheet1.xml", "[Content_Types].xml", "_rels/.rels"):
                self.refused("XML_NOT_ALLOWED", repacked(xlsx(), lambda name, data, part=part, evil=evil: evil + data if name == part else data))
        for coding in ("utf-16", "utf-16-le", "utf-32"):
            text = '<?xml version="1.0"?><!DOCTYPE x>'.encode(coding)
            self.refused("XML_NOT_ALLOWED", repacked(xlsx(), lambda name, data, text=text: text + data if name == "xl/workbook.xml" else data))
        self.refused("XML_NOT_ALLOWED", repacked(xlsx(), lambda name, data: b'<?xml version="1.0" encoding="cp037"?>' + data if name == "xl/workbook.xml" else data))

    def test_the_encoding_cannot_be_hidden_from_the_check(self) -> None:
        entity = '<!DOCTYPE workbook [<!ENTITY a "b">]><workbook/>'
        for evil in (("\ufeff" + " " * 40 + entity).encode("utf-16-le"), (" " * 40 + entity).encode("utf-16-le"),
                     b'<?xml version="1.0"' + b" " * 1000 + b'encoding="utf-16"?>' + entity.encode("utf-16-le"),
                     b'<?xml version="1.0"' + b" " * 1000 + b'encoding="utf-7"?><workbook/>',
                     "\ufeff<workbook/>".encode("utf-16-le"), "\ufeff<workbook/>".encode("utf-16-be")):
            with self.subTest(evil=evil[:24]):
                self.refused("XML_NOT_ALLOWED", repacked(xlsx(), lambda name, data, evil=evil: evil if name == "xl/workbook.xml" else data))

    def test_nothing_is_missed_behind_a_long_comment(self) -> None:
        """The parser puts off what it could not finish in one piece."""
        for size in (300_000, 600_000, 1_100_000):
            comment = "<!--" + "x" * size + "-->"
            for text in (comment + '<!DOCTYPE workbook [<!ENTITY a "b">]><workbook/>', comment + "<workbook/>"):
                with self.subTest(size=size, text=text[-20:]):
                    evil = ("\ufeff" + " " * 40 + text).encode("utf-16-le")
                    self.refused("XML_NOT_ALLOWED", repacked(xlsx(), lambda name, data, evil=evil: evil if name == "xl/workbook.xml" else data))

    def test_pictures_are_no_xml(self) -> None:
        raw = io.BytesIO(xlsx())
        with zipfile.ZipFile(raw, "a") as archive:
            archive.writestr("xl/media/image1.png", b"\x89PNG\r\n\x1a\n\0\0\0<" + bytes(range(256)) * 20)
        self.assertEqual(table_reader.open_table(raw.getvalue(), "a.xlsx").sheets, table_reader.open_table(xlsx(), "a.xlsx").sheets)

    def test_a_bomb_is_refused_before_it_is_unpacked(self) -> None:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for number in range(3):
                with archive.open(f"xl/{number}.bin", "w") as part:
                    for _ in range(40):
                        part.write(bytes(1024 * 1024))
        with mock.patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("unpacked")):
            self.refused("FILE_TOO_LARGE", out.getvalue(), status=413)
        self.refused("FILE_DAMAGED", b"PK\x03\x04 not an archive")

    def test_formulas_need_their_value(self) -> None:
        raw = xlsx([["名称", "密码"], ["x", "=1+1"]])
        self.assertNotIn("1+1", self.refused("FORMULA_WITHOUT_VALUE", raw).message)
        with_value = repacked(raw, lambda name, data: data.replace(b"<v></v>", b"<v>2</v>").replace(b"<v />", b"<v>2</v>").replace(b"<v/>", b"<v>2</v>"))
        source = table_reader.open_table(with_value, "a.xlsx")
        self.assertEqual(source.read("Sheet" if "Sheet" in source.sheets else source.sheets[0]).rows, [(2, ["x", "2"])])

    def test_the_limits(self) -> None:
        name = ["名称"]
        self.refused("TOO_MANY_ROWS", xlsx([name, *[["x"]] * 5001]), status=413)
        self.refused("TOO_MANY_COLUMNS", xlsx([[f"c{n}" for n in range(65)]]), status=413)
        self.refused("CELL_TOO_LARGE", xlsx([name, ["ä" * 2100]]), status=413)
        self.refused("TOO_MANY_ROWS", "名称\n".encode() + b"x\n" * 5001, "a.csv", 413)
        self.refused("TOO_MANY_COLUMNS", b"a," * 70 + b"\n", "a.csv", 413)
        self.refused("CELL_TOO_LARGE", b"a\n" + b"x" * 5000 + b"\n", "a.csv", 413)
        self.assertEqual(len(table_reader.open_table(xlsx([name, *[["x"]] * 5000]), "a.xlsx").read("设备").rows), 5000)
        self.refused("NO_ROWS", xlsx([[]]))
        self.refused("NO_ROWS", b"", "a.csv")

    def test_a_sparse_sheet_does_not_take_forever(self) -> None:
        raw = xlsx([["名称", "地址"], ["x", "y"], ["far", "away"]])
        for row in ("1048576", "99999999999"):
            far = repacked(raw, lambda name, data, row=row: data.replace(b'r="3"', f'r="{row}"'.encode()).replace(b'"A3"', f'"A{row}"'.encode()).replace(b'"B3"', f'"B{row}"'.encode())
                           if name.endswith("sheet1.xml") else data)
            begun = time.monotonic()
            self.refused("TOO_MANY_ROWS", far, status=413)
            self.assertLess(time.monotonic() - begun, 5)
        wide = repacked(raw, lambda name, data: data.replace(b'"B3"', b'"XFD3"') if name.endswith("sheet1.xml") else data)
        self.refused("TOO_MANY_COLUMNS", wide, status=413)

    def test_small_files_cannot_ask_for_hours_of_work(self) -> None:
        """A few kilobytes that unpack to millions of elements, or to rows of 16384 empty cells."""
        raw = xlsx([["名称", "地址"], ["x", "=1"]])

        def sheet(rows: bytes) -> bytes:
            return repacked(raw, lambda name, data: data.replace(b"<v></v>", b"<v>1</v>").replace(b"<v />", b"<v>1</v>").replace(b"<v/>", b"<v>1</v>")
                            .replace(b"</sheetData>", rows + b"</sheetData>") if name.endswith("sheet1.xml") else data)

        begun = time.monotonic()
        self.refused("TOO_MANY_CELLS", sheet(b"".join(b'<row r="%d"><c r="XFD%d"/></row>' % (n, n) for n in range(3, 5000))), status=413)
        self.assertLess(time.monotonic() - begun, 6)
        with mock.patch.object(table_reader, "_table", side_effect=AssertionError("went on")):
            self.refused("TOO_MANY_ROWS", sheet(b"<row/>" * 100_001), status=413)
        with mock.patch.object(ExcelReader, "read", side_effect=AssertionError("went on")):
            many = repacked(raw, lambda name, data: b"<sst>" + b"<si/>" * 3_000_000 + b"</sst>" if name == "xl/theme/theme1.xml" else data)
            self.refused("TOO_MANY_CELLS", many, status=413)

    def test_many_empty_sheets_share_one_limit_and_one_opening(self) -> None:
        raw = repacked(xlsx(sheets={f"s{n}": [] for n in range(12)}), lambda name, data: data.replace(b"</sheetData>", b"".join(
            b'<row r="%d"><c r="XFD%d"/></row>' % (n, n) for n in range(1, 151)) + b"</sheetData>") if "sheets/sheet" in name else data)
        with self.assertRaises(HostApiError) as caught:
            table_reader.open_table(raw, "a.xlsx").first()
        self.assertEqual(caught.exception.code, "TOO_MANY_CELLS")
        with mock.patch.object(ExcelReader, "read", autospec=True, side_effect=ExcelReader.read) as opened:
            source = table_reader.open_table(xlsx(sheets={**{f"s{n}": [] for n in range(5)}, "设备": [["名称", "地址"], ["x", "y"]]}), "a.xlsx")
            self.assertEqual(source.first()[0], "设备")
        self.assertEqual(opened.call_count, 2)  # for the names of the sheets, and for the tables

    def test_one_part_cannot_be_many_sheets(self) -> None:
        """Each of the sheets would be gone through again, as often as the file likes."""
        entry = b'<sheet name="%s" sheetId="%d" r:id="%s"/>'
        names = b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'

        def with_sheets(sheets: bytes, extra: bytes = b"") -> bytes:
            def change(name: str, data: bytes) -> bytes:
                if name == "xl/workbook.xml":
                    begin, end = data.index(b"<sheets>"), data.index(b"</sheets>")
                    return data[:begin] + b"<sheets " + names + b">" + sheets + data[end:]
                return data.replace(b"</Relationships>", extra + b"</Relationships>") if name == "xl/_rels/workbook.xml.rels" else data
            return repacked(xlsx(), change)

        self.assertEqual(table_reader.open_table(with_sheets(entry % (b"a", 1, b"rId1")), "a.xlsx").sheets, ["a"])
        second = b'<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="/xl/worksheets/sheet1.xml"/>'
        with mock.patch("openpyxl.reader.excel.ReadOnlyWorksheet", side_effect=AssertionError("went on")) as opened:
            for again, extra in ((b"rId1", b""), (b"rIdX", second)):
                self.refused("FILE_DAMAGED", with_sheets(entry % (b"a", 1, b"rId1") + entry % (b"b", 2, again), extra))
            opened.assert_not_called()

    def test_sheets_of_one_name_are_refused(self) -> None:
        """They are looked up by name: the first would be read for each of the others."""
        book = Workbook()
        book.create_sheet("b")
        out = io.BytesIO()
        book.save(out)
        same = repacked(out.getvalue(), lambda name, data: data.replace(b'name="b"', b'name="Sheet"') if name == "xl/workbook.xml" else data)
        self.assertEqual(table_reader.open_table(out.getvalue(), "a.xlsx").sheets, ["Sheet", "b"])
        self.refused("FILE_DAMAGED", same)

    def test_what_belongs_to_a_sheet_is_not_read(self) -> None:
        """Several spellings of a path lead to one list of relationships, which would be read for each of them."""
        out = io.BytesIO(xlsx())
        with zipfile.ZipFile(out, "a") as archive:
            archive.writestr("xl/worksheets/_rels/sheet1.xml.rels", b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        with mock.patch("openpyxl.reader.excel.get_dependents", side_effect=AssertionError("read them")):
            self.assertTrue(table_reader.open_table(out.getvalue(), "a.xlsx").first()[1].rows)

    def test_names_after_a_chart_do_not_matter(self) -> None:
        book = Workbook()
        book.create_chartsheet("图", 0).add_chart(BarChart())
        book["Sheet"].append(["名称", "地址"])
        book["Sheet"].append(["x", "y"])
        book["Sheet"].print_title_rows = "1:1"
        book["Sheet"].print_area = "A1:B2"
        out = io.BytesIO()
        book.save(out)
        self.assertEqual(table_reader.open_table(out.getvalue(), "a.xlsx").first()[1].rows, [(2, ["x", "y"])])

    def test_sheets_that_are_charts_are_passed_over(self) -> None:
        book = Workbook()
        book.active.append(["名称", "地址"])
        book.active.append(["x", "y"])
        book.create_chartsheet("图").add_chart(BarChart())
        out = io.BytesIO()
        book.save(out)
        with mock.patch("openpyxl.reader.excel.find_images", side_effect=AssertionError("read a drawing")):
            source = table_reader.open_table(out.getvalue(), "a.xlsx")
            self.assertEqual((len(source.sheets), source.first()[1].rows), (1, [(2, ["x", "y"])]))

    def test_without_the_excel_component_it_says_so(self) -> None:
        raw = xlsx()
        with mock.patch.dict(sys.modules, {"openpyxl": None}):
            self.refused("XLSX_NOT_AVAILABLE", raw, status=501)

    def test_empty_rows_and_columns_do_not_count(self) -> None:
        table = table_reader.open_table(xlsx([["资产清单"], [], ["名称", None, "地址", "名称", None], [], ["x", None, "y", "z", "lose"], [None, " "]]), "a.xlsx").read("设备")
        self.assertEqual((table.headers, table.rows), (["名称", "地址", "名称 (2)", "第 5 列"], [(5, ["x", "y", "z", "lose"])]))

    def test_csv_in_the_encodings_that_excel_writes(self) -> None:
        text = "名称,密码\r\n\"甲,乙\",\"p\"\"w\"\r\n"
        for coding in ("utf-8", "utf-8-sig", "gb18030"):
            table = table_reader.open_table(text.encode(coding), "a.csv").read("CSV")
            self.assertEqual((table.headers, table.rows), (["名称", "密码"], [(2, ["甲,乙", 'p"w'])]), coding)
        self.assertEqual(table_reader.open_table("名称;密码\nx;y,z\n".encode(), "a.csv").read("CSV").rows, [(2, ["x", "y,z"])])
        self.refused("ENCODING_NOT_SUPPORTED", "名称".encode("utf-16"), "a.csv")

    def test_values_as_they_are_seen(self) -> None:
        table = table_reader.open_table(xlsx([["a", "b", "c", "d"], [12345678, 1.5, True, date(2030, 1, 2)]]), "a.xlsx").read("设备")
        self.assertEqual(table.rows, [(2, ["12345678", "1.5", "是", "2030-01-02"])])


class ImportApiTests(HostCase):
    def upload(self, raw: bytes | None = None, name: str = "设备清单.xlsx", status: int = 200) -> dict:
        return self.ok("POST", "/imports", content=xlsx() if raw is None else raw, headers={"X-File-Name": quote(name)}, status=status)

    def map(self, import_id: str, mapping: dict, status: int = 200, **more) -> dict:
        return self.ok("PUT", f"/imports/{import_id}/mapping", {"mapping": mapping, **more}, status)

    def rows(self, import_id: str, offset: int = 0, limit: int = 500) -> dict:
        return self.internal("rows", {"import_id": import_id, "offset": offset, "limit": limit})

    def test_the_answer_to_an_upload(self) -> None:
        found = self.upload()
        self.assertLessEqual({"import_id", "filename", "sheets", "selected_sheet", "headers", "sample_rows", "suggested_mapping", "password_columns",
                              "normalized_preview", "total_rows"}, set(found))
        self.assertEqual((found["filename"], found["sheets"], found["selected_sheet"], found["headers"], found["total_rows"]), ("设备清单.xlsx", ["设备"], "设备", HEADERS, 3))
        self.assertEqual(found["suggested_mapping"], dict(zip(HEADERS, ["name", "address", "protocol", "port", "username", "password_a", "password_b", "group", "notes", ""], strict=True)))
        self.assertEqual(found["password_columns"], ["密码", "备用密码"])
        self.assertEqual(found["normalized_preview"][:2], [
            {"row_index": 2, "name": "核心交换机", "normalized_url": "ssh://192.0.2.1", "protocol": "ssh", "port": 22, "password_detected": True},
            {"row_index": 3, "name": "防火墙", "normalized_url": "https://192.0.2.2:8443/login", "protocol": "https", "port": 8443, "password_detected": True}])
        self.assertFalse(found["normalized_preview"][2]["password_detected"])

    def test_no_password_and_no_unmapped_value_is_shown(self) -> None:
        found = self.upload()
        mapped = self.map(found["import_id"], {**found["suggested_mapping"], "备注": "", "备用密码": ""})
        for text in (json.dumps(found, ensure_ascii=False), json.dumps(mapped, ensure_ascii=False)):
            for hidden in (*SECRETS, "INTERN-1"):
                self.assertNotIn(hidden, text)
        self.assertIn("一楼", json.dumps(found["sample_rows"], ensure_ascii=False))
        self.assertNotIn("一楼", json.dumps(mapped, ensure_ascii=False))
        for row in found["sample_rows"]:
            self.assertFalse({"密码", "备用密码", "内部编号"} & set(row))

    def test_a_column_that_is_mapped_to_a_password_is_one(self) -> None:
        found = self.upload(xlsx([["名称", "初始值"], ["x", "Hidden-1"]]))
        self.assertNotIn("Hidden-1", json.dumps(found))
        mapped = self.map(found["import_id"], {"名称": "name", "初始值": "password_a"})
        self.assertNotIn("Hidden-1", json.dumps(mapped))
        self.assertTrue(mapped["normalized_preview"][0]["password_detected"])

    def test_passwords_in_notes_and_addresses_are_not_shown(self) -> None:
        found = self.upload(xlsx([["名称", "地址", "密码", "备注"], ["x", "http://admin:Url-Secret@192.0.2.1/", "Note-Secret", "旧的是 Note-Secret"], ["y", "192.0.2.2", None, "密码：Free-Secret"]]))
        rows = self.rows(found["import_id"])
        for secret in ("Url-Secret", "Note-Secret", "Free-Secret"):
            self.assertNotIn(secret, json.dumps(found, ensure_ascii=False))
            self.assertNotIn(secret, json.dumps(rows, ensure_ascii=False))
        self.assertTrue(rows["rows"][0]["errors"])
        self.assertIn("备注", rows["rows"][1]["errors"][0])
        self.map(found["import_id"], {**found["suggested_mapping"], "备注": ""})  # without that column the row can be used
        self.assertNotIn("errors", self.rows(found["import_id"])["rows"][1])

    def test_a_password_column_goes_nowhere_else(self) -> None:
        found = self.upload(xlsx([["名称", "enable口令", "SNMP community", "备注"], ["x", "E-Secret", "C-Secret", "n"]]))
        self.assertEqual(found["password_columns"], ["enable口令", "SNMP community"])
        self.assertEqual((found["suggested_mapping"]["enable口令"], found["suggested_mapping"]["SNMP community"]), ("", ""))
        for field in ("notes", "name", "username", "location", "address", "group"):
            answer = self.map(found["import_id"], {"名称": "", "enable口令": field}, 422)
            self.assertEqual(answer["code"], "PASSWORD_COLUMN_FORBIDDEN")
        for wrong in ({"名称": "nonsense"}, {"没有": "name"}, {"名称": "name", "备注": "name"}, {"名称": 1}):
            self.assertEqual(self.map(found["import_id"], wrong, 400)["code"], "INVALID_INPUT")
        self.map(found["import_id"], {"名称": "name", "enable口令": "password_b"})
        self.assertEqual(self.rows(found["import_id"])["rows"][0]["credential"], {"slots": ["B"]})

    def test_a_column_about_passwords_is_not_taken_for_one(self) -> None:
        found = self.upload(xlsx([["名称", "密码修改日期", "密码"], ["x", "2020-01-01", "Real-1"]]))
        self.assertEqual(found["suggested_mapping"], {"名称": "name", "密码修改日期": "", "密码": "password_a"})

    def test_rows_for_the_daemon(self) -> None:
        found = self.upload()
        answer = self.rows(found["import_id"])
        self.assertEqual((answer["filename"], answer["total"], [row["row_no"] for row in answer["rows"]]), ("设备清单.xlsx", 3, [2, 3, 4]))
        for row in answer["rows"]:
            self.assertLessEqual(set(row), set(ROW_FIELDS))
        first, second, third = answer["rows"]
        self.assertEqual((first["mgmt_ip"], first["group_name"], first["credential"]), ("192.0.2.1", "机房", {"slots": ["A", "B"]}))
        self.assertEqual((first["notes"], "notes" in second), ("一楼", False))
        self.assertEqual(second["credential"], {"slots": ["A"]})
        self.assertNotIn("credential", third)
        endpoint, = second["endpoints"]
        self.assertEqual({name: endpoint[name] for name in ("kind", "scheme", "host", "port", "path", "username_hint", "is_primary")},
                         {"kind": "web", "scheme": "https", "host": "192.0.2.2", "port": 8443, "path": "/login", "username_hint": "root", "is_primary": True})
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(answer))
        self.assertEqual([row["row_no"] for row in self.rows(found["import_id"], 1, 1)["rows"]], [3])

    def test_rows_that_cannot_be_used_say_why(self) -> None:
        found = self.upload(xlsx([["名称", "地址", "协议", "端口"], ["a", "192.0.2.1", "telnet", None], ["b", "192.0.2.1", None, "99999"], ["c", "bad host!", None, None],
                                  ["d", "192.0.2.1", "远程桌面", None], ["e", "2001:db8::1", None, 2222]]))
        rows = self.rows(found["import_id"])["rows"]
        self.assertEqual([bool(row.get("errors")) for row in rows], [True, True, True, False, False])
        self.assertEqual([(row["endpoints"][0]["kind"], row["endpoints"][0]["host"], row["endpoints"][0]["port"]) for row in rows[3:]], [("rdp", "192.0.2.1", 3389), ("web", "2001:db8::1", 2222)])
        self.assertEqual(found["normalized_preview"][4]["normalized_url"], "http://[2001:db8::1]:2222")

    def test_another_sheet(self) -> None:
        found = self.upload(xlsx(sheets={"说明": [["请看下一页"]], "设备": [["名称", "密码"], ["x", "S-1"]], "旧": [["主机名", "口令"], ["y", "S-2"]]}))
        self.assertEqual(found["sheets"], ["说明", "设备", "旧"])
        other = self.map(found["import_id"], found["suggested_mapping"], sheet="旧")
        self.assertEqual((other["selected_sheet"], other["headers"], other["suggested_mapping"]), ("旧", ["主机名", "口令"], {"主机名": "name", "口令": "password_a"}))
        self.assertEqual(self.rows(found["import_id"])["rows"][0]["name"], "y")
        self.assertEqual(self.map(found["import_id"], {}, 400, sheet="nichts")["code"], "INVALID_INPUT")

    def test_one_file_at_a_time_for_fifteen_minutes(self) -> None:
        first = self.upload()["import_id"]
        second = self.upload()["import_id"]
        self.internal("rows", {"import_id": first, "offset": 0, "limit": 1}, 404)
        self.clock.now += 14 * 60
        self.rows(second)
        self.clock.now += 61
        self.host.tick()
        self.assertIsNone(self.host.imports._staged)
        self.internal("rows", {"import_id": second, "offset": 0, "limit": 1}, 404)
        third = self.upload()["import_id"]
        self.assertEqual(self.ok("DELETE", f"/imports/{second}"), {"deleted": True})
        self.rows(third)
        self.assertEqual(self.ok("DELETE", f"/imports/{third}"), {"deleted": True})
        self.internal("rows", {"import_id": third, "offset": 0, "limit": 1}, 404)
        self.refused(404, "IMPORT_NOT_FOUND", "PUT", f"/imports/{third}/mapping", {"mapping": {}})

    def test_a_file_that_is_too_large_is_not_read_to_its_end(self) -> None:
        parts, answers = [], []

        async def receive() -> dict:  # says nothing about its size and never ends
            parts.append(1)
            return {"type": "http.request", "body": bytes(1024 * 1024), "more_body": True}

        async def send(message: dict) -> None:
            answers.append(message)

        headers = {"host": f"127.0.0.1:{PORT}", "origin": ORIGIN, "x-nm-host-session": self.token, "x-file-name": "a.csv"}
        scope = {"type": "http", "method": "POST", "path": "/api/host/imports", "query_string": b"", "scheme": "http", "server": ("127.0.0.1", PORT),
                 "headers": [(name.encode(), value.encode()) for name, value in headers.items()]}
        with mock.patch.object(table_reader, "open_table", side_effect=AssertionError("read")):
            self.assertEqual(self.upload(bytes(10 * 1024 * 1024 + 1), "a.csv", 413)["code"], "FILE_TOO_LARGE")
            asyncio.run(create_host_app(self.host, SECRET, PORT)(scope, receive, send))
        self.assertEqual((answers[0]["status"], len(parts)), (413, 11))

    def test_the_answers_of_the_reader_get_to_the_page(self) -> None:
        self.assertEqual(self.upload(b"\xd0\xcf\x11\xe0", "a.xls", 415)["code"], "XLS_NOT_SUPPORTED")
        self.assertIn(".xlsx", self.upload(b"\xd0\xcf\x11\xe0", "a.xls", 415)["detail"]["message"])
        self.assertIn("恢复", self.upload(backup_file.pack({}, "backup-password", FAST, "4.4"), "a.xlsx", 422)["detail"]["message"])

    def test_nothing_touches_the_disk(self) -> None:
        self.init()
        before = {path: path.stat().st_mtime_ns for path in self.data.rglob("*")}
        with mock.patch("tempfile.NamedTemporaryFile", side_effect=AssertionError), mock.patch("tempfile.mkstemp", side_effect=AssertionError), \
                mock.patch("tempfile.TemporaryFile", side_effect=AssertionError), mock.patch("tempfile.SpooledTemporaryFile", side_effect=AssertionError):
            found = self.upload()
            self.map(found["import_id"], found["suggested_mapping"])
            self.rows(found["import_id"])
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.data.rglob("*")}, before)

    def test_a_file_without_names_of_columns_is_not_shown(self) -> None:
        answer = self.upload("核心,192.0.2.1,admin,Pw-Head-1\n边缘,192.0.2.2,admin,Pw-Head-2\n".encode(), "a.csv", 422)
        self.assertEqual(answer["code"], "HEADER_NOT_FOUND")
        self.assertNotIn("Pw-Head", json.dumps(answer))

    def test_five_thousand_rows_are_quick(self) -> None:
        self.init()
        raw = xlsx([HEADERS, *[[f"d{n}", f"192.0.2.{n % 250}", "ssh", 22, "admin", f"Pw-{n}", f"Pb-{n}", "g", "n", "x"] for n in range(5000)]])
        begun = time.monotonic()
        found = self.upload(raw)
        items = [{"row_no": n + 2, "asset_id": f"{n:032x}"} for n in range(5000)]
        total = sum(len(self.rows(found["import_id"], offset)["rows"]) for offset in range(0, 5000, 500))
        staging = time.monotonic()
        self.internal("stage", {"op_id": "op1", "import_id": found["import_id"], "items": items})
        staged = time.monotonic()
        self.internal("activate", {"op_id": "op1"})
        self.assertEqual(total, 5000)
        self.assertLess(staged - staging, 8)  # the daemon waits ten seconds
        self.assertLess(time.monotonic() - staged, 8)
        self.assertLess(time.monotonic() - begun, 40)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM credential_slot WHERE state = 'active'"), [(10000,)])


DAEMON = """
import logging, os, sys, threading
from pathlib import Path
from tests.test_v44_ledger_and_rollback import start
from app.core.ledger_service import LedgerService
from app.core.session_host_client import SessionHostClient
from app.web.servers import DualWebServerManager
root, run, stop = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
runtime = start(root).runtime
runtime.ledger.host = SessionHostClient(lambda: run)
if stop:
    def reached(self, state):
        if state == stop:
            os._exit(77)
    LedgerService._reached = reached
manager = DualWebServerManager(runtime, on_show_window=lambda: None, logger=logging.getLogger("test-v44"), static_dir=root / "web")
port = manager.start_local()
print(port, manager.auth._peek_latest_code_for_test() if manager.auth.issue_bootstrap_file(root) else "", flush=True)
threading.Event().wait()
"""


class Page:
    """What the page in the browser does, over real HTTP."""

    def __init__(self, port: int, code: str) -> None:
        self.port, self.origin, self.host_port, self.session, self.token, self.cookie = port, f"http://127.0.0.1:{port}", 0, "", "", ""
        status, body = self.request(port, "POST", "/api/auth/bootstrap", f"code={quote(code)}".encode(), {"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 200, body[:300]
        self.session = page_token(body.decode())

    def request(self, port: int, method: str, path: str, raw: bytes | None, headers: dict) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            connection.request(method, path, raw, {"Origin": self.origin, **headers})
            response = connection.getresponse()
            self.cookie = (response.headers.get("Set-Cookie") or self.cookie).partition(";")[0]
            return response.status, response.read()
        finally:
            connection.close()

    def daemon(self, method: str, path: str, body=None) -> tuple[int, dict]:
        status, raw = self.request(self.port, method, "/api/local" + path, None if body is None else json.dumps(body).encode(),
                                   {"X-NM-Session": self.session, "Cookie": self.cookie, "X-NM-Requested-With": "1", "Content-Type": "application/json"})
        return status, json.loads(raw)

    def enter(self) -> None:
        status, ticket = self.daemon("POST", "/session-host/ticket", {})
        assert status == 200, ticket
        self.host_port = int(ticket["host_url"].rsplit(":", 1)[1])
        status, body = self.request(self.host_port, "POST", "/api/host/auth/exchange", json.dumps({"ticket": ticket["ticket"]}).encode(), {"Content-Type": "application/json"})
        assert status == 200, body
        self.token = json.loads(body)["session_token"]

    def host(self, method: str, path: str, body=None, raw: bytes | None = None, **headers) -> tuple[int, dict]:
        status, answer = self.request(self.host_port, method, "/api/host" + path, raw if body is None else json.dumps(body).encode(), {"X-NM-Host-Session": self.token, **headers})
        return status, json.loads(answer)


class TwoProcessTests(unittest.TestCase):
    """The real daemon and the real ``--session-host``, each in its own process."""

    def setUp(self) -> None:
        from tests.test_v44_ledger_and_rollback import write_v43_root

        logging.getLogger("test-v44").setLevel(logging.CRITICAL)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.run_dir = Path(tmp.name) / "app", Path(tmp.name) / "run"
        self.run_dir.mkdir()
        write_v43_root(self.root)
        (self.root / "web").mkdir()
        (self.root / "web" / "index.html").write_text("<html><head></head></html>", encoding="utf-8")

    @staticmethod
    def _kill_tree(process: subprocess.Popen) -> None:
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                process.kill()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)

    def spawn(self, command: list[str], **options) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-B", *command], cwd=REPO, **options)
        self.addCleanup(self._kill_tree, process)
        return process

    def start_host(self) -> subprocess.Popen:
        (self.run_dir / DISCOVERY_FILE).unlink(missing_ok=True)
        process = self.spawn(["-m", "app.main", "--session-host", "--runtime-dir", str(self.run_dir), "--data-dir", str(self.root / "data")])
        client, end = SessionHostClient(lambda: self.run_dir), time.monotonic() + 20
        while True:
            try:
                client.call("status", {})
                return process
            except DaemonHostError:
                self.assertLess(time.monotonic(), end)
                time.sleep(0.05)

    def start_daemon(self, stop: str = "") -> tuple[subprocess.Popen, Page]:
        process = self.spawn(["-c", DAEMON, str(self.root), str(self.run_dir), stop], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        port, code = process.stdout.readline().split()
        return process, Page(int(port), code)

    def sql(self, name: str, query: str) -> list[tuple]:
        connection = sqlite3.connect(self.root / "data" / name)
        try:
            return connection.execute(query).fetchall()
        finally:
            connection.close()

    def upload(self, page: Page, raw: bytes, name: str = "设备.xlsx") -> dict:
        status, found = page.host("POST", "/imports", raw=raw, **{"X-File-Name": quote(name), "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200, found)
        self.assertEqual(page.host("PUT", f"/imports/{found['import_id']}/mapping", {"sheet": found["selected_sheet"], "mapping": found["suggested_mapping"]})[0], 200)
        return found

    def commit(self, page: Page, import_id: str, key: str = "k", **more) -> tuple[int, dict]:
        status, seen = page.daemon("POST", f"/ledger/imports/{import_id}/precheck", {})
        self.assertEqual(status, 200, seen)
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(seen))
        decisions = [{"row_no": row["row_no"], "action": row["suggested_action"]} for row in seen["rows"]]
        return page.daemon("POST", f"/ledger/imports/{import_id}/commit", {"idempotency_key": key, "precheck_digest": seen["precheck_digest"], "decisions": decisions, **more})

    def nowhere_on_disk(self) -> None:
        for path in (*self.root.rglob("*"), *self.run_dir.rglob("*")):
            if path.is_file():
                raw = path.read_bytes()
                for secret in (*SECRETS, MASTER):
                    self.assertNotIn(secret.encode(), raw, path)

    def test_a_file_through_all_four_steps(self) -> None:
        self.start_host()
        _daemon, page = self.start_daemon()
        page.enter()
        self.assertEqual(page.host("POST", "/vault/init", {"master_password": MASTER})[1]["state"], "unlocked")
        for raw, name, account in ((xlsx(), "设备.xlsx", "admin"), ("名称,地址,账号,密码\n乙机,192.0.2.77,csvuser,Pw-Secret-1\n".encode("gb18030"), "b.csv", "csvuser")):
            found = self.upload(page, raw, name)
            status, done = self.commit(page, found["import_id"], name)
            self.assertEqual((status, done["credentials"], done["errors"]), (200, "active", 0), done)
            created = next(item for item in done["items"] if item["asset_id"] and item["row_no"] == 2)
            status, sets = page.host("GET", f"/vault/sets?asset_id={created['asset_id']}")
            self.assertEqual((status, [entry["username"] for entry in sets]), (200, [account]))
            status, shown = page.host("POST", f"/vault/sets/{sets[0]['set_id']}/slots/A/reveal", {"master_password": MASTER})
            self.assertEqual(shown, {"password": "Pw-Secret-1", "ttl_seconds": 15})
            page.host("PUT", f"/vault/sets/{sets[0]['set_id']}/slots/A", {"password": "Pw-Secret-1", "expires_at": date.today().isoformat()})
        # The names come from the ledger, which the daemon has open at the same time.
        self.assertEqual({row["asset_name"] for row in page.host("GET", "/vault/expiring")[1]}, {"核心交换机", "乙机"})
        self.assertEqual({state for (state,) in self.sql("ledger.db", "SELECT state FROM op_log")}, {"done"})
        self.assertEqual(self.sql("ledger.db", "SELECT notes FROM asset WHERE name = '核心交换机'"), [("一楼",)])
        self.assertEqual({state for (state,) in self.sql("vault.db", "SELECT state FROM host_op")}, {"active"})
        self.nowhere_on_disk()

    def test_locked_the_import_leaves_nothing(self) -> None:
        self.start_host()
        _daemon, page = self.start_daemon()
        page.enter()
        page.host("POST", "/vault/init", {"master_password": MASTER})
        page.host("POST", "/vault/lock", {})
        found = self.upload(page, xlsx())
        assets = self.sql("ledger.db", "SELECT COUNT(*) FROM asset")
        status, refused = self.commit(page, found["import_id"])
        self.assertEqual((status, refused["code"], refused["detail"]["message"]), (423, "VAULT_LOCKED", "保险箱已锁定，请先解锁后再提交含密码的导入。"))
        self.assertEqual(self.sql("ledger.db", "SELECT COUNT(*) FROM asset"), assets)
        self.assertEqual(self.sql("vault.db", "SELECT COUNT(*) FROM credential_slot"), [(0,)])
        self.assertEqual(page.host("POST", "/vault/unlock", {"master_password": MASTER})[0], 200)
        self.assertEqual(self.commit(page, found["import_id"])[1]["credentials"], "active")  # the file is still there

    def test_whoever_is_killed_both_sides_agree_afterwards(self) -> None:
        """The daemon dies at a step; the host is killed too, and starts again locked."""
        saved = self.root.with_name("saved")
        shutil.copytree(self.root, saved)
        for step, written in (("prepared", False), ("stage_sent", False), ("staged", False), ("monitor_written", True), ("ledger_written", True), ("activate_sent", True)):
            with self.subTest(step=step):
                shutil.rmtree(self.root)
                shutil.copytree(saved, self.root)
                host = self.start_host()
                daemon, page = self.start_daemon(step)
                page.enter()
                page.host("POST", "/vault/init", {"master_password": MASTER})
                found = self.upload(page, xlsx())
                with self.assertRaises((http.client.HTTPException, ConnectionError)):
                    self.commit(page, found["import_id"], create_monitors=True)
                self.assertEqual(daemon.wait(20), 77)
                self._kill_tree(host)
                second = self.start_host()
                daemon, page = self.start_daemon()
                page.enter()  # asking for a ticket settles what was left
                self.assertEqual({state for (state,) in self.sql("ledger.db", "SELECT state FROM op_log")}, {"done" if written else "rolled_back"})
                self.assertEqual(self.sql("vault.db", "SELECT COUNT(*) FROM credential_slot WHERE state = 'pending'"), [(0,)])
                self.assertEqual(self.sql("vault.db", "SELECT COUNT(*) FROM credential_slot"), [(3 if written else 0,)])
                self.assertEqual(page.host("POST", "/vault/unlock", {"master_password": MASTER})[0], 200)
                asset = self.sql("ledger.db", "SELECT asset_id FROM asset WHERE name = '核心交换机'")
                self.assertEqual(len(asset), int(written))
                if written:
                    set_id = page.host("GET", f"/vault/sets?asset_id={asset[0][0]}")[1][0]["set_id"]
                    self.assertEqual(page.host("POST", f"/vault/sets/{set_id}/slots/B/reveal", {"master_password": MASTER})[1]["password"], "Pw-Secret-2")
                self.nowhere_on_disk()
                for process in (daemon, second):
                    self._kill_tree(process)

    def test_a_dead_host_does_not_touch_the_daemon(self) -> None:
        host = self.start_host()
        _daemon, page = self.start_daemon()
        page.enter()
        self._kill_tree(host)
        status, answer = page.daemon("POST", "/session-host/ticket", {})
        self.assertEqual((status, answer["code"]), (503, "HOST_NOT_RUNNING"))
        for path in ("/ledger/assets", "/targets", "/capabilities"):
            self.assertEqual(page.daemon("GET", path)[0], 200, path)


class MappingTests(unittest.TestCase):
    def test_a_password_in_a_plain_field_goes_nowhere(self) -> None:
        plain = {"name": "甲", "address": "192.0.2.1", "password_a": "Pw-Secret-9"}
        for changed in ({"name": "核心 密码:abc123"}, {"name": "核心 Pw-Secret-9"}, {"group": "Pw-Secret-9"}, {"location": "口令是abc123"}, {"owner": "x Pw-Secret-9"},
                        {"path": "/login?user=a&pwd=abc123"}, {"address": "https://192.0.2.1/login?x=Pw-Secret-9"}, {"asset_tag": "Pw-Secret-9"}):
            with self.subTest(changed=changed):
                device = imports.read_device(2, {**plain, **changed})
                self.assertTrue(device.row["errors"])
                for secret in ("abc123", "Pw-Secret-9"):
                    self.assertNotIn(secret, json.dumps([device.row, device.url], ensure_ascii=False))
        # Everyday names are no passwords, and short ones are part of many words.
        for fine in ({"name": "密码机-01"}, {"name": "admin-sw1", "password_a": "admin"}, {"path": "/login?next=home"}):
            self.assertNotIn("errors", imports.read_device(2, {**plain, **fine}).row, fine)

    def test_notes(self) -> None:
        plain = {"name": "甲", "address": "192.0.2.1", "password_a": "Pw-Secret-9"}
        for fine in ("三楼弱电间\n钥匙在前台", "administrator 归口信息科", "联系 ops@example.test"):
            row = imports.read_device(2, {**plain, "password_a": "admin", "notes": fine}).row
            self.assertEqual((row["notes"], "errors" in row), (fine, False))
        for changed in ({"notes": "旧的是 Pw-Secret-9"}, {"notes": "enable 密码：abc123"}, {"notes": "http://root:abc123@192.0.2.1/"}, {"notes": "root:abc123@192.0.2.1"},
                        {"notes": "默认 abc1 登录", "password_a": "abc1"}):
            with self.subTest(changed=changed):
                row = imports.read_device(2, {**plain, **changed}).row
                self.assertNotIn("notes", row)
                self.assertNotIn("credential", row)
                self.assertEqual(len(row["errors"]), 1)
                self.assertIn("备注", row["errors"][0])
                self.assertNotIn("abc1", json.dumps(row, ensure_ascii=False))

    def test_suggestions(self) -> None:
        for headers, expected in ((["name", "ip", "user", "password", "password2"], ["name", "address", "username", "password_a", "password_b"]),
                                  (["主机名", "IP地址", "用户名", "口令A", "口令B", "机柜", "责任人"], ["name", "address", "username", "password_a", "password_b", "location", "owner"]),
                                  (["序号", "设备名称", "设备类型", "URL", "旧密码"], ["", "name", "device_type", "address", "password_a"]),
                                  (["设备 名称（必填）", "管理地址 (IP)", "密码 (B)", "密码 (A)"], ["name", "address", "password_b", "password_a"]),
                                  (["账号密码", "账号"], ["password_a", "username"])):
            self.assertEqual(list(imports.suggest(headers).values()), expected, headers)


if __name__ == "__main__":
    unittest.main()
