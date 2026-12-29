"""Reading an .xlsx or .csv file that somebody sent, in memory only. The file is not trusted: its size, its XML and
its shape are checked before anything is built from it, and no error repeats what stands in it."""
from __future__ import annotations

import csv
import io
import re
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any
from xml.parsers import expat

from app.session_host import backup_file
from app.session_host.errors import HostApiError

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES, MAX_PARTS = 100 * 1024 * 1024, 5000
MAX_ROWS, MAX_COLUMNS, MAX_CELL_BYTES = 5000, 64, 4096
_MAX_ROW_NUMBER = 100_000  # a file can name any row; the empty ones before it are gone through one by one
# Empty elements and empty cells cost next to nothing in the file, but time and memory here. The largest table that is
# taken, with a formula in each cell, has 2.6 million tags.
MAX_TAGS, MAX_CELLS = 3_000_000, 20_000_000
_COST_OF_A_ROW = 16  # in cells, for an empty one
_CSV_SHEET = "CSV"
_ENCODING = re.compile(rb"""<\?xml[^>]*?encoding\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_PLAIN_ENCODINGS = (b"utf-8", b"utf8", b"us-ascii", b"ascii", b"iso-8859-1")
_FORMULA = re.compile(rb"<(?:\w+:)?f[\s>/]")


def _refuse(status: int, code: str, message: str) -> HostApiError:
    return HostApiError(status, code, message)


def file_too_large() -> HostApiError:
    return _refuse(413, "FILE_TOO_LARGE", f"文件过大，最大 {MAX_FILE_BYTES // 1024 // 1024} MB（解压后 {MAX_UNPACKED_BYTES // 1024 // 1024} MB）。")


def _damaged() -> HostApiError:
    return _refuse(422, "FILE_DAMAGED", "文件已损坏或不是有效的 .xlsx 文件，请在 Excel/WPS 中打开并另存后重试。")


def no_rows() -> HostApiError:
    return _refuse(422, "NO_ROWS", "文件中没有可导入的数据行；第一行应为列名，其后每行一台设备。")


def _too_many_cells() -> HostApiError:
    return _refuse(413, "TOO_MANY_CELLS", "文件中的单元格（包括空白单元格）过多，请只保留设备清单所在的工作表，并删去右侧和末尾的空白行列后重试。")


@dataclass
class Table:
    headers: list[str]
    rows: list[tuple[int, list[str]]]  # with the number of the row in the file


@dataclass
class _Budget:
    """How many cells may still be gone through for one request, whatever sheets they are in."""

    cells: int = MAX_CELLS

    def spend(self, cells: int) -> None:
        self.cells -= cells + _COST_OF_A_ROW
        if self.cells < 0:
            raise _too_many_cells()


def _first_with_rows(sheets: list[str], read: Callable[[str], Table]) -> tuple[str, Table]:
    for sheet in sheets:
        try:
            table = read(sheet)
        except HostApiError as error:
            if error.code != "NO_ROWS":
                raise
            continue
        if table.rows:
            return sheet, table
    raise no_rows()


class _Csv:
    sheets = [_CSV_SHEET]

    def __init__(self, raw: bytes) -> None:
        if b"\0" in raw or raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            raise self._encoding()
        try:
            self._text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                self._text = raw.decode("gb18030")
            except UnicodeDecodeError:
                raise self._encoding() from None

    @staticmethod
    def _encoding() -> HostApiError:
        return _refuse(422, "ENCODING_NOT_SUPPORTED", "无法识别 CSV 的文字编码，请另存为“CSV UTF-8”或 .xlsx 后重试。")

    def first(self) -> tuple[str, Table]:
        return _first_with_rows(self.sheets, self.read)

    def read(self, _sheet: str) -> Table:
        first = next((line for line in self._text.splitlines() if line.strip()), "")
        delimiter = max(",;\t", key=first.count)
        try:
            return _table(csv.reader(io.StringIO(self._text, newline=""), delimiter=delimiter), _Budget())
        except csv.Error as error:
            raise _cell_too_large() if "limit" in str(error) else _damaged() from None


class _Xlsx:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        self._formulas = _check_archive(raw)
        with self._book() as book:
            self.sheets = [sheet.title for sheet in book.worksheets]
        if not self.sheets:
            raise no_rows()

    def _book(self) -> _Book:
        return _Book(self._raw)

    def first(self) -> tuple[str, Table]:
        """The first sheet that holds a table. The file is opened once for all of them, and they share the budget."""
        budget = _Budget()
        with self._book() as book:
            return _first_with_rows(self.sheets, lambda sheet: self._read(book, sheet, budget))

    def read(self, sheet: str) -> Table:
        with self._book() as book:
            return self._read(book, sheet, _Budget())

    def _read(self, book: Any, sheet: str, budget: _Budget) -> Table:
        source = book[sheet]
        source.reset_dimensions()  # what the file says about its own size may be wrong
        if self._formulas:
            _check_formulas(source)
        return _table(([_as_text(cell.value) for cell in row] for row in source.iter_rows()), budget)


class _Book:
    """openpyxl is loaded only when there is a file, and whatever it says about it stays here: it quotes cells."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def __enter__(self) -> Any:
        try:
            import openpyxl
        except ImportError:
            raise _refuse(501, "XLSX_NOT_AVAILABLE", "当前安装缺少 Excel 组件，请另存为 CSV 后导入。") from None

        class Reader(openpyxl.reader.excel.ExcelReader):
            """As ``load_workbook``, but no part is read more often than once for each time the file is opened."""

            def read_worksheets(self) -> None:
                """Only the tables, without charts, comments and whatever else belongs to a sheet: several sheets could
                name the same. A sheet is looked up by its name, so that one must be its own as well."""
                found = [(sheet, part.target) for sheet, part in self.parser.find_sheets()
                         if part.target in self.valid_files and "chartsheet" not in part.Type]
                if len({sheet.name for sheet, _part in found}) != len(found) or len({part for _sheet, part in found}) != len(found):
                    raise _damaged()
                for sheet, part in found:
                    self.wb._sheets.append(openpyxl.reader.excel.ReadOnlyWorksheet(self.wb, sheet.name, part, self.shared_strings))

        try:
            reader = Reader(io.BytesIO(self._raw), read_only=True, data_only=True, keep_links=False)
            reader.read()
        except Exception:
            raise _damaged() from None
        self._book = reader.wb
        return self._book

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, _trace: Any) -> None:
        self._book.close()
        if isinstance(error, Exception) and not isinstance(error, HostApiError):
            raise _damaged() from None


