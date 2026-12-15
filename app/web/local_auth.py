"""Local management-service authentication (spec §5.4 "统一引导流程").

The daemon writes a one-shot ``bootstrap.html`` (mode ``0600``) into the
user's private runtime directory.  The window opens that *file*, whose form
auto-POSTs a single-use ``bootstrap_code`` to ``/api/auth/bootstrap``; the
server answers with an ``HttpOnly; SameSite=Strict`` session cookie and a
``200`` same-origin page that navigates to ``/``.  A ``303`` is deliberately
avoided: a redirect chain that starts at ``file://`` is a cross-site
navigation, so the first hop would not carry a ``SameSite=Strict`` cookie.

Every ``/api/local/*`` request then passes :meth:`LocalAuthManager.verify_request`:

* socket peer must be ``127.0.0.1`` (no LAN or other-interface access);
* ``Host`` must equal ``127.0.0.1:<port>`` (blocks DNS rebinding);
* the session cookie must be valid, and the request must also carry that
  session's page token (``X-NM-Session`` header, or ``nm_session`` query for
  downloads and event streams).  Cookies are not port-scoped, so in browser
  mode another server on 127.0.0.1 could receive the cookie; the page token
  lives in ``sessionStorage``, which is scoped to this origin's port;
* writes (``POST/PUT/PATCH/DELETE``) also need ``X-NM-Requested-With: 1`` and
  ``Origin: http://127.0.0.1:<port>`` -- a foreign page cannot add a custom
  header to a cross-origin request without a CORS preflight we never grant.
"""
from __future__ import annotations

import hmac
import html
import secrets
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.utils.private_files import write_private_file  # noqa: F401  (re-exported)
from app.web.security_shared import read_capped_form

LOCAL_SESSION_COOKIE = "nm_local_session"
BOOTSTRAP_FILE_NAME = "bootstrap.html"
BOOTSTRAP_CODE_TTL_SECONDS = 60.0
MAX_BOOTSTRAP_BODY_BYTES = 4096
LOOPBACK_IP = "127.0.0.1"
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CSRF_HEADER = "X-NM-Requested-With"
PAGE_TOKEN_HEADER = "X-NM-Session"
PAGE_TOKEN_QUERY = "nm_session"
PAGE_TOKEN_STORAGE_KEY = "nm_session"  # sessionStorage key used by the SPA


