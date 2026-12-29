"""Local management service (FastAPI), bound to ``127.0.0.1`` only.

Everything under ``/api/local`` requires the local session from
:mod:`app.web.local_auth`.  Two routes instead take the ``runtime.json``
wakeup token, because their callers have no browser cookie: the second
instance asking to show the window (``show-window``) and the window
subprocess listening for focus/shutdown (``window-events``).
"""
from __future__ import annotations

import asyncio
import errno
import json
import queue
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Awaitable, Callable, Optional

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from app.core.assets import collect_warranty_warnings
from app.core.ledger_service import LedgerService
from app.core.topology import build_topology_graph
from app.utils.redaction import redact_shown
from app.utils.lock_order import TARGETS_EDIT, OrderedLock
from app.version import APP_VERSION
from app.web.local_auth import LocalAuthManager
from app.web.readonly_app import (
    SECURITY_HEADERS,
    add_nonce_to_scripts,
    inject_mode_script,
    serve_static_asset,
)
from app.web.routers.launcher import build_launcher_router
from app.web.routers.ledger import add_error_handlers, build_ledger_router
from app.web.routers.maintenance import build_maintenance_router
from app.web.routers.settings_system import build_settings_system_router
from app.web.routers.targets import build_targets_router
from app.web.routers.tools_data import build_tools_data_router
from app.web.routers.platform_health import build_platform_health_router
from app.web.routers.snmp_inspections import build_snmp_inspections_router
from app.web.diag_stream import LiveDiagManager
from app.web.security_shared import content_security_policy, mask_settings_secrets, spa_content_security_policy

WAKEUP_HEADER = "X-NM-Wakeup-Token"
SSE_POLL_SECONDS = 0.1
SSE_HEARTBEAT_SECONDS = 15.0
SSE_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
# Runtime message type -> SSE event name for the browser.
_BROWSER_EVENT_NAMES = {"show_window": "focus_window", "exit": "shutdown"}

JsonBody = Annotated[dict[str, Any], Body()]
OptionalJsonBody = Annotated[Optional[dict[str, Any]], Body()]

def inject_startup_view(index_html: str, startup_view: str, nonce: str) -> str:
    """Tell the SPA where "/" opens: the dark wall or the workbench (``startup_view`` setting)."""
    route = "noc" if startup_view == "wall" else "targets"
    script = f'<script nonce="{nonce}">window.__NM_STARTUP__="{route}";</script>'
    if "</head>" in index_html:
        return index_html.replace("</head>", script + "</head>", 1)
    return script + index_html


def format_sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def runtime_event_stream(
    runtime: Any,
    is_disconnected: Callable[[], Awaitable[bool]],
    *,
    heartbeat_seconds: float = SSE_HEARTBEAT_SECONDS,
) -> AsyncIterator[str]:
    """Browser SSE: runtime broadcasts as named events, plus heartbeats."""
    sub_id, messages = runtime.subscribe_events()
    try:
        yield "retry: 5000\n\n"
        last_sent = time.monotonic()
        while True:
            if await is_disconnected():
                return
            try:
                message = messages.get_nowait()
            except queue.Empty:
                if time.monotonic() - last_sent >= heartbeat_seconds:
                    yield format_sse("heartbeat", {"ts": time.time()})
                    last_sent = time.monotonic()
                await asyncio.sleep(SSE_POLL_SECONDS)
                continue
            kind = str(message.get("type") or "message")
            yield format_sse(_BROWSER_EVENT_NAMES.get(kind, kind), message)
            last_sent = time.monotonic()
    finally:
        runtime.unsubscribe_events(sub_id)


