"""Validation for host values that are passed to external programs (ping, ssh, mstsc...)."""
from __future__ import annotations

import re

# Hostnames, IPv4, and bare IPv6 (no brackets), optionally prefixed by an SSH
# user. Deliberately excludes whitespace and every shell / cmd.exe
# metacharacter (& | < > ^ " ' % ; ` $ ( ) ...), so a value from targets.json
# or an imported config bundle can never be interpreted as a command.
_USER_RE = r"[A-Za-z0-9._][A-Za-z0-9._-]{0,63}"
_HOST_RE = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,252}"
_SAFE_HOST_RE = re.compile(rf"^(?:{_USER_RE}@)?{_HOST_RE}$")
_SAFE_PLAIN_HOST_RE = re.compile(rf"^{_HOST_RE}$")


def is_safe_host_argument(value: str, *, allow_user: bool = False) -> bool:
    """Return True if ``value`` is a plain host (or user@host) safe to pass as a CLI argument.

    A leading '-' is rejected because it would be parsed as an option by
    ping/ssh/tracert (e.g. ``-oProxyCommand=...`` runs an arbitrary command).
    """
    text = str(value or "")
    pattern = _SAFE_HOST_RE if allow_user else _SAFE_PLAIN_HOST_RE
    return bool(pattern.fullmatch(text))


def is_safe_username(value: str) -> bool:
    """A plain account name that is safe as a CLI argument; one that begins with "-" would be an option."""
    return bool(re.fullmatch(_USER_RE, str(value or "")))