def _check_archive(raw: bytes) -> bool:
    """Whether there are formulas. The sizes are looked at before anything is unpacked; ``zipfile`` never unpacks
    more than the size that the archive names."""
    formulas, tags = False, 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            parts = archive.infolist()
            if len(parts) > MAX_PARTS or sum(part.file_size for part in parts) > MAX_UNPACKED_BYTES:
                raise file_too_large()
            for part in parts:
                found, more = _check_part(archive, part)
                formulas, tags = formulas or found, tags + more
                if tags > MAX_TAGS:
                    raise _too_many_cells()
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, OSError, ValueError):
        raise _damaged() from None
    return formulas


class _Beginning:
    """What stands before the first element, read by the parser that the tables are read with: a search for bytes
    sees an encoding differently, or not at all."""

    def __init__(self) -> None:
        self.is_xml = self._over = False
        self._parser = expat.ParserCreate()
        self._parser.XmlDeclHandler = self._declared
        self._parser.StartDoctypeDeclHandler = self._refuse
        self._parser.StartElementHandler = self._element

    @staticmethod
    def _refuse(*_what: Any) -> None:
        raise _xml_not_allowed()

    def _declared(self, _version: str, encoding: str | None, _standalone: int) -> None:
        if encoding and encoding.strip().lower().encode() not in _PLAIN_ENCODINGS:
            raise _xml_not_allowed()

    def _element(self, _name: str, _attributes: Any) -> None:
        self.is_xml = self._over = True

    def read(self, chunk: bytes) -> None:
        """An empty one at the end: the parser may have put off what came in several pieces."""
        if not self._over:
            try:
                self._parser.Parse(chunk, not chunk)
            except expat.ExpatError:  # a picture, or XML that nobody can read
                self._over = True


def _check_part(archive: zipfile.ZipFile, part: zipfile.ZipInfo) -> tuple[bool, int]:
    """Whether there are formulas, and the number of tags. Every part, whatever its name: the archive itself says which one is a sheet."""
    formulas, tags, end, beginning, zeros = False, 0, b"", _Beginning(), False
    with archive.open(part) as source:
        while chunk := source.read(1024 * 1024):
            if not end:
                start, encoding = chunk[:8], _ENCODING.search(chunk[:300])
                if b"<" in start and b"\0" in start or encoding and encoding[1].strip().lower() not in _PLAIN_ENCODINGS:
                    raise _xml_not_allowed()  # an encoding in which the search below would find nothing
            beginning.read(chunk)
            tags += chunk.count(b"<")
            zeros = zeros or b"\0" in chunk
            text = (end + chunk).lower()
            if b"<!doctype" in text or b"<!entity" in text:
                raise _xml_not_allowed()
            formulas = formulas or bool(_FORMULA.search(text))
            end = chunk[-16:]
    beginning.read(b"")
    if beginning.is_xml and zeros:  # UTF-16
        raise _xml_not_allowed()
    return formulas, tags