class LocalAuthManager:
    def __init__(self, expected_port: int) -> None:
        self.expected_port = int(expected_port)
        self.expected_host = f"{LOOPBACK_IP}:{self.expected_port}"
        self.expected_origin = f"http://{self.expected_host}"
        # Lets the window subprocess (which cannot read the WebView's cookies)
        # subscribe to /api/local/window-events; published via runtime.json.
        self.wakeup_token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._codes: dict[str, float] = {}  # code -> monotonic expiry
        self._latest_code = ""
        self._bootstrap_path: Path | None = None
        self._sessions: dict[str, str] = {}  # cookie -> page token, live for the daemon's lifetime

    # -- bootstrap ---------------------------------------------------------
    def issue_bootstrap_file(self, runtime_dir: Path) -> Path:
        code = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._codes = {c: exp for c, exp in self._codes.items() if exp > now}
            self._codes[code] = now + BOOTSTRAP_CODE_TTL_SECONDS
            self._latest_code = code
        action = f"{self.expected_origin}/api/auth/bootstrap"
        page = (
            "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<title>正在打开 NetworkMonitor…</title></head><body>"
            f"<form id=\"nm-boot\" method=\"post\" action=\"{html.escape(action)}\">"
            f"<input type=\"hidden\" name=\"code\" value=\"{html.escape(code)}\">"
            "<noscript><button type=\"submit\">继续打开</button></noscript></form>"
            "<script>document.getElementById(\"nm-boot\").submit();</script>"
            "</body></html>\n"
        )
        path = write_private_file(Path(runtime_dir) / BOOTSTRAP_FILE_NAME, page)
        with self._lock:
            self._bootstrap_path = path
        return path

    def _peek_latest_code_for_test(self) -> str:
        with self._lock:
            return self._latest_code

    def _consume_code(self, code: str) -> bool:
        now = time.monotonic()
        with self._lock:
            match = next((c for c in self._codes if hmac.compare_digest(c.encode(), code.encode())), None)
            if match is None:
                return False
            expiry = self._codes.pop(match)
            if expiry <= now:
                return False
            path = self._bootstrap_path if match == self._latest_code else None
            if path is not None:
                self._bootstrap_path = None
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
        return True

    def _issue_session(self) -> tuple[str, str]:
        """A new (cookie, page token) pair."""
        cookie, page_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[cookie] = page_token
        return cookie, page_token

    def has_session(self, token: str | None, page_token: str | None) -> bool:
        if not token or not page_token:
            return False
        with self._lock:
            expected = self._sessions.get(token)
        return expected is not None and hmac.compare_digest(expected.encode(), page_token.encode())

    def mount_bootstrap_routes(self, app: FastAPI) -> None:
        @app.post("/api/auth/bootstrap", response_model=None)
        async def bootstrap(request: Request) -> Response:
            # Origin is "null" from file:// and the form cannot set custom
            # headers, so only peer IP, Host and the one-shot code are checked.
            self._require_loopback_peer_and_host(request)
            form = await read_capped_form(request, MAX_BOOTSTRAP_BODY_BYTES)
            if form is None:
                raise HTTPException(status_code=400, detail="bad_request")
            if not self._consume_code(str(form.get("code") or "")):
                raise HTTPException(status_code=403, detail="forbidden")
            nonce = secrets.token_urlsafe(16)
            cookie, page_token = self._issue_session()
            page = (
                "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
                f"<script nonce=\"{nonce}\">sessionStorage.setItem(\"{PAGE_TOKEN_STORAGE_KEY}\", \"{page_token}\");"
                "window.location.replace(\"/\");</script>"
                "</head><body></body></html>"
            )
            response = HTMLResponse(page)
            response.headers["Content-Security-Policy"] = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'"
            )
            response.headers["Cache-Control"] = "no-store"
            response.headers["Set-Cookie"] = (
                f"{LOCAL_SESSION_COOKIE}={cookie}; HttpOnly; SameSite=Strict; Path=/"
            )
            return response

    # -- request guards ----------------------------------------------------
    def require_loopback(self, request: Request) -> None:
        """Peer IP and Host checks only (static page, wakeup routes)."""
        self._require_loopback_peer_and_host(request)

    def _require_loopback_peer_and_host(self, request: Request) -> None:
        peer = request.client.host if request.client else ""
        if peer != LOOPBACK_IP:
            raise HTTPException(status_code=403, detail="forbidden")
        if request.headers.get("host", "") != self.expected_host:
            raise HTTPException(status_code=403, detail="forbidden")

    def verify_request(self, request: Request) -> None:
        """FastAPI dependency guarding every ``/api/local/*`` route."""
        self._require_loopback_peer_and_host(request)
        page_token = request.headers.get(PAGE_TOKEN_HEADER) or request.query_params.get(PAGE_TOKEN_QUERY)
        if not self.has_session(request.cookies.get(LOCAL_SESSION_COOKIE), page_token):
            raise HTTPException(status_code=401, detail="unauthorized")
        if request.method.upper() in WRITE_METHODS:
            if request.headers.get(CSRF_HEADER) != "1":
                raise HTTPException(status_code=403, detail="forbidden")
            if request.headers.get("origin") != self.expected_origin:
                raise HTTPException(status_code=403, detail="forbidden")

    def verify_wakeup_token(self, token: str) -> bool:
        return bool(token) and hmac.compare_digest(str(token).encode(), self.wakeup_token.encode())
