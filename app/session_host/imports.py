"""An import file between the page and the daemon. It stays in this process's memory: one at a time, for a quarter
of an hour, and not after the vault is locked. The page sees which columns hold passwords, never what is in them;
the daemon gets the other columns, and which slots are filled."""
from __future__ import annotations

import re
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from app.session_host import table_reader
from app.session_host.errors import HostApiError, import_not_found, invalid, vault_locked
from app.session_host.table_reader import Table
from app.utils.address import SCHEME, AddressError, format_host_port, has_login, is_port, parse_address
from app.utils.netutil import is_safe_host_argument, is_safe_username
from app.utils.redaction import without_login

Row = dict[str, Any]
KEEP_SECONDS = 15 * 60
SAMPLES = 20
PASSWORDS = {"password_a": "A", "password_b": "B"}
# What the page calls a field, and what ``session_host_protocol.ROW_FIELDS`` calls it.
TEXTS = {"name": "name", "group": "group_name", "location": "location", "owner": "owner", "asset_tag": "asset_tag", "warranty_until": "warranty_until"}
FIELDS = (*TEXTS, "address", "protocol", "port", "path", "device_type", "username", *PASSWORDS, "notes")

_SECRET = re.compile(r"密码|口令|密钥|私钥|团体|pass(?:word|wd|phrase|code)?|pwd|enable|community|secret|token|private.?key|\bpin\b", re.IGNORECASE)
_LOGIN_PASSWORD = re.compile(r"密码|口令|password|passwd|passphrase|pwd|^pass$", re.IGNORECASE)
_NOT_A_LOGIN = re.compile(r"enable|community|snmp|特权|团体|时间|日期|有效|到期|过期|策略|规则|强度|长度|提示|备注|date|time|expir|policy|hint|note", re.IGNORECASE)
_SECOND = re.compile(r"备用|第二|槽位\s*b|(?:密码|口令|password|passwd|pwd)[\s_\-(（]*[b2]|^b\s*(?:密码|口令)", re.IGNORECASE)
_NAMES = {
    "name": ("设备名称", "设备名", "名称", "主机名", "主机名称", "资产名称", "name", "hostname", "devicename"),
    "address": ("管理地址", "管理ip", "管理地址/ip", "ip地址", "ip", "地址", "登录地址", "网址", "url", "address", "ipaddress", "host"),
    "protocol": ("登录协议", "协议", "登录方式", "protocol", "scheme"),
    "port": ("端口", "登录端口", "端口号", "port"),
    "path": ("登录路径", "路径", "path"),
    "group": ("分组", "组", "设备分组", "区域", "group"),
    "device_type": ("设备类型", "类型", "type", "devicetype"),
    "location": ("位置", "机柜", "位置/机柜", "机房", "安装位置", "location", "rack"),
    "owner": ("负责人", "责任人", "管理员", "联系人", "owner"),
    "username": ("登录账号", "账号", "帐号", "用户名", "登录名", "用户", "user", "username", "account", "login"),
    "notes": ("备注", "说明", "描述", "note", "notes", "remark", "comment"),
}
_BY_NAME = {name: found for found, names in _NAMES.items() for name in names}
_PROTOCOLS = {"http": "http", "https": "https", "web": "", "网页": "", "ssh": "ssh", "rdp": "rdp", "远程桌面": "rdp", "mstsc": "rdp"}
_BY_PORT = {22: "ssh", 3389: "rdp", 443: "https", 8443: "https"}
_PORTS = {"http": 80, "https": 443, "ssh": 22, "rdp": 3389}
_WRITTEN_SECRET = re.compile(r"(?:密码|口令|密钥|pass(?:word|wd)?|pwd|secret|community|团体字?)\s*(?:[:：=]|是|为|\bis\b)", re.IGNORECASE)
HIDDEN = "（可能含密码，已隐藏）"
_LONG_ENOUGH = 6  # a shorter password, "admin" for one, is also a part of everyday names
_WORD = 4  # in the notes, which are free text, one from this length on counts too if it stands alone


def _tells_a_password(text: str, passwords: Iterable[str]) -> bool:
    """These fields go to the ledger, where everybody at this computer can read them."""
    return bool(_WRITTEN_SECRET.search(text)) or any(len(password) >= _LONG_ENOUGH and password in text for password in map(str.strip, passwords))


