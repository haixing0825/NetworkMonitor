"""How the monitoring daemon and the session host (``app.session_host``) talk. Used by both sides (V4.4 P1-3).

The host holds the vault. Plain passwords go only between the page and the host, never through the daemon.
The daemon hands the page a ticket for the host, and calls the host itself for ``ACTIONS`` only, none of
which may carry a password in either direction.

* The host writes ``DISCOVERY_FILE`` (this user only) into the runtime directory: ``contract_version``,
  ``port`` on 127.0.0.1, ``secret`` (at least 32 characters, new at every start) and ``pid``; it removes it at the end.
* Internal: ``POST /internal/v1/<action>`` with a JSON body and the headers of ``sign_request``; the host checks them
  with ``verify_request``. Answers are JSON; an error has a status of 400 or more and ``{"code": ...}``.

  - ``status`` ``{}`` -> ``{"state": "ready"}``; ``{"op_id"}`` -> ``{"state": "staged|active|discarded|unknown"}``
  - ``rows`` ``{"import_id", "offset", "limit"}`` -> ``{"filename", "total", "rows": [...]}``, see ``ROW_FIELDS``
  - ``stage`` ``{"op_id", "import_id", "items": [{"row_no", "asset_id"}]}`` -> ``{"state": "staged"}``: credentials of
    these rows are kept for these assets, but not used yet
  - ``activate`` / ``discard`` ``{"op_id"}``: make them valid, or forget them. Both may come again after a crash and
    must then answer as before; ``discard`` of an unknown ``op_id`` is no error.

* A ticket opens one session of the page with the host; ``verify_ticket`` accepts it once.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Mapping
from typing import Any

CONTRACT_VERSION = 1
DISCOVERY_FILE = "session-host.json"
INTERNAL_PREFIX = "/internal/v1/"
ACTIONS = ("stage", "activate", "discard", "status", "rows")
TICKET_SECONDS = 30
REQUEST_SECONDS = 30
MIN_SECRET_LENGTH = 32
TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER = "X-NM-Host-Time", "X-NM-Host-Nonce", "X-NM-Host-Signature"
# All that a row may have. ``notes``: free text, in which the host has looked for passwords. ``credential`` says which slots are filled ({"slots": ["A", "B"]}), never with what.
ROW_FIELDS = ("row_no", "name", "group_name", "device_type", "mgmt_ip", "asset_tag", "location", "owner", "warranty_until",
              "notes", "endpoints", "credential", "errors")
ENDPOINT_FIELDS = ("label", "kind", "scheme", "host", "port", "path", "username_hint", "is_primary", "allow_http_autofill")


class ProtocolError(ValueError):
    pass


class UsedNonces:
    """Each nonce is good once. Kept until it would be too old anyway."""

    def __init__(self) -> None:
        self._until: dict[str, float] = {}
        self._lock = threading.Lock()

    def use(self, nonce: str, until: float, now: float) -> bool:
        with self._lock:
            self._until = {known: end for known, end in self._until.items() if end >= now}
            if nonce in self._until:
                return False
            self._until[nonce] = until
            return True


def _sign(secret: str, purpose: str, *parts: str) -> str:
    message = "\n".join((purpose, *parts)).encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def sign_request(secret: str, action: str, body: bytes, now: float | None = None) -> dict[str, str]:
    at, nonce = str(int(time.time() if now is None else now)), secrets.token_hex(16)
    return {TIME_HEADER: at, NONCE_HEADER: nonce,
            SIGNATURE_HEADER: _sign(secret, "nm-host-request", action, at, nonce, hashlib.sha256(body).hexdigest())}


def verify_request(secret: str, action: str, body: bytes, headers: Mapping[str, str], used: UsedNonces, now: float | None = None) -> None:
    """For the host. Raises ``ProtocolError``. ``headers`` must find names in any case, as those of Starlette do."""
    now = time.time() if now is None else now
    at, nonce, signature = (str(headers.get(name) or "") for name in (TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER))
    expected = _sign(secret, "nm-host-request", action, at, nonce, hashlib.sha256(body).hexdigest())
    if action not in ACTIONS or not hmac.compare_digest(signature.encode(), expected.encode()):
        raise ProtocolError("bad signature")
    if abs(now - int(at)) > REQUEST_SECONDS or not used.use(nonce, now + 2 * REQUEST_SECONDS, now):
        raise ProtocolError("too old or used")


def issue_ticket(secret: str, origin: str, now: float | None = None) -> tuple[str, int]:
    """The ticket and for how many seconds it is good."""
    now = time.time() if now is None else now
    payload = json.dumps({"v": CONTRACT_VERSION, "nonce": secrets.token_urlsafe(24), "exp": int(now) + TICKET_SECONDS, "origin": origin},
                         separators=(",", ":"))
    text = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"{text}.{_sign(secret, 'nm-host-ticket', text)}", TICKET_SECONDS


def verify_ticket(secret: str, ticket: str, origin: str, used: UsedNonces, now: float | None = None) -> dict[str, Any]:
    """For the host. ``origin``: of the request that brings the ticket. Raises ``ProtocolError``."""
    now = time.time() if now is None else now
    text, _dot, signature = str(ticket or "").partition(".")
    if not hmac.compare_digest(signature.encode(), _sign(secret, "nm-host-ticket", text).encode()):
        raise ProtocolError("bad ticket")
    payload = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    if payload["v"] != CONTRACT_VERSION or payload["origin"] != origin or payload["exp"] < now:
        raise ProtocolError("ticket not valid here or now")
    if not used.use(payload["nonce"], payload["exp"], now):
        raise ProtocolError("ticket already used")
    return payload
