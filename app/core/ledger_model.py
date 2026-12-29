"""What an asset and a login endpoint of the ledger look like: input checks, and what a monitoring target
tells about them (V4.4). No input is repeated in an error, for it may hold a password."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.core.assets import validate_warranty_date
from app.core.identity import LEDGER_FIELDS, new_id
from app.core.target_schema import DEFAULT_GROUP, DEVICE_ROLE_LABELS
from app.utils.address import AddressError, bare_host, check_new_address, format_host_port, is_port, parse_address, strip_login
from app.utils.netutil import is_safe_host_argument, is_safe_username
from app.utils.redaction import without_login

Row = dict[str, Any]
KINDS = {"web": ("http", "https"), "ssh": ("ssh",), "rdp": ("rdp",)}
DEFAULT_PORTS = {"http": 80, "https": 443, "ssh": 22, "rdp": 3389}
WEB_PORTS = {80: "http", 443: "https", 8080: "http", 8443: "https"}
TEXTS = {"name": 200, "group_name": 100, "asset_tag": 200, "location": 200, "owner": 200, "notes": 5000}
FLAGS = ("frequent", "archived")
ASSET_INPUT = (*TEXTS, "device_type", "mgmt_ip", "warranty_until", *FLAGS)
ENDPOINT_INPUT = ("endpoint_id", "label", "kind", "scheme", "host", "port", "path", "username_hint", "is_primary", "allow_http_autofill",
                  "adapter_id", "sort_order", "url")
# What the answers add to an endpoint; pages send the whole of it back.
ENDPOINT_ECHO = ("asset_id", "created_at", "updated_at")
MAX_ENDPOINTS = 20
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class InputError(ValueError):
    """The message can be shown."""


def digest(fields: Row) -> str:
    """Of the four fields that the ledger shares with targets.json."""
    text = json.dumps([str(fields.get(name) or "") for name in LEDGER_FIELDS], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _text(value: Any, limit: int, label: str, *, lines: bool = False) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise InputError(f"{label}格式不正确。")
    text = str(value).strip()
    if len(text) > limit or _CONTROL.search(text) or not lines and re.search(r"[\r\n]", text):
        raise InputError(f"{label}过长或含有不能使用的字符。")
    return text


def _flag(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise InputError(f"{label}只能是 true 或 false。")
    return value


LABELS = {"name": "名称", "group_name": "分组", "asset_tag": "资产编号", "location": "位置", "owner": "负责人", "notes": "备注"}


def clean_asset(raw: Row, *, partial: bool = False) -> Row:
    """The given fields, checked. ``partial``: a change, so that nothing is required."""
    if unknown := set(raw) - set(ASSET_INPUT):
        raise InputError("请求中有不支持的字段：" + "、".join(sorted(name for name in unknown if re.fullmatch(r"\w{1,40}", name))) + "。")
    fields: Row = {name: _text(raw[name], limit, LABELS[name], lines=name == "notes") for name, limit in TEXTS.items() if name in raw}
    for name in ("name", "group_name"):
        if name in fields and without_login(fields[name]) != fields[name]:
            raise InputError(f"{LABELS[name]}中不能包含账号或密码。")
    if not fields.get("name") and (not partial or "name" in raw):
        raise InputError("名称不能为空。")
    if "device_type" in raw:
        fields["device_type"] = str(raw["device_type"] or "other")
        if fields["device_type"] not in DEVICE_ROLE_LABELS:
            raise InputError("设备类型不支持。")
    if "mgmt_ip" in raw:
        fields["mgmt_ip"] = _text(raw["mgmt_ip"], 253, "管理 IP").strip("[]")
        if fields["mgmt_ip"] and not is_safe_host_argument(fields["mgmt_ip"]):
            raise InputError("管理 IP 只能填写 IP 地址或主机名。")
    if "warranty_until" in raw:
        try:
            fields["warranty_until"] = validate_warranty_date(raw["warranty_until"])
        except ValueError:
            raise InputError("维保到期日格式应为 YYYY-MM-DD。") from None
    for name in FLAGS:
        if name in raw:
            fields[name] = int(_flag(raw[name], {"frequent": "常用", "archived": "归档"}[name]))
    return fields


def clean_endpoint(raw: Any) -> Row:
    """An endpoint without its ids and times."""
    if not isinstance(raw, dict) or set(raw) - {*ENDPOINT_INPUT, *ENDPOINT_ECHO}:
        raise InputError("登录入口中有不支持的字段。")
    try:
        if raw.get("url") and not raw.get("host"):
            check_new_address(str(raw["url"]))
            url = parse_address(str(raw["url"]))
            raw = {"kind": next((kind for kind, schemes in KINDS.items() if url.scheme in schemes), "web" if not url.scheme else ""),
                   **raw, "scheme": url.scheme, "host": url.host, "port": url.port, "path": url.path}
        kind, host = str(raw.get("kind") or ""), str(raw.get("host") or "").strip().strip("[]")
        if kind not in KINDS:
            raise InputError("登录入口的类型只能是 web、ssh 或 rdp。")
        port = raw.get("port")
        if port in (None, ""):
            port = None
        elif isinstance(port, bool) or not is_port(str(port)):
            raise InputError("登录入口的端口必须是 1-65535 的数字。")
        port = int(port) if port is not None else None
        scheme = str(raw.get("scheme") or "").lower() or (WEB_PORTS.get(port or 80, "http") if kind == "web" else kind)
        if scheme not in KINDS[kind]:
            raise InputError("登录入口的协议与类型不一致。")
    except AddressError as error:
        raise InputError(str(error)) from None
    if not is_safe_host_argument(host):
        raise InputError("登录入口的主机只能填写 IP 地址或主机名。")
    path = str(raw.get("path") or "") if kind == "web" else ""
    if path and (path[0] not in "/?#" or len(path) > 2000 or re.search(r"[\s\x00-\x1f\x7f]", path)):
        raise InputError("登录入口的路径应以“/”开头，且不能有空格。")
    user = _text(raw.get("username_hint"), 128, "账号提示")
    if user.startswith("-") or re.search(r"[:@\s]", user) or kind == "ssh" and user and not is_safe_username(user):
        raise InputError("账号提示中有不能使用的字符；这里只填账号名，密码请存入保险箱。")
    return {
        "label": _text(raw.get("label"), 100, "入口名称"), "kind": kind, "scheme": scheme, "host": host,
        "port": port or DEFAULT_PORTS[scheme], "path": path or ("/" if kind == "web" else ""), "username_hint": user,
        "is_primary": int(_flag(raw.get("is_primary", False), "主入口")),
        "allow_http_autofill": int(_flag(raw.get("allow_http_autofill", False), "允许 HTTP 自动填充")),
        "adapter_id": _text(raw.get("adapter_id"), 64, "适配器") or None}


def clean_endpoints(raw: Any, own: set[str] | frozenset[str] = frozenset()) -> list[Row]:
    """The whole list of an asset, in order, with exactly one primary. ``own``: ids it may keep."""
    if not isinstance(raw, list) or len(raw) > MAX_ENDPOINTS:
        raise InputError(f"登录入口应是列表，且最多 {MAX_ENDPOINTS} 个。")
    found = []
    for order, item in enumerate(raw):
        endpoint = clean_endpoint(item)
        known = str(item.get("endpoint_id") or "")
        if known and known not in own or known and any(known == other["endpoint_id"] for other in found):
            raise InputError("登录入口不属于这个资产，请刷新后重试。")
        found.append({"endpoint_id": known or new_id(), **endpoint, "sort_order": order})
    primary = next((order for order, endpoint in enumerate(found) if endpoint["is_primary"]), 0)
    for order, endpoint in enumerate(found):
        endpoint["is_primary"] = int(order == primary)
    return found


def endpoint_url(endpoint: Row) -> str:
    """As it is shown and opened; the usual port is left out."""
    port = endpoint["port"] if endpoint["port"] != DEFAULT_PORTS.get(endpoint["scheme"]) else None
    return f"{endpoint['scheme']}://{format_host_port(endpoint['host'], port)}{endpoint['path'] if endpoint['path'] != '/' else ''}"


def same_door(endpoint: Row) -> tuple[str, str, int]:
    return endpoint["kind"], endpoint["host"].lower(), endpoint["port"] or DEFAULT_PORTS[endpoint["scheme"]]


# ---- what a target tells --------------------------------------------------------
def four_fields(target: Row) -> Row:
    return {name: str(target.get(name) or "") for name in LEDGER_FIELDS}


def derived(target: Row) -> Row:
    """The fields of an asset that come from its first target."""
    host = bare_host(strip_login(str(target.get("address") or "")))
    role = str(target.get("device_role") or "other")
    group = str(target.get("group") or "")
    return {"name": str(without_login(str(target.get("name") or ""))) or host, "group_name": "" if group == DEFAULT_GROUP else group,
            "device_type": role if role in DEVICE_ROLE_LABELS else "other", "mgmt_ip": host if is_safe_host_argument(host) else ""}


def infer_endpoints(targets: list[Row]) -> list[Row]:
    """How one probably logs in to a device with these targets: a first guess, which the user corrects."""
    found: dict[tuple[str, str, int], Row] = {}

    def add(kind: str, host: str, scheme: str = "", port: int | None = None, path: str = "") -> None:
        try:
            endpoint = clean_endpoint({"kind": kind, "host": host, "scheme": scheme, "port": port, "path": path})
        except InputError:
            return
        found.setdefault(same_door(endpoint), endpoint)

    for target in targets:
        try:
            address = parse_address(str(target.get("address") or ""))
        except AddressError:
            continue
        check = str(target.get("check_type") or "")
        if address.scheme in ("http", "https") or check == "http":
            add("web", address.host, address.scheme, address.port, re.split(r"[?#]", address.path)[0])  # a query may hold a token
        elif check == "tcp" and address.port == 22:
            add("ssh", address.host)
        elif check == "tcp" and address.port == 3389:
            add("rdp", address.host)
        elif check == "tcp" and address.port in WEB_PORTS:
            add("web", address.host, WEB_PORTS[address.port], address.port)
        elif check in ("ping", "snmp"):
            role = str(target.get("device_role") or "other")
            add("ssh" if role in ("switch", "server") or target.get("ssh_credential_id") else "web", address.host)
    return [{"endpoint_id": new_id(), **endpoint, "sort_order": order, "is_primary": int(order == 0)}
            for order, endpoint in enumerate(list(found.values())[:MAX_ENDPOINTS])]
