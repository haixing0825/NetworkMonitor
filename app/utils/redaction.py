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
_WORDS = re.compile(r"[^\s|]+")  # "|" stands in keys (name|address|type)
_AFTER_PORT = ",;.)]}>'\"\u3001\uff0c\u3002\uff1b\uff09\u300d\u201d"


def _hide_in_urls(text: str) -> str:
    parts, done = [], 0
    for found in _URL.finditer(text):
        begin, end = found.start(1), found.end(1)
        if begin < done:
            continue
        hidden = login_end(found[1])
        if not hidden and _cut_short(found[1]):
            # A password with a space: up to the last "@" before the next address or line.
            stop = min((at for at in (text.find("://", end), text.find("\n", end)) if at >= 0), default=len(text))
            hidden = text.rfind("@", end, stop) + 1 - begin
        if hidden > 0:
            parts += [text[done:begin], HIDDEN, "@"]
            done = begin + hidden
    return "".join((*parts, text[done:]))


def _cut_short(rest: str) -> bool:
    """What should be the port is none, and no "@" follows it: ``name:pass`` of ``name:pass word@host``."""
    port = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition(":")
    last = port[2].rstrip(_AFTER_PORT)
    return bool(port[1] and last and not is_port(last) and not rest.startswith("["))


def _hide_in_word(found: re.Match[str]) -> str:
    """Web checks put http:// before an address without it: name:password@host also stands alone."""
    word = found[0]
    last, colon = word.rfind("@"), word.find(":")
    if last < 0 or not 0 <= colon < last:
        return word
    begin = word.rfind("(", 0, colon) + 1
    path = re.compile(r"[/?#]").search(word, begin)
    if path is None or path.start() > colon:
        at = word.rfind("@", colon, path.start() if path else len(word))
        if at >= 0:
            return f"{word[:begin]}{HIDDEN}{word[at:]}"
        # The same with a password that holds "/", "?" or "#": then no port follows the colon.
        if path and "://" not in word and not is_port(word[colon + 1:path.start()]) and "@" not in word[begin:colon]:
            return f"{word[:begin]}{HIDDEN}{word[last:]}"
    return word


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
    value = _hide_in_urls(value)
    return value if written else _WORDS.sub(_hide_in_word, value)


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


def shown_name(name: Any, address: Any = None) -> str:
    """The name of a target in a list of names: many are named like their address."""
    text = str(redact_text(str(name or ""), address))
    return safe_address(text) if SCHEME.match(text) else text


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