def _wrong_in_notes(text: str, passwords: Iterable[str]) -> str:
    """People write passwords there. Nothing is cut out unasked: the row waits until the user has done it."""
    passwords = [password.strip() for password in passwords]
    if without_login(text) != text or has_login(text) and SCHEME.match(text):
        return "备注中含有带账号密码的地址，请先删去，或不导入备注列。"
    if _tells_a_password(text, passwords) or any(
            len(password) >= _WORD and re.search(rf"(?<![0-9A-Za-z]){re.escape(password)}(?![0-9A-Za-z])", text) for password in passwords):
        return "备注中含有密码，请先删去，或不导入备注列。"
    return ""


def is_secret(header: str) -> bool:
    return bool(_SECRET.search(header))


def suggest(headers: list[str]) -> dict[str, str]:
    """A field for each column, "" for none. Columns about passwords are only ever taken for passwords."""
    found = dict.fromkeys(headers, "")
    for header in headers:
        if is_secret(header):
            if _LOGIN_PASSWORD.search(header) and not _NOT_A_LOGIN.search(header):
                wanted = "password_b" if _SECOND.search(header) else "password_a"
                other = "password_a" if wanted == "password_b" else "password_b"
                for slot in (wanted, other):
                    if slot not in found.values():
                        found[header] = slot
                        break
            continue
        name = _BY_NAME.get(re.sub(r"[（(][^（()）]*[)）]$|[\s_\-]", "", header.strip()).lower(), "")
        if name and name not in found.values():
            found[header] = name
    return found


@dataclass
class Device:
    """One row as it will be used. ``row``: for the daemon."""

    row: Row
    url: str = ""
    scheme: str = ""
    port: int | None = None
    username: str = ""
    passwords: dict[str, str] = field(default_factory=dict)


def _device_type(text: str) -> str:
    return "switch" if re.search(r"交换|switch", text, re.IGNORECASE) else "server" if re.search(r"服务器|server", text, re.IGNORECASE) else "other"


def _endpoint(values: dict[str, str]) -> Row:
    """How to log in. Raises ``AddressError``, whose text can be shown."""
    if has_login(values["address"]):
        raise AddressError("地址中含有账号或密码，请改填到账号列和密码列。")
    given = values.get("protocol", "").lower()
    if given and given not in _PROTOCOLS:
        raise AddressError("登录协议只能是 http、https、ssh 或 rdp。")
    port = values.get("port", "")
    if port and not is_port(port):
        raise AddressError("端口必须是 1-65535 的数字。")
    address = parse_address(values["address"])
    if not is_safe_host_argument(address.host):
        raise AddressError("管理地址只能填写 IP 地址、主机名或网址。")
    number = int(port) if port else address.port
    scheme = _PROTOCOLS.get(given, "") or address.scheme or (_BY_PORT.get(number or 0, "http") if not given else "https" if number in (443, 8443) else "http")
    if scheme not in _PORTS:
        raise AddressError("登录协议只能是 http、https、ssh 或 rdp。")
    kind = scheme if scheme in ("ssh", "rdp") else "web"
    path = (values.get("path", "") or address.path) if kind == "web" else ""
    if path and (path[0] not in "/?#" or len(path) > 2000 or re.search(r"[\s\x00-\x1f\x7f]", path)):
        raise AddressError("登录路径应以“/”开头，且不能有空格。")
    return {"label": "", "kind": kind, "scheme": scheme, "host": address.host, "port": number or _PORTS[scheme], "path": path, "username_hint": "", "is_primary": True,
            "allow_http_autofill": False}


def _url(endpoint: Row) -> str:
    port = endpoint["port"] if endpoint["port"] != _PORTS[endpoint["scheme"]] else None
    return f"{endpoint['scheme']}://{format_host_port(endpoint['host'], port)}{endpoint['path']}"


def _hint(user: str, kind: str) -> str:
    """Of the account, if the ledger can hold it; the vault has it in any case."""
    return "" if not user or user.startswith("-") or re.search(r"[:@\s]", user) or kind == "ssh" and not is_safe_username(user) else user