def _xml_not_allowed() -> HostApiError:
    return _refuse(422, "XML_NOT_ALLOWED", "文件中含有不允许的 XML 声明，已拒绝读取。请在 Excel/WPS 中另存为新的 .xlsx 后重试。")


def _check_formulas(sheet: Any) -> None:
    """A formula that no program has calculated has no value here. An empty text (t="str") is a value."""
    from xml.etree import ElementTree

    rows = 0
    with sheet._get_source() as source:
        for _event, element in ElementTree.iterparse(source):
            name = element.tag.rpartition("}")[2]
            if name == "c":
                inner = {child.tag.rpartition("}")[2]: child.text for child in element}
                if "f" in inner and not inner.get("v") and element.get("t") != "str":
                    raise _refuse(422, "FORMULA_WITHOUT_VALUE", "表格中有尚未计算结果的公式。请在 Excel/WPS 中打开并保存一次，或把公式粘贴为数值后重试。")
            if name in ("c", "row"):
                element.clear()  # which leaves the empty element
            if name == "row" and (rows := rows + 1) > _MAX_ROW_NUMBER:
                raise _too_many_rows()


def _as_text(value: Any) -> str:
    """As the user sees it in the table."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time() else value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def _cell_too_large() -> HostApiError:
    return _refuse(413, "CELL_TOO_LARGE", f"有单元格的内容超过 {MAX_CELL_BYTES // 1024} KB，请精简后重试。")


def _filled(lines: Iterable[list[str]], budget: _Budget) -> Iterator[tuple[int, dict[int, str]]]:
    """The rows that hold something, by column."""
    for number, line in enumerate(lines, 1):
        if number > _MAX_ROW_NUMBER:
            raise _too_many_rows()
        budget.spend(len(line))
        cells = {column: text for column, text in enumerate(line) if text and text.strip()}
        if not cells:
            continue
        if max(cells) >= MAX_COLUMNS:
            raise _refuse(413, "TOO_MANY_COLUMNS", f"表格的列过多，最多 {MAX_COLUMNS} 列，请删去无关的列后重试。")
        if any(len(text) > MAX_CELL_BYTES or len(text.encode("utf-8", "surrogatepass")) > MAX_CELL_BYTES for text in cells.values()):
            raise _cell_too_large()
        yield number, cells


def _too_many_rows() -> HostApiError:
    return _refuse(413, "TOO_MANY_ROWS", f"表格的行过多，一次最多导入 {MAX_ROWS} 行，请拆分文件或删去末尾的多余行。")


def _table(lines: Iterable[list[str]], budget: _Budget) -> Table:
    found = []
    for row in _filled(lines, budget):
        found.append(row)
        if len(found) > MAX_ROWS + 20:
            raise _too_many_rows()
    # A title above the table is one cell; the names of the columns are more.
    head = next((index for index, (_number, cells) in enumerate(found[:20]) if len(cells) > 1), 0)
    if not found:
        raise no_rows()
    names, rows = found[head][1], found[head + 1:]
    if len(rows) > MAX_ROWS:
        raise _too_many_rows()
    columns = sorted(set(names).union(*(cells for _number, cells in rows)))
    headers: list[str] = []
    for column in columns:
        name = base = " ".join(names[column].split())[:100] if column in names else f"第 {column + 1} 列"
        count = 1
        while name in headers:
            count += 1
            name = f"{base} ({count})"
        headers.append(name)
    return Table(headers, [(number, [cells.get(column, "") for column in columns]) for number, cells in rows])


def open_table(raw: bytes, filename: str) -> _Csv | _Xlsx:
    """Has ``sheets``, ``read(sheet)`` and ``first()``. Raises ``HostApiError``."""
    suffix = filename.lower().rpartition(".")[2]
    if backup_file.is_backup(raw) or suffix == "nmvault":
        raise _refuse(422, "VAULT_BACKUP_FILE", "这是保险箱的加密备份文件，不是设备表格；请在“双密码保险箱”中使用“恢复备份”。")
    if raw.startswith(b"\xd0\xcf\x11\xe0") or suffix == "xls":
        raise _refuse(415, "XLS_NOT_SUPPORTED", "不支持旧版 .xls 或带打开密码的 Excel 文件，请在 Excel/WPS 中另存为不加密的 .xlsx 后重试。")
    if raw.startswith(b"PK") or suffix == "xlsx":
        return _Xlsx(raw)
    if suffix == "csv":
        return _Csv(raw)
    raise _refuse(415, "UNSUPPORTED_FILE", "仅支持 .xlsx 或 .csv 文件。")
