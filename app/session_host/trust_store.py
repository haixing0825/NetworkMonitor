"""Which SSH host keys and which self-signed certificates the user has found to be right. In ``vault.db``, not secret."""
from __future__ import annotations

import ipaddress
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from app.session_host.errors import HostApiError, invalid
from app.session_host.vault import Vault, clean_text, now_text
from app.session_host.vault_db import add_trust_tables
from app.utils.address import AddressError, format_host_port, split_host_port
from app.utils.netutil import is_safe_host_argument

Row = dict[str, Any]


def host_port_of(host: Any, port: Any) -> str:
    """The one way in which a place is written here: small letters, IPv6 in brackets and as short as it can be."""
    if not isinstance(host, str) or not is_safe_host_argument(host) or type(port) is not int or not 1 <= port <= 65535:
        raise invalid("主机地址或端口不正确。")
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        host = host.lower().rstrip(".")
    return format_host_port(host, port)


def clean_host_port(value: Any) -> str:
    try:
        host, port = split_host_port(value) if isinstance(value, str) else ("", None)
    except AddressError:
        host, port = "", None
    return host_port_of(host, port)


def clean_sha256(value: Any) -> str:
    """64 small hex digits; given with or without colons, as browsers and openssl write it."""
    text = value.replace(":", "").lower() if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise invalid("证书指纹应为 SHA-256（64 位十六进制）。")
    return text


class TrustStore:
    """Reading needs no unlocked vault: the browser asks for a pin at any time. Changing it does."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault

    def _rows(self, table: str, host_port: str | None = None) -> list[sqlite3.Row]:
        if not self._vault.exists():
            return []
        with self._vault.db.read() as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
                return []  # a vault of phase 1, in which nothing was trusted yet
            where, values = ("", ()) if host_port is None else ("WHERE host_port = ?", (host_port,))
            return connection.execute(f"SELECT * FROM {table} {where} ORDER BY host_port", values).fetchall()

    @contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        self._vault.require_unlocked()
        with self._vault.db.write() as connection:
            add_trust_tables(connection)
            yield connection

    def _write(self, statement: str, *values: Any) -> None:
        with self._writing() as connection:
            connection.execute(statement, values)

    # ---- SSH
    def host_key(self, host_port: str) -> Row | None:
        """``key_type``, ``sha256_fingerprint`` ("SHA256:..."), ``first_seen_at``, ``trusted_at``."""
        rows = self._rows("ssh_host_key", host_port)
        return dict(rows[0]) if rows else None

    def keep_host_key(self, host_port: str, key_type: str, fingerprint: str, first_seen_at: str) -> None:
        self._write("INSERT OR REPLACE INTO ssh_host_key (host_port, key_type, sha256_fingerprint, first_seen_at, trusted_at) VALUES (?, ?, ?, ?, ?)",
                    host_port, key_type, fingerprint, first_seen_at, now_text())

    # ---- certificates
    def pins(self, host_port: Any = None) -> list[Row]:
        rows = self._rows("cert_pin", None if host_port in (None, "") else clean_host_port(host_port))
        return [{"host_port": row["host_port"], "sha256": row["sha256_fingerprint"], "cn": row["subject_cn"], "pinned_at": row["pinned_at"], "note": row["note"]} for row in rows]

    def pin(self, host_port: Any, sha256: Any, cn: Any = None, note: Any = None, *, accept_change: bool = False) -> tuple[Row, bool]:
        """The pin, and whether another certificate was pinned there before, which takes ``accept_change``."""
        place, fingerprint = clean_host_port(host_port), clean_sha256(sha256)
        cn, note = clean_text(cn, 200, "证书名称"), clean_text(note, 200, "备注")
        with self._writing() as connection:
            before = connection.execute("SELECT sha256_fingerprint FROM cert_pin WHERE host_port = ?", (place,)).fetchone()
            changed = before is not None and before[0] != fingerprint
            if changed and accept_change is not True:
                raise HostApiError(409, "CERT_CHANGED", "设备证书指纹已变化，需要明确确认接受新证书后才能继续。")
            connection.execute("INSERT OR REPLACE INTO cert_pin (host_port, sha256_fingerprint, subject_cn, pinned_at, note) VALUES (?, ?, ?, ?, ?)",
                               (place, fingerprint, cn, now_text(), note))
        return self.pins(place)[0], changed

    def unpin(self, host_port: Any) -> str:
        """The place, also if nothing was pinned there."""
        place = clean_host_port(host_port)
        self._write("DELETE FROM cert_pin WHERE host_port = ?", place)
        return place
