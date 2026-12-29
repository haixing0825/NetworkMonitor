"""The one parser of what users type as an address: URL, host, host:port, IPv6 or [IPv6]:port (V4.4).

Used where addresses are taken in, compared and opened. No error repeats the address: it may hold a password.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import unquote

SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]{0,31})://")
_PATH = re.compile(r"[/?#]")
_MIN_PIECE = 3  # a shorter piece of a password also stands in ordinary words and numbers
_MIN_ALONE = 4  # the same for a whole password, in texts that are not about its own address

LOGIN_REFUSED = "地址中不能包含账号或密码。请去掉“@”及其前面的内容，把账号密码存入保险箱。"
PORT_INVALID = "地址中的端口无效，必须是 1-65535 的数字。"
IPV6_INVALID = "地址中的 IPv6 格式无效，应写成 [IPv6] 或 [IPv6]:端口。"
HOST_MISSING = "地址中缺少主机名或 IP。"


class AddressError(ValueError):
    """The message can be shown as it is."""


@dataclass(frozen=True)
class Address:
    scheme: str
    host: str  # an IPv6 address without brackets
    port: int | None
    path: str  # with query and fragment
    has_login: bool = False


def _split(rest: str) -> tuple[str, str]:
    found = _PATH.search(rest)
    return (rest[:found.start()], rest[found.start():]) if found else (rest, "")


def is_port(text: str) -> bool:
    return text.isascii() and text.isdigit() and len(text) <= 5 and 1 <= int(text) <= 65535


def _is_ipv6(text: str) -> bool:
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def split_host_port(text: str) -> tuple[str, int | None]:
    """``host``, ``host:port``, a bare IPv6 address or ``[IPv6]:port``."""
    if text.startswith("["):
        host, closed, tail = text[1:].partition("]")
        if not closed or not _is_ipv6(host) or tail and not tail.startswith(":"):
            raise AddressError(IPV6_INVALID)
        port = tail[1:] if tail else None
    elif _is_ipv6(text):
        host, port = text, None
    else:
        host, colon, last = text.rpartition(":")
        host, port = (host, last) if colon else (text, None)
    if not host:
        raise AddressError(HOST_MISSING)
    if port is not None and not is_port(port):
        raise AddressError(PORT_INVALID)
    return host, int(port) if port is not None else None


def login_end(rest: str) -> int:
    """Where the login ends in what follows ``://``, 0 without one.

    A password may hold "/" or "#", which end the host for every URL parser. Then what they take for the
    port is none, and the login goes up to the last "@".
    """
    authority, _path = _split(rest)
    at = authority.rfind("@") + 1
    try:
        split_host_port(authority[at:])
    except AddressError:
        return max(at, rest.rfind("@") + 1)
    return at


def _parts(address: str) -> tuple[str, str, str]:
    """Scheme with ``://``, login with ``@``, and the rest."""
    text = str(address or "").strip()
    found = SCHEME.match(text)
    scheme = found[0] if found else ""
    rest = text[len(scheme):]
    end = login_end(rest)
    return scheme, rest[:end], rest[end:]


def has_login(address: str) -> bool:
    return "@" in str(address or "") and bool(_parts(address)[1])


def strip_login(address: str) -> str:
    """The address as it can be opened without the login."""
    scheme, _login, rest = _parts(address)
    return scheme + rest


def login_parts(address: str) -> list[str]:
    """What must not be shown of an address, the longest first: also the pieces that a library that cannot
    read the address repeats in its message."""
    login = _parts(address)[1][:-1] if has_login(address) else ""
    if not login:
        return []
    user, _colon, password = login.partition(":")
    found = {login, user, password, unquote(login), unquote(user), unquote(password)}
    found |= {f"{user}:{piece}" for piece in _PATH.split(password)[:1] if piece}
    found |= {piece for text in (login, unquote(password)) for cut in (r"[/?#@:]+", r"[/?#@:\s]+") for piece in re.split(cut, text)}
    return sorted((piece for piece in found if len(piece) >= _MIN_PIECE), key=lambda piece: (-len(piece), piece))


def login_passwords(address: str) -> list[str]:
    """The password of an address, as it is written and as it is meant, if it is long enough to be told from
    ordinary text in what is about something else."""
    password = _parts(address)[1][:-1].partition(":")[2] if has_login(address) else ""
    return [text for text in {password, unquote(password)} if len(text) >= _MIN_ALONE]


def parse_address(text: str) -> Address:
    """Raises ``AddressError``. A login is reported, not refused: see ``check_new_address``."""
    scheme, login, rest = _parts(text)
    authority, path = _split(rest)
    if not scheme and path:
        authority, path = rest, ""  # only a URL has a path
    host, port = split_host_port(authority)
    return Address(scheme[:-3].lower(), host, port, path, bool(login))


def check_new_address(text: str) -> None:
    """For an address that is taken in now: no login, and a port that exists. Raises ``AddressError``."""
    if has_login(text):
        raise AddressError(LOGIN_REFUSED)
    parse_address(text)


def format_host_port(host: str, port: int | None) -> str:
    shown = f"[{host}]" if ":" in host else host
    return shown if port is None else f"{shown}:{port}"


def bare_host(text: str) -> str:
    """The host alone; the text itself if it cannot be read."""
    try:
        return parse_address(text).host
    except AddressError:
        return str(text or "").strip()
