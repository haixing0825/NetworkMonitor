"""Logins in addresses never leave this computer's own forms (V4.4 Q4-B).

An old target may still be http://name:password@host, and its address stands in names, keys, messages and
logs. ``safe_address`` is for a field that is an address, ``redact_text`` for a text about known addresses,
``without_login`` for any text.
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.utils.address import SCHEME, has_login, is_port, login_end, login_parts

HIDDEN = "***"
# One address: up to a space or the next address.
_URL = re.compile(r"://((?:(?![A-Za-z][A-Za-z0-9+.\-]{0,15}://)\S)*)")
# Web checks put http:// before an address without it; it also stands in keys (name|address|type) and names.
_BARE_LOGIN = re.compile(r"(^|[|(\s])[^/?#\s|(]*:[^/?#\s|]*@")
# The same with a password that holds "/", "?" or "#": then no port follows the first colon.
_BARE_ODD_LOGIN = re.compile(r"(^|[|(\s])([^/?#\s|(:@]+):([^/?#\s|@]*)([/?#][^\s|]*)@")


def _hide_in_url(found: re.Match[str]) -> str:
    end = login_end(found[1])
    return f"://{HIDDEN}@{found[1][end:]}" if end else found[0]


def _hide_odd(found: re.Match[str]) -> str:
    if is_port(found[3]) or not found[3] and found[4].startswith("//"):
        return found[0]
    return f"{found[1]}{HIDDEN}@"


def without_login(value: Any, *, written: bool = False) -> Any:
    """An address may be http://name:password@host, and many texts hold one. ``written`` by the user:
    only what is surely an address is changed."""
    if isinstance(value, dict):
        return {without_login(key): without_login(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [without_login(item) for item in value]
    if not isinstance(value, str) or "@" not in value:
        return value
    if value[0] in "{[":
        try:
            return json.dumps(without_login(json.loads(value)), ensure_ascii=False)
        except (ValueError, RecursionError):  # just a text that looks like it
            pass
    value = _URL.sub(_hide_in_url, value)
    return value if written else _BARE_ODD_LOGIN.sub(_hide_odd, _BARE_LOGIN.sub(rf"\1{HIDDEN}@", value))


def safe_address(address: Any) -> str:
    """For showing an address, whatever its password looks like."""
    text = str(address or "")
    if not has_login(text):
        return text
    text = text.strip()
    found = SCHEME.match(text)
    scheme = found[0] if found else ""
    rest = text[len(scheme):]
    return f"{scheme}{HIDDEN}@{rest[login_end(rest):]}"


def redact_text(value: Any, *addresses: Any) -> Any:
    """A text about targets with these addresses: also without what a library repeats of a login that it
    could not read. Dictionaries and lists are gone through."""
    if isinstance(value, dict):
        return {redact_text(key, *addresses): redact_text(item, *addresses) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_text(item, *addresses) for item in value]
    if not isinstance(value, str) or not value:
        return value
    for address in addresses:
        if has_login(str(address or "")):
            value = value.replace(str(address).strip(), safe_address(address))
            for piece in login_parts(str(address)):
                value = value.replace(piece, HIDDEN)
    return without_login(value)


def redact_shown(row: dict[str, Any], address: Any = None) -> dict[str, Any]:
    """For the screens of this computer: names and keys stay, because the page asks for changes by them."""
    address = row.get("address") if address is None else address
    if not has_login(str(address or "")):
        return row
    return {**row, **redact_row({name: row[name] for name in ("address", "error_msg", "detail", "warnings") if name in row}, address)}


def redact_row(row: dict[str, Any], address: Any = None) -> dict[str, Any]:
    """A record with an ``address`` field, all of its texts included."""
    address = row.get("address") if address is None else address
    return {key: safe_address(value) if key == "address" else redact_text(value, address) for key, value in row.items()}