def read_device(number: int, cells: dict[str, str]) -> Device:
    """``cells``: by field."""
    values = {name: text.strip() for name, text in cells.items() if name not in PASSWORDS}
    passwords = {slot: cells[name] for name, slot in PASSWORDS.items() if cells.get(name, "").strip()}
    errors: list[str] = []
    row: Row = {"row_no": number}
    for name, theirs in TEXTS.items():
        if text := values.get(name, ""):
            if without_login(text) != text or has_login(text) and SCHEME.match(text):
                errors.append("名称、分组等文字中含有带账号密码的地址，请先删去。")
            elif _tells_a_password(text, passwords.values()):
                errors.append("名称、分组等文字中含有密码，请先删去。")
            else:
                row[theirs] = text
    if notes := values.get("notes", ""):
        if wrong := _wrong_in_notes(notes, passwords.values()):
            errors.append(wrong)
        else:
            row["notes"] = notes
    if values.get("device_type"):
        row["device_type"] = _device_type(values["device_type"])
    device = Device(row, username=values.get("username", ""), passwords=passwords)
    if len(device.username) > 128 or re.search(r"[\x00-\x1f\x7f]", device.username):
        errors.append("登录账号过长或含有不能使用的字符。")
    if any(len(password) > 1024 or "\x00" in password for password in device.passwords.values()):
        errors.append("密码过长，最多 1024 个字符。")
    if values.get("address"):
        try:
            endpoint = _endpoint(values)
        except AddressError as error:
            errors.append(str(error))
            endpoint = None
        if endpoint is not None and _tells_a_password(endpoint["host"] + unquote(endpoint["path"]), passwords.values()):
            errors.append("地址或登录路径中含有密码，请先删去。")
        elif endpoint is not None:
            endpoint["username_hint"] = _hint(device.username, endpoint["kind"])
            row.update(mgmt_ip=endpoint["host"], endpoints=[endpoint])
            device.url, device.scheme, device.port = _url(endpoint), endpoint["scheme"], endpoint["port"]
    if device.passwords and not errors:
        row["credential"] = {"slots": sorted(device.passwords)}
    if errors:
        row["errors"] = errors
    return device


@dataclass
class _Staged:
    import_id: str
    filename: str
    source: Any
    sheet: str
    table: Table
    mapping: dict[str, str]
    until: float
    devices: list[Device] = field(default_factory=list)

    def read(self) -> None:
        columns = [(index, self.mapping.get(header, "")) for index, header in enumerate(self.table.headers)]
        self.devices = [read_device(number, {name: cells[index] for index, name in columns if name}) for number, cells in self.table.rows]


class Imports:
    def __init__(self, clock: Callable[[], float], lock_generation: Callable[[], int] = lambda: 0) -> None:
        """``lock_generation``: of the vault. A file that was read while it was locked is not kept."""
        self._clock, self._lock_generation = clock, lock_generation
        self._lock = threading.Lock()
        self._staged: _Staged | None = None

    def _get(self, import_id: Any) -> _Staged:
        self._expire()
        if self._staged is None or self._staged.import_id != import_id:
            raise import_not_found()
        return self._staged

    def _expire(self) -> None:
        if self._staged is not None and self._clock() >= self._staged.until:
            self._staged = None

    def tick(self) -> None:
        with self._lock:
            self._expire()

    def clear(self) -> None:
        with self._lock:
            self._staged = None

    def delete(self, import_id: str) -> None:
        with self._lock:
            if self._staged is not None and self._staged.import_id == import_id:
                self._staged = None

    def upload(self, raw: bytes, filename: str) -> Row:
        since = self._lock_generation()
        self.clear()  # the one before is of no use any more, whatever becomes of this one
        source = table_reader.open_table(raw, filename)
        sheet, table = source.first()
        staged = _Staged(uuid.uuid4().hex, filename, source, sheet, table, _checked_suggestion(table), self._clock() + KEEP_SECONDS)
        staged.read()
        with self._lock:
            if self._lock_generation() != since:  # ``clear`` of that locking has gone by already
                raise vault_locked()
            self._staged = staged
            return _shown(staged)

    def update(self, import_id: str, sheet: Any, mapping: Any) -> Row:
        with self._lock:
            staged = self._get(import_id)
            if sheet not in (None, "", staged.sheet):  # the mapping that came along is of the sheet before
                if sheet not in staged.source.sheets:
                    raise invalid("文件中没有这个工作表，请重新选择。")
                table = staged.source.read(sheet)
                if not table.rows:
                    raise table_reader.no_rows()
                staged.sheet, staged.table, staged.mapping = sheet, table, _checked_suggestion(table)
            else:
                staged.mapping = _checked_mapping(mapping, staged.table.headers)
            staged.read()
            return _shown(staged)

    def rows(self, import_id: Any, offset: Any, limit: Any) -> Row:
        """For the daemon."""
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= table_reader.MAX_ROWS:
            raise invalid("行的范围不正确。")
        with self._lock:
            staged = self._get(import_id)
            return {"filename": staged.filename, "total": len(staged.devices), "rows": [device.row for device in staged.devices[offset:offset + limit]]}

    def credentials(self, import_id: Any, items: Any) -> list[Row]:
        """For the vault: what these rows bring for these assets."""
        with self._lock:
            by_number = {device.row["row_no"]: device for device in self._get(import_id).devices}
        found = []
        for item in items:
            device = by_number.get(item["row_no"])
            if device is None or "credential" not in device.row:
                raise HostApiError(409, "ROW_NOT_FOUND", "导入的行与文件不符，请重新预检。")
            found.append({"asset_id": item["asset_id"], "username": device.username, "passwords": dict(device.passwords)})
        return found