class WindowEventHub:
    """Fan-out of ``focus_window`` / ``shutdown_window`` to window subprocesses.

    ``broadcast`` is called from worker and tray threads, so each listener gets
    a thread-safe ``queue.Queue`` that its async stream polls.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listeners: list[queue.Queue[str]] = []

    def has_listeners(self) -> bool:
        with self._lock:
            return bool(self._listeners)

    def broadcast(self, signal: str) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            listener.put(signal)

    async def stream(
        self,
        *,
        heartbeat_seconds: float = SSE_HEARTBEAT_SECONDS,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> AsyncIterator[str]:
        listener: queue.Queue[str] = queue.Queue()
        with self._lock:
            self._listeners.append(listener)
        try:
            last_sent = time.monotonic()
            while True:
                if is_disconnected is not None and await is_disconnected():
                    return
                try:
                    signal = listener.get_nowait()
                except queue.Empty:
                    if time.monotonic() - last_sent >= heartbeat_seconds:
                        yield ": heartbeat\n\n"
                        last_sent = time.monotonic()
                    await asyncio.sleep(SSE_POLL_SECONDS)
                    continue
                yield format_sse(signal, {})
                last_sent = time.monotonic()
                if signal == "shutdown_window":
                    return
        finally:
            with self._lock:
                self._listeners.remove(listener)


def _disk_full(_request: Request, error: Exception) -> Response:
    if getattr(error, "errno", None) == errno.ENOSPC or getattr(error, "winerror", None) == 112 or "disk is full" in str(error):
        return JSONResponse({"detail": "磁盘已满，没有保存。请清理磁盘后重试。"}, status_code=507)
    raise error


def create_local_app(
    runtime: Any,
    auth: LocalAuthManager,
    *,
    on_show_window: Callable[[], None],
    static_dir: Path | None = None,
    diag: LiveDiagManager | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_exception_handler(OSError, _disk_full)
    app.add_exception_handler(sqlite3.OperationalError, _disk_full)
    hub = WindowEventHub()
    diag = diag if diag is not None else LiveDiagManager()
    app.state.diag = diag
    # One lock for every route that rewrites the target list.
    ledger = getattr(runtime, "ledger", None)
    ledger = ledger if isinstance(ledger, LedgerService) else None
    targets_edit_lock = ledger.targets_edit_lock if ledger is not None else OrderedLock(TARGETS_EDIT)
    add_error_handlers(app)
    app.state.session_host_url = None  # what the page that was last loaded may reach
    app.state.runtime = runtime
    app.state.auth = auth
    app.state.window_events = hub
    app.state.lan_status = None  # set by DualWebServerManager

    def request_show_window() -> None:
        """Focus the running window, or ask the daemon to open one."""
        if hub.has_listeners():
            hub.broadcast("focus_window")
        else:
            on_show_window()

    app.state.request_show_window = request_show_window

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Any]) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        response.headers.setdefault("Content-Security-Policy", content_security_policy())
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    auth.mount_bootstrap_routes(app)

    def require_wakeup_token(request: Request) -> None:
        auth.require_loopback(request)
        if not auth.verify_wakeup_token(request.headers.get(WAKEUP_HEADER, "")):
            raise HTTPException(status_code=403, detail="forbidden")

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": APP_VERSION}

    @app.post("/api/local/show-window", dependencies=[Depends(require_wakeup_token)])
    def show_window() -> dict[str, bool]:
        request_show_window()
        return {"ok": True}

    @app.get("/api/local/window-events", dependencies=[Depends(require_wakeup_token)])
    async def window_events(request: Request) -> StreamingResponse:
        return StreamingResponse(
            hub.stream(is_disconnected=request.is_disconnected),
            media_type="text/event-stream", headers=SSE_HEADERS,
        )

    local = APIRouter(prefix="/api/local", dependencies=[Depends(auth.verify_request)])
    targets_router = build_targets_router(runtime, targets_edit_lock)

    @local.get("/bootstrap-state")
    def bootstrap_state() -> dict[str, Any]:
        snap = runtime.get_state_snapshot()
        targets = snap["targets"]
        settings = snap["settings"]
        dashboard = runtime.database.get_dashboard_snapshot(targets)
        counts = dashboard.get("status_counts") or {}
        known = int(counts.get("up", 0)) + int(counts.get("down", 0))
        overview = {k: v for k, v in dashboard.items() if k != "targets"}
        for part in ("exceptions", "trends"):
            overview[part] = [redact_shown(row) for row in overview.get(part) or []]
        overview["availability"] = round(int(counts.get("up", 0)) / known * 100, 1) if known else None
        warn_days = max(0, int(settings.get("warranty_warn_days", 30) or 0))
        return {
            "version": APP_VERSION,
            "monitoring_running": snap["monitoring_running"],
            "paused": snap["paused"],
            "paused_at": snap["paused_at"],
            "active_alerts": snap["active_alerts"],
            "inspection_state": snap["inspection_state"],
            "storage_errors": snap["storage_errors"],
            "settings": mask_settings_secrets(settings),
            "targets": targets_router.rows_with_live(targets),
            "topology_positions": snap["topology_positions"],
            "overview": overview,
            "warranty_warnings": collect_warranty_warnings(targets, warn_days=warn_days),
        }

    @local.get("/topology")
    def topology() -> dict[str, Any]:
        # Same graph as the LAN /api/topology, without stripping contact details.
        snap = runtime.get_state_snapshot()
        targets = snap["targets"]
        return build_topology_graph(
            targets, runtime.database.get_dashboard_snapshot(targets),
            saved_positions=snap["topology_positions"],
            slow_threshold_ms=int(snap["settings"].get("slow_warning_threshold_ms", 0) or 0),
        )

    @local.get("/events")
    async def events(request: Request) -> StreamingResponse:
        return StreamingResponse(
            runtime_event_stream(runtime, request.is_disconnected),
            media_type="text/event-stream", headers=SSE_HEADERS,
        )

    def monitor_state() -> dict[str, Any]:
        snap = runtime.get_state_snapshot()
        return {"monitoring_running": snap["monitoring_running"], "paused": snap["paused"], "paused_at": snap["paused_at"]}

    @local.post("/monitor/pause")
    def pause() -> dict[str, Any]:
        runtime.pause_monitoring()
        return monitor_state()

    @local.post("/monitor/resume")
    def resume() -> dict[str, Any]:
        runtime.resume_monitoring()
        return monitor_state()

    @local.post("/monitor/check-now")
    def check_now() -> dict[str, Any]:
        return {"queued": runtime.check_all_now()}

    @local.post("/monitor/inspect-websites")
    def inspect_websites(body: OptionalJsonBody = None) -> dict[str, Any]:
        body = body or {}
        return {"queued": runtime.start_website_inspection(retry_only=bool(body.get("retry_only", False)))}

    app.include_router(local)
    app.include_router(targets_router, prefix="/api/local", dependencies=[Depends(auth.verify_request)])
    for extra_router in (
        build_settings_system_router(runtime, targets_edit_lock),
        build_maintenance_router(runtime, targets_edit_lock),
        build_tools_data_router(runtime, diag, targets_edit_lock),
        build_platform_health_router(runtime),
        build_snmp_inspections_router(runtime, targets_edit_lock),
        build_ledger_router(runtime, app),
        build_launcher_router(runtime),
    ):
        app.include_router(extra_router, prefix="/api/local", dependencies=[Depends(auth.verify_request)])

    # The page itself needs no session (spec §5.4): a reload must always load
    # it; only /api/local/* data and actions do.  Peer and Host still checked.
    @app.get("/", response_model=None, dependencies=[Depends(auth.require_loopback)])
    def index() -> Response:
        index_path = static_dir / "index.html" if static_dir is not None else None
        if index_path is None or not index_path.is_file():
            return HTMLResponse("<!DOCTYPE html><p>界面资源缺失，请重新安装 NetworkMonitor。</p>", status_code=503)
        nonce = secrets.token_urlsafe(16)
        page = inject_mode_script(add_nonce_to_scripts(index_path.read_text(encoding="utf-8"), nonce), "local", nonce)
        page = inject_startup_view(page, str(runtime.get_state_snapshot()["settings"].get("startup_view", "")), nonce)
        host = ledger.host.discover() if ledger is not None else None
        app.state.session_host_url = host.url if host is not None else None
        return HTMLResponse(page, headers={"Content-Security-Policy": spa_content_security_policy(nonce, app.state.session_host_url)})

    @app.get("/assets/{relative:path}", dependencies=[Depends(auth.require_loopback)])
    def assets(relative: str) -> Response:
        if static_dir is None:
            raise HTTPException(status_code=404)
        return serve_static_asset(static_dir / "assets", relative)

    return app
