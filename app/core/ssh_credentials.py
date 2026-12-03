"""Locally encrypted reusable read-only SSH credential templates."""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import platform
import secrets
import tempfile
import uuid
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_ENC_PREFIX = "enc:v1:"


def _ensure_local_key_material(config_dir: Path) -> bytes:
    """Load or create a machine-local random salt stored next to config/ (excluded from redacted exports)."""
    salt_path = config_dir / ".cred_salt"
    config_dir.mkdir(parents=True, exist_ok=True)
    if salt_path.exists():
        salt = salt_path.read_bytes()
        if len(salt) >= 16:
            return salt
    salt = secrets.token_bytes(32)
    salt_path.write_bytes(salt)
    if os.name != "nt":
        try:
            os.chmod(salt_path, 0o600)
        except OSError:
            pass
    return salt


def _machine_node() -> str:
    """Return the same value platform.node() does, immune to temporary monkeypatching.

    snmp_check briefly swaps platform.node while constructing pysnmp engines
    on hosts with non-ASCII names; platform.uname() is cached separately and
    is not affected, so key derivation stays stable across threads.
    """
    return platform.uname().node


def _login_name() -> str:
    """Return the login name; os.getlogin() raises without a controlling terminal."""
    try:
        return os.getlogin()
    except OSError:
        # Linux/Kylin XDG autostart and some service contexts have no
        # controlling terminal. getpass reads LOGNAME/USER/pwd, which matches
        # os.getlogin() for a normal desktop session.
        return getpass.getuser()


def _derive_fernet(config_dir: Path) -> Fernet:
    """Derive a Fernet key from local machine identity + per-install random salt."""
    salt = _ensure_local_key_material(config_dir)
    machine_seed = f"{_machine_node()}|{_login_name()}|NetworkMonitor".encode("utf-8", errors="ignore")
    dk = hashlib.pbkdf2_hmac("sha256", machine_seed, salt, 120_000, dklen=32)
    return Fernet(base64.urlsafe_b64encode(dk))


def encrypt_secret(plaintext: str, config_dir: Path) -> str:
    """Encrypt a plaintext password into an opaque 'enc:v1:...' token."""
    text = str(plaintext or "")
    if not text:
        return ""
    if text.startswith(_ENC_PREFIX):
        return text
    token = _derive_fernet(config_dir).encrypt(text.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_secret(ciphertext: str, config_dir: Path) -> str:
    """Decrypt a stored 'enc:v1:...' token back into plaintext in memory only."""
    text = str(ciphertext or "")
    if not text:
        return ""
    if not text.startswith(_ENC_PREFIX):
        return text
    token = text[len(_ENC_PREFIX) :].encode("ascii")
    try:
        return _derive_fernet(config_dir).decrypt(token).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def load_ssh_credentials(path: Path) -> list[dict[str, Any]]:
    """Load saved SSH credential templates (passwords remain encrypted on disk)."""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "").strip()
        name = str(entry.get("name") or "").strip()
        username = str(entry.get("username") or "").strip()
        if not cid or not name or not username:
            continue
        try:
            port = max(1, min(65535, int(entry.get("port", 22))))
        except (TypeError, ValueError):
            port = 22
        items.append({
            "id": cid,
            "name": name,
            "username": username,
            "password_enc": str(entry.get("password_enc") or ""),
            "port": port,
            "vendor": str(entry.get("vendor") or "auto").lower(),
        })
    return items


def save_ssh_credentials(path: Path, credentials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Atomically save SSH credential templates with all passwords encrypted."""
    config_dir = path.parent
    config_dir.mkdir(parents=True, exist_ok=True)
    normalized: list[dict[str, Any]] = []
    for entry in credentials:
        name = str(entry.get("name") or "").strip()
        username = str(entry.get("username") or "").strip()
        if not name or not username:
            raise ValueError("凭据模板名称和用户名不能为空。")
        cid = str(entry.get("id") or "").strip() or f"ssh_{uuid.uuid4().hex[:8]}"
        try:
            port = int(entry.get("port", 22))
        except (TypeError, ValueError):
            raise ValueError("SSH 端口必须是数字。") from None
        if not 1 <= port <= 65535:
            raise ValueError("SSH 端口必须在 1-65535 范围内。")

        raw_pw = entry.get("password")
        if raw_pw is not None and str(raw_pw) != "":
            pw_enc = encrypt_secret(str(raw_pw), config_dir)
        else:
            pw_enc = str(entry.get("password_enc") or "")
        normalized.append({
            "id": cid,
            "name": name,
            "username": username,
            "password_enc": pw_enc,
            "port": port,
            "vendor": str(entry.get("vendor") or "auto").lower(),
        })

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=config_dir, prefix=".ssh_creds.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(normalized, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return normalized


def decrypt_credential_for_session(credential: dict[str, Any], config_dir: Path) -> dict[str, Any]:
    """Return an in-memory connection dict with decrypted password; never log this dict.

    ``decrypt_failed`` is True when a stored password exists but cannot be
    decrypted (machine/user changed or the salt file was replaced); callers
    must not attempt a login with the resulting empty password.
    """
    stored = str(credential.get("password_enc") or "")
    password = decrypt_secret(stored, config_dir)
    return {
        "decrypt_failed": bool(stored) and not password,
        "id": str(credential.get("id") or ""),
        "name": str(credential.get("name") or ""),
        "username": str(credential.get("username") or ""),
        "password": password,
        "port": int(credential.get("port", 22)),
        "vendor": str(credential.get("vendor") or "auto").lower(),
    }
