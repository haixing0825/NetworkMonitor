"""The host's HTTP side: ``/api/host/*`` for the page of this computer, ``/internal/v1/*`` for the daemon.

Written by hand on Starlette: a framework that checks bodies by itself repeats the wrong ones in its answers, and
here they hold passwords. For the same reason a fault is logged without its text.
"""
from __future__ import annotations

import json
import logging
import re
import traceback
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.session_host_protocol import INTERNAL_PREFIX, UsedNonces, verify_request, verify_ticket
from app.session_host import backup_file, browser_contract, ssh_ws, table_reader
from app.session_host.errors import HostApiError, invalid
from app.session_host.host import SessionHost
from app.session_host.vault import SLOTS

Row = dict[str, Any]
PREFIX = "/api/host"
SESSION_HEADER, FILE_HEADER, BACKUP_HEADER = "X-NM-Host-Session", "X-File-Name", "X-NM-Backup-Password"
MAX_JSON_BYTES, MAX_MAPPING_BYTES, MAX_INTERNAL_BYTES = 64 * 1024, 1024 * 1024, 4 * 1024 * 1024
_ORIGIN = re.compile(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[1-9][0-9]{0,4}", re.ASCII)
CORS = {"Access-Control-Allow-Headers": f"Content-Type, Accept, {SESSION_HEADER}, {FILE_HEADER}, {BACKUP_HEADER}",
        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS", "Access-Control-Expose-Headers": "Retry-After, Content-Disposition",
        "Access-Control-Max-Age": "600"}
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
logger = logging.getLogger("network_monitor.session_host")


async def read_body(request: Request, limit: int, too_large: Callable[[], HostApiError]) -> bytes:
    """In memory, and no further than ``limit``."""
    if (length := request.headers.get("content-length", "")).isdigit() and int(length) > limit:
        raise too_large()
    parts, size = [], 0
    async for part in request.stream():
        size += len(part)
        if size > limit:
            raise too_large()
        parts.append(part)
    return b"".join(parts)


def _body_too_large() -> HostApiError:
    return HostApiError(413, "BODY_TOO_LARGE", "请求内容过大。")


async def read_json(request: Request, limit: int = MAX_JSON_BYTES) -> Row:
    raw = await read_body(request, limit, _body_too_large)
    try:
        body = json.loads(raw)
        json.dumps(body, ensure_ascii=False).encode()  # half a character ("\ud800") cannot be stored
    except (ValueError, RecursionError):
        raise invalid("请求格式不正确。") from None
    if not isinstance(body, dict):
        raise invalid("请求格式不正确。")
    return body


class HostApp:
    def __init__(self, host: SessionHost, secret: str, port: int) -> None:
        self._host, self._secret, self._name = host, secret, f"127.0.0.1:{port}"
        self._tickets, self._nonces = UsedNonces(), UsedNonces()
        vault, imports, ssh = host.vault, host.imports, host.ssh
        one_ssh = r"/ssh/sessions/([^/]+)"
        one_set, one_slot = r"/vault/sets/([^/]+)", r"/vault/sets/([^/]+)/slots/([^/]+)"
        # Method, path, and what is done with the body and the parts of the path.
        self._routes: list[tuple[str, re.Pattern[str], Callable[..., Any]]] = [(method, re.compile(path), action) for method, path, action in (
            ("GET", "/vault/status", lambda _body: vault.status()),
            ("POST", "/vault/init", lambda body: vault.init(body.get("master_password"))),
            ("POST", "/vault/unlock", lambda body: vault.unlock(body.get("master_password"))),
            ("POST", "/vault/lock", lambda _body: (vault.lock(), vault.status())[1]),
            ("POST", "/vault/master-password", lambda body: (vault.change_master(body.get("current_password"), body.get("new_password")), {"ok": True})[1]),
            ("PATCH", "/vault/settings", lambda body: vault.set_dpapi(body.get("dpapi_enabled"), body.get("master_password"))),
            ("GET", "/vault/expiring", lambda _body: vault.expiring()),
            ("DELETE", one_set, lambda _body, set_id: (vault.delete_set(set_id), {"deleted": True})[1]),
            ("GET", one_set + "/history", lambda _body, set_id: vault.history(set_id)),
            ("POST", one_set + "/login-result", lambda body, set_id: vault.login_result(set_id, body.get("slot"), body.get("success", True))),
            ("POST", one_set + "/rotation", lambda body, set_id: vault.rotate(set_id, body)),
            ("PUT", one_slot, lambda body, set_id, slot: vault.put_slot(set_id, slot, body)),
            ("POST", one_slot + "/copy", lambda _body, set_id, slot: host.copy(set_id, slot)),
            ("POST", one_slot + "/reveal", lambda body, set_id, slot: vault.reveal(set_id, slot, body.get("master_password"))),
            ("POST", "/vault/clipboard/clear", lambda _body: host.clear_clipboard()),
            ("POST", "/vault/restore/commit", lambda body: host.commit_restore(body.get("restore_token"), body.get("mode", "merge"))),
            ("POST", "/certs/pins", host.pin_certificate),
            ("DELETE", "/certs/pins/([^/]+)", lambda _body, host_port: host.unpin_certificate(host_port)),
            ("GET", "/ssh/sessions", lambda _body: ssh.list()),
            ("DELETE", one_ssh, lambda _body, session_id: ssh.close(session_id)),
            ("POST", one_ssh + "/trust-host-key", lambda body, session_id: ssh.trust_host_key(session_id, body)),
            *browser_contract.routes(lambda: host.browser, host.browser_services),
            ("PUT", "/imports/([^/]+)/mapping", lambda body, import_id: imports.update(import_id, body.get("sheet"), body.get("mapping"))),
            ("DELETE", "/imports/([^/]+)", lambda _body, import_id: (imports.delete(import_id), {"deleted": True})[1]),
        )]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            return await ssh_ws.serve(scope, receive, send, self._host.ssh, self._name, _ORIGIN.fullmatch)
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            response = await self._answer(request)
        except ClientDisconnect:
            return
        for name, value in HEADERS.items():
            response.headers[name] = value
        await response(scope, receive, send)

    async def _answer(self, request: Request) -> Response:
        path, origin = request.url.path, request.headers.get("origin", "")
        # Another name that leads here (DNS rebinding) is not ours.
        if len(request.headers.getlist("host")) != 1 or request.headers["host"] != self._name:
            return self._refused(HostApiError(403, "FORBIDDEN", "请求来源不被允许。"))
        if path.startswith(INTERNAL_PREFIX):
            return await self._guarded(lambda: self._internal(request, path.removeprefix(INTERNAL_PREFIX)), plain=True)
        if not path.startswith(PREFIX + "/") or not _ORIGIN.fullmatch(origin):
            return self._refused(HostApiError(403, "FORBIDDEN", "请求来源不被允许。"))
        if request.method == "OPTIONS":
            response = Response(status_code=204)
        else:
            response = await self._guarded(lambda: self._page(request, path.removeprefix(PREFIX), origin))
        response.headers.update({**CORS, "Access-Control-Allow-Origin": origin, "Vary": "Origin"})
        return response

    @staticmethod
    def _refused(error: HostApiError, *, plain: bool = False) -> Response:
        wait = error.extra.get("retry_after_seconds")
        return JSONResponse({"code": error.code} if plain else error.body(), error.status, {"Retry-After": str(wait)} if wait else None)

    async def _guarded(self, answer: Callable[[], Any], *, plain: bool = False) -> Response:
        try:
            return await answer()
        except HostApiError as error:
            return self._refused(error, plain=plain)
        except ClientDisconnect:
            raise
        except Exception as error:
            # Its text, and that of its causes, may quote an input.
            logger.error("登录会话组件内部错误（%s）\n%s", type(error).__name__, "".join(traceback.format_tb(error.__traceback__)))
            return self._refused(HostApiError(500, "INTERNAL_ERROR", "登录会话组件内部错误，请重试；详情见日志。监控不受影响。"), plain=plain)

    # ---- the daemon
    async def _internal(self, request: Request, action: str) -> Response:
        forbidden = HostApiError(403, "FORBIDDEN", "")
        if request.method != "POST" or "origin" in request.headers:  # no browser calls this
            raise forbidden
        raw = await read_body(request, MAX_INTERNAL_BYTES, _body_too_large)
        try:
            verify_request(self._secret, action, raw, request.headers, self._nonces)
        except ValueError:
            raise forbidden from None
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise invalid("请求格式不正确。")
        return JSONResponse(await run_in_threadpool(self._host.internal, action, body))

    # ---- the page
    async def _page(self, request: Request, path: str, origin: str) -> Response:
        method = request.method
        if (method, path) == ("POST", "/auth/exchange"):
            return JSONResponse(self._exchange((await read_json(request)).get("ticket"), origin))
        if not self._host.is_session(request.headers.get(SESSION_HEADER, ""), origin):
            raise HostApiError(401, "SESSION_REQUIRED", "会话已失效，请重试。")
        if (method, path) == ("GET", "/vault/sets"):
            return JSONResponse(await run_in_threadpool(self._host.vault.list_sets, request.query_params.get("asset_id")))
        if (method, path) == ("POST", "/vault/backup"):
            body = await read_json(request)
            raw = await run_in_threadpool(self._host.vault.export, body.get("backup_password"), body.get("master_password"))
            return Response(raw, media_type="application/octet-stream", headers={"Content-Disposition": 'attachment; filename="netmonitor-vault.nmvault"'})
        if (method, path) == ("POST", "/vault/restore/inspect"):
            raw = await read_body(request, backup_file.MAX_BYTES, _body_too_large)
            return JSONResponse(await run_in_threadpool(self._host.inspect_restore, raw, request.headers.get(BACKUP_HEADER, "")))
        if (method, path) == ("POST", "/imports"):
            raw = await read_body(request, table_reader.MAX_FILE_BYTES, table_reader.file_too_large)
            name = re.split(r"[\\/]", re.sub(r"[\x00-\x1f\x7f]", "", unquote(request.headers.get(FILE_HEADER, ""), errors="replace")))[-1][-255:]
            return JSONResponse(await run_in_threadpool(self._host.imports.upload, raw, name))
        if (method, path) == ("GET", "/certs/pins"):
            return JSONResponse({"items": await run_in_threadpool(self._host.trust.pins, request.query_params.get("host_port"))})
        if (method, path) == ("POST", "/ssh/sessions"):
            return JSONResponse(await run_in_threadpool(self._host.ssh.open, await read_json(request), origin))
        for wanted, pattern, action in self._routes:
            if wanted == method and (found := pattern.fullmatch(path)):
                if "/slots/" in path and found[2] not in SLOTS:
                    break
                body = await read_json(request, MAX_MAPPING_BYTES if path.endswith("/mapping") else MAX_JSON_BYTES) if method in ("POST", "PUT", "PATCH") else {}
                return JSONResponse(await run_in_threadpool(action, body, *found.groups()))
        raise HostApiError(404, "NOT_FOUND", "登录会话组件没有这个功能，请确认各组件版本一致。")

    def _exchange(self, ticket: Any, origin: str) -> Row:
        try:
            verify_ticket(self._secret, str(ticket or ""), origin, self._tickets)
        except (ValueError, KeyError, TypeError):
            raise HostApiError(403, "TICKET_INVALID", "会话票据无效或已过期，请刷新页面后重试。") from None
        return self._host.open_session(origin)


def create_host_app(host: SessionHost, secret: str, port: int) -> ASGIApp:
    return HostApp(host, secret, port)
