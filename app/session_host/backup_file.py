"""A ``.nmvault`` file: one line of JSON that says how the key is made, then everything else sealed under it.

The line is not secret, but it is part of what is sealed: a changed one does not open.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidTag

from app.session_host import crypto
from app.session_host.errors import HostApiError

MAGIC, FORMAT = "NMVAULT", 1
MAX_BYTES = 32 * 1024 * 1024
_START = f'{{"magic":"{MAGIC}"'.encode()
_MAX_HEADER = 4096


def is_backup(raw: bytes | bytearray) -> bool:
    return raw.startswith(_START)


def _broken() -> HostApiError:
    return HostApiError(422, "BACKUP_INVALID", "这不是可用的保险箱备份文件，或文件已损坏。没有改动任何内容。")


def pack(content: dict[str, Any], password: str, kdf: crypto.KdfParams, app_version: str) -> bytes:
    salt, nonce = os.urandom(crypto.SALT_BYTES), os.urandom(crypto.NONCE_BYTES)
    header = json.dumps({"magic": MAGIC, "format": FORMAT, "created_at": datetime.now().isoformat(timespec="seconds"), "app_version": app_version,
                         "kdf": kdf.to_dict(), "salt": base64.b64encode(salt).decode(), "nonce": base64.b64encode(nonce).decode()},
                        separators=(",", ":")).encode()
    key = crypto.derive(password, salt, kdf)
    try:
        return header + b"\n" + crypto.AESGCM(key).encrypt(nonce, json.dumps(content, ensure_ascii=False).encode(), header)
    finally:
        crypto.wipe(key)


def unpack(raw: bytes, password: str) -> dict[str, Any]:
    """Reads only. Raises ``HostApiError``; the cost of the key is checked before it is paid."""
    header, newline, text = raw.partition(b"\n")
    try:
        if not newline or len(header) > _MAX_HEADER:
            raise ValueError("header")
        fields = json.loads(header)
        if fields["magic"] != MAGIC or type(fields["format"]) is not int:
            raise ValueError("magic")
        if fields["format"] > FORMAT:
            raise HostApiError(422, "BACKUP_TOO_NEW", "这个备份由更新版本的网哨创建，请先升级网哨。没有改动任何内容。")
        kdf = crypto.KdfParams.from_dict(fields["kdf"])
        salt, nonce = (base64.b64decode(fields[name], validate=True) for name in ("salt", "nonce"))
        if not 8 <= len(salt) <= 64 or len(nonce) != crypto.NONCE_BYTES:
            raise ValueError("salt")
    except (ValueError, KeyError, TypeError, RecursionError, binascii.Error):
        raise _broken() from None
    key = crypto.derive(password, salt, kdf)
    try:
        content = json.loads(crypto.unseal(key, nonce, text, header))
    except InvalidTag:
        raise HostApiError(403, "WRONG_BACKUP_PASSWORD", "备份口令不正确，或备份文件已损坏。没有改动任何内容。") from None
    except (ValueError, RecursionError):
        raise _broken() from None
    finally:
        crypto.wipe(key)
    if not isinstance(content, dict):
        raise _broken()
    return content
