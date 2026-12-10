"""Security pieces shared by the FastAPI services.

The rules are the ones the stdlib dashboard (``app.core.web_server``) has
shipped since v4.0: password required off-loopback (C1), 5 failures in 5
minutes lock a client out for 5 minutes, ``HttpOnly`` session cookies, and a
strict CSP.  The helpers below are re-exported from there so both servers keep
one definition until the stdlib server is removed.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

if TYPE_CHECKING:
    from starlette.requests import Request

from app.core.web_server import (  # noqa: F401  (re-exported)
    content_security_policy,
    exposed_without_password_message,
    is_loopback_host,
    sanitize_target_rows,
)

SESSION_COOKIE = "nm_ro_session"
SESSION_TTL_SECONDS = 12 * 3600
LOGIN_MAX_FAILURES = 5
LOGIN_FAILURE_WINDOW_SECONDS = 300
LOGIN_LOCKOUT_SECONDS = 300

def spa_content_security_policy(script_nonce: str) -> str:
    """CSP for the built single-page app.

    Vite emits ``/assets/*.js`` chunks (some loaded by dynamic import) and a
    stylesheet, so scripts and styles may also come from this origin.  Nothing
    may load from any other origin: the app is fully offline.
    """
    return (
        "default-src 'none'; "
        f"script-src 'self' 'nonce-{script_nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'self'; "
        "base-uri 'none'"
    )


# Who to call about a device is internal; the LAN view is shared by everyone
# who knows one PIN, so it never carries contact details.
_LAN_HIDDEN_FIELDS = ("owner",)


def sanitize_lan_targets(targets: list[dict[str, Any]], snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Whitelisted target rows for the LAN view: no secrets, no contact details."""
    return [
        {k: v for k, v in row.items() if k not in _LAN_HIDDEN_FIELDS}
        for row in sanitize_target_rows(targets, snapshot)
    ]


def sanitize_lan_topology(graph: dict[str, Any]) -> dict[str, Any]:
    """Topology graph for the LAN view, nodes stripped of contact details."""
    nodes = [
        {k: v for k, v in node.items() if k not in _LAN_HIDDEN_FIELDS}
        for node in graph.get("nodes", [])
    ]
    return {**graph, "nodes": nodes}


async def read_capped_form(request: "Request", limit: int) -> dict[str, str] | None:
    """Parse a small ``application/x-www-form-urlencoded`` body.

    Counts the bytes actually received instead of trusting ``Content-Length``
    (a chunked request has none), and stops reading past ``limit``.  Returns
    ``None`` when the body is too large or not url-encoded.
    """
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return None
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit or int(declared) < 0:
                return None
        except ValueError:
            return None
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > limit:
            return None
    fields = parse_qs(received.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {key: values[0] for key, values in fields.items() if values}


class PinSessionGuard:
    """PIN check, brute-force lockout and session tokens for the LAN view."""

    def __init__(self, password: str) -> None:
        self.password = str(password or "").strip()
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def reserve_attempt(self, client: str) -> float:
        """Check the lockout and pre-charge one failure atomically.

        Returns seconds left in an active lockout (attempt refused) or 0.0.
        Charging before the password is checked, in the same critical section,
        stops concurrent requests from all slipping past the cap; a successful
        login clears the charge.
        """
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(client, 0.0)
            if until > now:
                return until - now
            self._locked_until.pop(client, None)
            recent = [t for t in self._failures.get(client, []) if now - t < LOGIN_FAILURE_WINDOW_SECONDS]
            recent.append(now)
            if len(recent) >= LOGIN_MAX_FAILURES:
                self._locked_until[client] = now + LOGIN_LOCKOUT_SECONDS
                self._failures.pop(client, None)
            else:
                self._failures[client] = recent
            return 0.0

    def clear_failures(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)
            self._locked_until.pop(client, None)

    def check_password(self, candidate: str) -> bool:
        if not self.password:
            return True
        return hmac.compare_digest(str(candidate).encode("utf-8"), self.password.encode("utf-8"))

    def issue_session(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self._sessions = {k: exp for k, exp in self._sessions.items() if exp > now}
            self._sessions[token] = now + SESSION_TTL_SECONDS
        return token

    def revoke(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def is_authenticated(self, token: str | None) -> bool:
        if not self.password:
            return True
        if not token:
            return False
        with self._lock:
            expiry = self._sessions.get(token)
            return expiry is not None and expiry > time.time()

    @staticmethod
    def cookie_header(token: str) -> str:
        return f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/"


# -- local service: secrets never leave the daemon in clear (spec §5.4 item 3) --
SECRET_MASK = "••••••••"


def _mask_fields(data: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    masked = dict(data)
    for key in fields:
        if masked.get(key):
            masked[key] = SECRET_MASK
    return masked


def merge_masked_secrets(
    existing: dict[str, Any] | None, incoming: dict[str, Any], keys: tuple[str, ...] | list[str],
) -> dict[str, Any]:
    """``incoming`` with every secret still equal to the mask put back from ``existing``."""
    restored = dict(incoming)
    for key in keys:
        if restored.get(key) == SECRET_MASK:
            restored[key] = (existing or {}).get(key, "")
    return restored


def _restore_fields(draft: dict[str, Any], original: dict[str, Any] | None, fields: tuple[str, ...]) -> dict[str, Any]:
    return merge_masked_secrets(original, draft, fields)


def mask_target_secrets(target: dict[str, Any]) -> dict[str, Any]:
    from app.utils.config import REDACTED_TARGET_KEYS

    return _mask_fields(target, REDACTED_TARGET_KEYS)


def restore_target_secrets(draft: dict[str, Any], original: dict[str, Any] | None) -> dict[str, Any]:
    """Put back saved secrets wherever the browser returned the mask unchanged."""
    from app.utils.config import REDACTED_TARGET_KEYS

    return _restore_fields(draft, original, REDACTED_TARGET_KEYS)


def mask_settings_secrets(settings: dict[str, Any]) -> dict[str, Any]:
    from app.utils.config import REDACTED_SETTING_KEYS

    return _mask_fields(settings, REDACTED_SETTING_KEYS)


def restore_settings_secrets(draft: dict[str, Any], original: dict[str, Any]) -> dict[str, Any]:
    from app.utils.config import REDACTED_SETTING_KEYS

    return _restore_fields(draft, original, REDACTED_SETTING_KEYS)
