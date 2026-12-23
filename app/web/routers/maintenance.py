"""Maintenance windows of the local service: list, add, change, delete (V4.2 R3.1).

They live in the settings, but only these routes, muting a target and an import change them:
the settings page sends a whole draft back, which may be older than the newest window.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException

from app.core.maintenance import (
    Calendar, Window, WindowError, grace_seconds, parse_window, parse_windows, target_ref, to_utc_text, window_to_dict,
)

JsonBody = Annotated[dict[str, Any], Body()]
MAX_WINDOWS = 200
# Windows that are over stay in the list this long; a quick mute goes with the next change.
KEEP_ENDED = timedelta(days=30)


def stored_windows(settings: dict[str, Any], now: datetime | None = None) -> list[Window]:
    """The usable windows, without those that were over long ago."""
    now = now or datetime.now(timezone.utc)
    windows, _problems = parse_windows(settings.get("maintenance_windows"))
    return [window for window in windows
            if window.last_end is None or window.last_end > (now if window.quick else now - KEEP_ENDED)]


def with_windows(settings: dict[str, Any], windows: list[Window]) -> dict[str, Any]:
    return {**settings, "maintenance_windows": [window_to_dict(window) for window in windows]}


def moved_windows(settings: dict[str, Any], old_ref: str, new_ref: str | None) -> dict[str, Any] | None:
    """The settings after a target got another name, address or type (None: was deleted), if that
    changes its windows."""
    windows = stored_windows(settings)
    if not any(window.scope == "target" and window.ref == old_ref for window in windows):
        return None
    return with_windows(settings, [
        window.with_ref(new_ref) if window.scope == "target" and window.ref == old_ref and new_ref is not None else window
        for window in windows if new_ref is not None or window.scope != "target" or window.ref != old_ref])


def build_maintenance_router(runtime: Any, edit_lock: threading.Lock) -> APIRouter:
    router = APIRouter()

    def view(window: Window, targets: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
        calendar = Calendar([window])
        matched = [target for target in targets if window.covers(target)]
        next_start = calendar.next_start(window, now)
        return {
            **window_to_dict(window), "matched": len(matched),
            "ref_label": window.ref.split("|")[0] if window.scope == "target" and not matched
            else str(matched[0].get("name", "")) if window.scope == "target" else window.ref,
            "active": calendar.is_running(window, now),
            "next_start": to_utc_text(next_start) if next_start is not None else None,
        }

    def answer(windows: list[Window]) -> dict[str, Any]:
        state, now = runtime.get_state_snapshot(), datetime.now(timezone.utc)
        return {
            "windows": [view(window, state["targets"], now) for window in windows],
            "problems": parse_windows(state["settings"].get("maintenance_windows"))[1],
            "grace_seconds": grace_seconds(state["settings"].get("maintenance_grace_seconds")),
        }

    def checked(body: dict[str, Any], ident: str, state: dict[str, Any]) -> Window:
        try:
            window = parse_window({**body, "id": ident, "quick": False})
        except WindowError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        if window.last_end is not None and window.last_end <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="这个维护窗口已经结束，请检查结束时间。")
        if window.scope == "target" and not any(target_ref(target) == window.ref for target in state["targets"]):
            raise HTTPException(status_code=400, detail="监控目标不存在或已被删除。")
        return window

    @router.get("/maintenance-windows")
    def list_windows() -> dict[str, Any]:
        return answer(stored_windows(runtime.get_state_snapshot()["settings"]))

    @router.post("/maintenance-windows")
    def add_window(body: JsonBody) -> dict[str, Any]:
        with edit_lock:
            state = runtime.get_state_snapshot()
            windows = [*stored_windows(state["settings"]), checked(body, uuid.uuid4().hex[:16], state)]
            if sum(not window.quick for window in windows) > MAX_WINDOWS:
                raise HTTPException(status_code=400, detail=f"最多保存 {MAX_WINDOWS} 个维护窗口，请先删除不用的。")
            runtime.update_settings(with_windows(state["settings"], windows))
        return answer(windows)

    @router.put("/maintenance-windows/{ident}")
    def change_window(ident: str, body: JsonBody) -> dict[str, Any]:
        with edit_lock:
            state = runtime.get_state_snapshot()
            windows = stored_windows(state["settings"])
            if not any(window.id == ident for window in windows):
                raise HTTPException(status_code=404, detail="维护窗口不存在或已被删除。")
            changed = checked(body, ident, state)
            windows = [changed if window.id == ident else window for window in windows]
            runtime.update_settings(with_windows(state["settings"], windows))
        return answer(windows)

    @router.delete("/maintenance-windows/{ident}")
    def delete_window(ident: str) -> dict[str, Any]:
        with edit_lock:
            state = runtime.get_state_snapshot()
            before = stored_windows(state["settings"])
            windows = [window for window in before if window.id != ident]
            if len(windows) == len(before):
                raise HTTPException(status_code=404, detail="维护窗口不存在或已被删除。")
            runtime.update_settings(with_windows(state["settings"], windows))
        return answer(windows)

    return router