def _checked_suggestion(table: Table) -> dict[str, str]:
    """A table without names of columns has a device in its first line, and that line would be shown as names."""
    found = suggest(table.headers)
    if not any(found.values()):
        raise HostApiError(422, "HEADER_NOT_FOUND", "没有找到可识别的列名。第一行应为列名，例如：设备名称、管理地址、登录账号、密码。")
    return found


def _checked_mapping(mapping: Any, headers: list[str]) -> dict[str, str]:
    if not isinstance(mapping, dict) or set(mapping) - set(headers) or any(not isinstance(name, str) or name and name not in FIELDS for name in mapping.values()):
        raise invalid("列映射与文件不符，请重新选择。")
    used = [name for name in mapping.values() if name]
    if len(used) != len(set(used)):
        raise invalid("同一个字段不能对应多列，请检查列映射。")
    if any(name and name not in PASSWORDS and is_secret(header) for header, name in mapping.items()):
        raise HostApiError(422, "PASSWORD_COLUMN_FORBIDDEN", "密码类的列只能对应“密码”或忽略，不能写入备注等明文字段。")
    return {header: mapping.get(header, "") for header in headers}


def _shown(staged: _Staged) -> Row:
    """For the page: samples only of columns that are mapped to something that is not secret."""
    open_columns = [(index, header, staged.mapping[header]) for index, header in enumerate(staged.table.headers)
                    if staged.mapping[header] and staged.mapping[header] not in PASSWORDS and not is_secret(header)]
    samples = []
    for (_number, cells), device in zip(staged.table.rows[:SAMPLES], staged.devices[:SAMPLES], strict=True):
        samples.append({header: _sample(cells[index], name, device) for index, header, name in open_columns})
    return {
        "import_id": staged.import_id, "filename": staged.filename, "sheets": list(staged.source.sheets), "selected_sheet": staged.sheet,
        "headers": staged.table.headers, "sample_rows": samples, "suggested_mapping": dict(staged.mapping),
        "password_columns": [header for header in staged.table.headers if is_secret(header) or staged.mapping[header] in PASSWORDS],
        "normalized_preview": [
            {"row_index": device.row["row_no"], "name": device.row.get("name", ""), "normalized_url": device.url, "protocol": device.scheme, "port": device.port,
             "password_detected": bool(device.passwords)} for device in staged.devices[:SAMPLES]],
        "total_rows": len(staged.devices)}


def _sample(text: str, name: str, device: Device) -> str:
    text = text.strip()
    if has_login(text) and (name == "address" or SCHEME.match(text)):
        return HIDDEN
    if name not in ("username", "port", "protocol") and (_WRITTEN_SECRET.search(text) or any(password.strip() in text for password in device.passwords.values())):
        return HIDDEN
    return str(without_login(text))[:200]
