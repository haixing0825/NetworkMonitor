"""The WebSocket of a terminal: ``/api/host/ssh/ws/<id>?ticket=<ws_ticket>``.

To the device goes every binary message, and every text that is no control message: ``{"type": "resize", "cols", "rows"}``
or ``{"type": "ping"}``. From it come binary messages; the only text is ``{"type": "pong"}``. Browsers let any page open a
WebSocket to anywhere, so the origin is checked here, before the ticket is.

A device may stop to read, and then writing to it waits for ever. So the page is listened to in one task and the device is written
to in another, with a queue between them: that the page has left is heard at once, and a queue that is full ends the login.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs

from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from app.session_host.errors import HostApiError
from app.session_host.ssh_bridge import LOCKED, MAX_COLS, MAX_ROWS, PATH, SshManager, SshSession, clean_size

FORBIDDEN_CODE, ENDED_CODE, LOCKED_CODE = 4403, 1000, 4423
_LONGEST_CONTROL = 256
MAX_WAITING, MAX_WAITING_BYTES = 1024, 4 * 1024 * 1024  # messages for a device that does not read


def _control(text: str) -> dict[str, Any] | None:
    if not text.startswith("{") or len(text) > _LONGEST_CONTROL:
        return None
    try:
        found = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return found if isinstance(found, dict) and found.get("type") in ("resize", "ping") else None


def _admit(scope: Scope, manager: SshManager, name: str, is_origin: Any) -> SshSession | None:
    headers, path = Headers(scope=scope), scope["path"]
    hosts, origins = headers.getlist("host"), headers.getlist("origin")
    if hosts != [name] or len(origins) != 1 or not is_origin(origins[0]) or not path.startswith(PATH):
        return None
    tickets = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("ticket", [])
    return manager.attach(path.removeprefix(PATH), tickets[0], origins[0]) if len(tickets) == 1 else None


async def serve(scope: Scope, receive: Receive, send: Send, manager: SshManager, name: str, is_origin: Any) -> None:
    """``name``: the only Host header that is ours. ``is_origin``: whether a page of this computer may have it."""
    if (await receive())["type"] != "websocket.connect":
        return
    session = _admit(scope, manager, name, is_origin)
    if session is None:
        await send({"type": "websocket.close", "code": FORBIDDEN_CODE, "reason": "forbidden"})  # before accept: an HTTP 403
        return
    loop, ended = asyncio.get_running_loop(), asyncio.Event()
    # Threads of its own: a terminal waits for hours, and must not use up those that answer the page.
    pool = ThreadPoolExecutor(2, thread_name_prefix="nm-ssh")

    def on_end() -> None:
        try:
            loop.call_soon_threadsafe(ended.set)
        except RuntimeError:  # the loop is gone, and we with it
            pass

    async def output() -> None:
        while data := await loop.run_in_executor(pool, session.read):
            await send({"type": "websocket.send", "bytes": data})

    waiting: asyncio.Queue[tuple[int, Callable[..., None], tuple[Any, ...]]] = asyncio.Queue(MAX_WAITING)
    size = 0

    def later(action: Callable[..., None], *values: Any, length: int = 0) -> None:
        nonlocal size
        if size + length > MAX_WAITING_BYTES:
            raise asyncio.QueueFull
        waiting.put_nowait((length, action, values))
        size += length

    async def written() -> None:
        nonlocal size
        while True:
            length, action, values = await waiting.get()
            await loop.run_in_executor(pool, action, session, *values)
            size -= length

    async def typed() -> None:
        """Waits for nothing but the page."""
        while (message := await receive())["type"] == "websocket.receive":
            text = message.get("text")
            control = _control(text) if text is not None else None
            if control is None:
                if data := text.encode("utf-8", "replace") if text is not None else message.get("bytes"):
                    later(manager.write, data, length=len(data))
            elif control["type"] == "ping":
                await send({"type": "websocket.send", "text": '{"type":"pong"}'})
            else:
                try:
                    cols, rows = clean_size(control.get("cols"), MAX_COLS), clean_size(control.get("rows"), MAX_ROWS)
                except HostApiError:
                    continue
                later(manager.resize, cols, rows)

    tasks: list[asyncio.Task[Any]] = []
    try:
        session.on_end = on_end
        await send({"type": "websocket.accept"})
        if session.closed:  # before ``on_end`` was there
            ended.set()
        coming, going = asyncio.create_task(output()), asyncio.create_task(typed())
        tasks = [coming, going, asyncio.create_task(written()), asyncio.create_task(ended.wait())]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        page_left = going.done() and not going.cancelled() and going.exception() is None
        if not page_left:
            if session.closed == LOCKED:
                code, reason = LOCKED_CODE, "vault locked"
            else:
                code, reason = ENDED_CODE, "session ended"
            try:
                await send({"type": "websocket.close", "code": code, "reason": reason})
            except (OSError, RuntimeError):  # it has left as well
                pass
    finally:
        session.on_end = None
        manager.end(session)
        pool.shutdown(wait=False, cancel_futures=True)
        for task in tasks:
            task.cancel()
        # Not ``gather``: if we are cancelled ourselves here, it raises a CancelledError that has lost its message, by
        # which the one who has cancelled us knows it again.
        for task in (await asyncio.wait(tasks))[0] if tasks else ():
            if not task.cancelled():
                task.exception()  # seen: what fails when a login ends is no news
