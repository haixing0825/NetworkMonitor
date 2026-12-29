"""Keys from passwords (Argon2id) and sealed texts (AES-256-GCM) of the vault."""
from __future__ import annotations

import json
import os
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

KEY_BYTES, NONCE_BYTES, SALT_BYTES = 32, 12, 16
# A file says itself what its key costs. More than this is an attack or damage, and is refused before it is paid.
MAX_MEMORY_KIB, MAX_ITERATIONS, MAX_LANES = 256 * 1024, 10, 4
_one_at_a_time = threading.Lock()  # so that many requests cannot take many times the memory


@dataclass(frozen=True)
class KdfParams:
    memory_kib: int = 64 * 1024
    iterations: int = 3
    lanes: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {"name": "argon2id", "memory_kib": self.memory_kib, "iterations": self.iterations, "lanes": self.lanes}

    @classmethod
    def from_dict(cls, raw: Any) -> KdfParams:
        """Raises ``ValueError``."""
        if not isinstance(raw, dict) or raw.get("name") != "argon2id":
            raise ValueError("unknown kdf")
        memory, iterations, lanes = raw.get("memory_kib"), raw.get("iterations"), raw.get("lanes")
        if any(type(value) is not int for value in (memory, iterations, lanes)):
            raise ValueError("kdf cost is not a number")
        if not (1 <= lanes <= MAX_LANES and 8 * lanes <= memory <= MAX_MEMORY_KIB and 1 <= iterations <= MAX_ITERATIONS):
            raise ValueError("kdf cost out of range")
        return cls(memory, iterations, lanes)


def derive(password: str, salt: bytes, params: KdfParams) -> bytearray:
    text = unicodedata.normalize("NFC", password).encode()  # the same letter may be typed in two ways
    with _one_at_a_time:
        return bytearray(Argon2id(salt=salt, length=KEY_BYTES, iterations=params.iterations, lanes=params.lanes,
                                  memory_cost=params.memory_kib).derive(text))


def bound(*parts: Any) -> bytes:
    """What a sealed text belongs to. As JSON, so that no two lists of parts give the same bytes."""
    return json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()


def seal(key: bytes | bytearray, plain: bytes | bytearray, belongs_to: bytes) -> tuple[bytes, bytes]:
    nonce = os.urandom(NONCE_BYTES)
    return nonce, AESGCM(key).encrypt(nonce, plain, belongs_to)


def unseal(key: bytes | bytearray, nonce: bytes, text: bytes, belongs_to: bytes) -> bytes:
    """Raises ``cryptography.exceptions.InvalidTag``."""
    return AESGCM(key).decrypt(nonce, text, belongs_to)


def wipe(secret: bytearray | None) -> None:
    """As far as Python allows: copies that libraries made are not reached."""
    if secret is not None:
        secret[:] = bytes(len(secret))
