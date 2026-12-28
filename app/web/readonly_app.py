"""LAN read-only service (FastAPI).

Mounted on its own uvicorn instance, separate from the local management
service, so the route table itself guarantees that nothing writable or
diagnostic is reachable from the LAN.  Exposes exactly: login/logout, health,
and four desensitised read views (overview, targets, topology, incidents).

Every data route is a plain ``def``: Starlette runs it in its thread pool, so
the SQLite reads behind it never block the event loop.
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from app.core.snmp_inspection import RULE_PREFIX as SNMP_INSPECTION_RULES
from app.core.assets import collect_warranty_warnings
from app.core.ops_reports import build_ops_report_data
from app.core.topology import build_topology_graph
from app.core.web_server import _render_dashboard_html, _render_login_html, is_loopback_host
from app.version import APP_AUTHOR, APP_VERSION
from app.web.derived_state import annotate_rows
from app.web.security_shared import (
    SESSION_COOKIE,
    PinSessionGuard,
    content_security_policy,
    read_capped_form,
    sanitize_lan_targets,
    sanitize_lan_topology,
    spa_content_security_policy,
)

STATE_CACHE_SECONDS = 3.0
INCIDENTS_CACHE_SECONDS = 60.0
RECENT_PLATFORM_EVENTS = 20
MAX_LOGIN_BODY_BYTES = 4096
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class _TimedCache:
    """Serve one value for ``ttl`` seconds so many screens share one DB read."""

    def __init__(self, ttl: float) -> None:
        self.ttl = ttl
        self._lock = threading.Lock()
        self._value: tuple[float, Any] | None = None

    def get(self, produce: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            if self._value is not None and now - self._value[0] < self.ttl:
                return self._value[1]
            value = produce()
            self._value = (now, value)
            return value


def inject_mode_script(index_html: str, mode: str, nonce: str) -> str:
    """Tell the single-page app which mode it runs in (``readonly`` / ``local``)."""
    script = f'<script nonce="{nonce}">window.__NM_MODE__={mode!r};</script>'
    if "</head>" in index_html:
        return index_html.replace("</head>", script + "</head>", 1)
    return script + index_html


def add_nonce_to_scripts(index_html: str, nonce: str) -> str:
    """Vite emits ``<script type="module" src=...>``; give each the page nonce."""
    return re.sub(r"<script(?![^>]*\bnonce=)", f'<script nonce="{nonce}"', index_html)


def serve_static_asset(static_dir: Path, relative: str) -> FileResponse:
    """Serve a file under ``static_dir`` and refuse anything that escapes it."""
    root = static_dir.resolve()
    candidate = (root / relative).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(candidate)


_LOOPBACK_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def _host_name(host_header: str) -> str:
    """``127.0.0.1:8765`` → ``127.0.0.1``; ``[::1]:8765`` → ``::1``."""
    value = host_header.strip().lower()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def create_readonly_app(
    get_state: Callable[[], dict[str, Any]],
    password: str,
    static_dir: Path | None = None,
    *,
    bind_host: str | None = None,
) -> FastAPI:
    guard = PinSessionGuard(password)
    state_cache = _TimedCache(STATE_CACHE_SECONDS)
    incidents_cache = _TimedCache(INCIDENTS_CACHE_SECONDS)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.guard = guard

    # Bound to loopback (where no password is required), only loopback names may be
    # used: a rebound name (DNS rebinding) must not reach the inventory.
    loopback_only = bind_host is not None and is_loopback_host(bind_host)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Any]) -> Response:
        if loopback_only and _host_name(request.headers.get("host", "")) not in _LOOPBACK_HOST_NAMES:
            response: Response = PlainTextResponse("Host not allowed", status_code=403)
        else:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        response.headers.setdefault("Content-Security-Policy", content_security_policy())
        return response

    def require_session(request: Request) -> None:
        if not guard.is_authenticated(request.cookies.get(SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="unauthorized")

    def client_of(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def state() -> dict[str, Any]:
        return state_cache.get(get_state)

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": APP_VERSION}

    @app.get("/login", response_model=None)
    def login_page(request: Request) -> Response:
        if not guard.enabled or guard.is_authenticated(request.cookies.get(SESSION_COOKIE)):
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(_render_login_html())

    @app.post("/login", response_model=None)
    async def login(request: Request) -> Response:
        form = await read_capped_form(request, MAX_LOGIN_BODY_BYTES)
        if form is None:
            return JSONResponse({"error": "bad_request"}, status_code=400)
        client = client_of(request)
        remaining = guard.reserve_attempt(client)
        if remaining > 0:
            page = _render_login_html(f"尝试次数过多，请 {int(remaining // 60) + 1} 分钟后再试。")
            return HTMLResponse(page, status_code=429, headers={"Retry-After": str(int(remaining) + 1)})
        if guard.check_password(str(form.get("password") or "")):
            guard.clear_failures(client)
            response = RedirectResponse("/", status_code=303)
            response.headers["Set-Cookie"] = guard.cookie_header(guard.issue_session())
            return response
        # The failure was already charged by reserve_attempt.
        return HTMLResponse(_render_login_html("密码或 PIN 不正确，请重试。"), status_code=401)

    @app.post("/logout", response_model=None)
    def logout(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            guard.revoke(token)
        response = RedirectResponse("/login", status_code=303)
        response.headers["Set-Cookie"] = f"{SESSION_COOKIE}=; Max-Age=0; Path=/"
        return response

    @app.get("/api/overview", dependencies=[Depends(require_session)])
    def overview() -> dict[str, Any]:
        current = state()
        targets = list(current.get("targets") or [])
        settings = dict(current.get("settings") or {})
        snapshot = current.get("snapshot") or {}
        counts = snapshot.get("status_counts") or {"total": len(targets), "up": 0, "down": 0, "unknown": len(targets)}
        known = int(counts.get("up", 0)) + int(counts.get("down", 0))
        availability = f"{int(counts.get('up', 0)) / known * 100:.1f}%" if known else "--"
        warn_days = max(0, int(settings.get("warranty_warn_days", 30) or 0))
        return {
            "version": APP_VERSION,
            "author": APP_AUTHOR,
            "monitoring_running": bool(current.get("monitoring_running", False)),
            "paused": bool(current.get("paused", False)),
            "paused_at": current.get("paused_at"),
            "generated_at": snapshot.get("generated_at", ""),
            "status_counts": counts,
            "availability": availability,
            "today_inspection": snapshot.get("today_inspection") or {},
            # 24h aggregates for the wall's heatmap; names are already public on /api/targets.
            "trends": snapshot.get("trends") or [],
            "hourly_history": snapshot.get("hourly_history") or {"hours": [], "buckets": []},
            "warranty_warnings": [
                {k: v for k, v in item.items() if k != "owner"}
                for item in collect_warranty_warnings(targets, warn_days=warn_days)
            ],
        }

    @app.get("/api/targets", dependencies=[Depends(require_session)])
    def targets_view() -> list[dict[str, Any]]:
        current = state()
        targets = list(current.get("targets") or [])
        rows = sanitize_lan_targets(targets, current.get("snapshot"))
        maintenance = current.get("maintenance") or {}
        for row in rows:
            row["maintenance"] = maintenance.get(row["key"])
            row["muted"] = row["maintenance"] is not None
        return annotate_rows(rows, targets, dict(current.get("settings") or {}))

    @app.get("/api/topology", dependencies=[Depends(require_session)])
    def topology() -> dict[str, Any]:
        current = state()
        settings = dict(current.get("settings") or {})
        return sanitize_lan_topology(build_topology_graph(
            list(current.get("targets") or []),
            current.get("snapshot"),
            saved_positions=current.get("topology_positions") or {},
            slow_threshold_ms=int(settings.get("slow_warning_threshold_ms", 0) or 0),
        ))

    @app.get("/api/platform-events", dependencies=[Depends(require_session)])
    def platform_events() -> dict[str, Any]:
        """What the monitor cannot check, by name. The rule keys stay here: they hold addresses. So do the
        events of the SNMP inspection: they are for this computer only, and name its plans."""
        database = state().get("database")

        def rows(**which: bool) -> list[dict[str, Any]]:
            found = database.list_platform_events(
                limit=RECENT_PLATFORM_EVENTS, without_prefix=SNMP_INSPECTION_RULES, **which) if database is not None else []
            return [{name: row[name] for name in ("title", "affected", "opened_at", "closed_at")} for row in found]

        return {"open": rows(open_only=True), "recent": rows(closed_only=True)}

    @app.get("/api/incidents", dependencies=[Depends(require_session)])
    def incidents() -> dict[str, Any]:
        current = state()
        database = current.get("database")
        targets = list(current.get("targets") or [])

        def produce() -> dict[str, Any]:
            if database is None:
                return {"days": 7, "total_incidents": 0, "overall_availability": None, "incidents": []}
            return build_ops_report_data(database, targets, days=7)

        return incidents_cache.get(produce)

    def built_index() -> Path | None:
        if static_dir is None:
            return None
        index = static_dir / "index.html"
        return index if index.is_file() else None

    @app.get("/", response_model=None)
    def index(request: Request) -> Response:
        if not guard.is_authenticated(request.cookies.get(SESSION_COOKIE)):
            return RedirectResponse("/login", status_code=303)
        nonce = secrets.token_urlsafe(16)
        index_path = built_index()
        if index_path is None:
            page = _render_dashboard_html(auth_enabled=guard.enabled, script_nonce=nonce)
            csp = content_security_policy(nonce)
        else:
            page = add_nonce_to_scripts(index_path.read_text(encoding="utf-8"), nonce)
            page = inject_mode_script(page, "readonly", nonce)
            csp = spa_content_security_policy(nonce)
        return HTMLResponse(page, headers={"Content-Security-Policy": csp})

    @app.get("/assets/{relative:path}", dependencies=[Depends(require_session)])
    def assets(relative: str) -> FileResponse:
        if static_dir is None:
            raise HTTPException(status_code=404)
        return serve_static_asset(static_dir / "assets", relative)

    return app
