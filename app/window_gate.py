"""Window gate self-test (plan Task 10 / spec §8 phase 3 gate).

Runs the real daemon-side pieces -- DualWebServerManager, LocalAuthManager,
WindowSupervisor -- against a tiny self-check page instead of the full UI, and
proves on the target machine that:

1. the window (pywebview, or the ``--app=`` browser fallback) opens
   ``bootstrap.html`` and the 200 same-origin hop lands on ``/`` with the
   ``SameSite=Strict`` session cookie, with the port-scoped session token in
   ``sessionStorage``;
2. a write carrying ``X-NM-Requested-With: 1`` succeeds and one without it is
   refused by the CSRF guard;
3. the session survives ``location.reload()`` (F5);
4. on a frozen Linux build the browser is started with the cleaned
   ``LD_LIBRARY_PATH`` (otherwise it would crash and the gate would time out).

Prints ``WINDOW_GATE_OK`` and returns 0, or ``WINDOW_GATE_FAIL`` and returns 1.
Run: ``python scripts/verify_window_gate.py [--browser]`` or, frozen,
``NetworkMonitor --window-gate [--browser]``.
"""
from __future__ import annotations

import logging
import queue
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

from fastapi import Body, Depends

from app.desktop_shell import WindowSupervisor, remove_runtime_discovery, write_runtime_discovery

GATE_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>网哨窗口门禁自检</title></head>
<body style="font:14px system-ui;padding:24px"><h3>网哨窗口门禁自检</h3><pre id="log"></pre>
<script>
(async () => {
  const log = (m) => { document.getElementById("log").textContent += m + "\\n"; };
  // The bootstrap page stored the port-scoped session token; it must survive F5 too.
  const session = {"X-NM-Session": sessionStorage.getItem("nm_session") || ""};
  const write = (path, body, withHeader) => fetch(path, {
    method: "POST", credentials: "same-origin",
    headers: Object.assign({"Content-Type": "application/json"}, session, withHeader ? {"X-NM-Requested-With": "1"} : {}),
    body: JSON.stringify(body),
  });
  const report = (stage, ok, detail) => write("/api/local/gate/result",
    {stage: stage, ok: ok, detail: detail, ua: navigator.userAgent}, true);
  try {
    const state = await fetch("/api/local/bootstrap-state", {credentials: "same-origin", headers: session});
    if (!state.ok) throw new Error("bootstrap-state HTTP " + state.status);
    if (!(await state.json()).version) throw new Error("bootstrap-state has no version");
    log("会话 Cookie 与会话令牌有效");
    const refused = await write("/api/local/gate/probe", {}, false);
    if (refused.status !== 403) throw new Error("write without header got HTTP " + refused.status);
    const allowed = await write("/api/local/gate/probe", {}, true);
    if (!allowed.ok) throw new Error("write with header got HTTP " + allowed.status);
    log("写请求防护正常");
    if (!sessionStorage.getItem("nm_gate_reloaded")) {
      sessionStorage.setItem("nm_gate_reloaded", "1");
      await report("first_load", true, "");
      log("模拟 F5 刷新…");
      location.reload();
      return;
    }
    await report("after_reload", true, "");
    log("WINDOW_GATE_OK");
  } catch (error) {
    log("失败：" + error);
    try { await report("error", false, String(error)); } catch (ignored) {}
  }
})();
</script></body></html>
"""


def _gate_runtime(root: Path) -> Any:
    from app.core.runtime import MonitorRuntime
    from app.utils.config import DEFAULT_SETTINGS, ConfigManager
    from app.utils.database import MonitorDatabase

    config = ConfigManager(root)
    config.ensure_files()
    noop = lambda *_args, **_kwargs: None  # noqa: E731
    monitor = SimpleNamespace(
        is_running=False, is_paused=False, paused_at=None, last_inspection_run_id=None,
        update_targets=noop, pause=noop, resume=noop, check_now=lambda: 0,
    )
    return MonitorRuntime(
        config=config, database=MonitorDatabase(root / "data" / "monitor.db"), monitor=monitor,
        alert_engine=SimpleNamespace(settings={}), notifier=SimpleNamespace(update_settings=noop),
        event_queue=queue.Queue(), logger=logging.getLogger("network_monitor.gate"),
        targets=[], settings=dict(DEFAULT_SETTINGS),
    )


def run_window_gate(*, browser_mode: bool = False, timeout: float = 120.0) -> int:
    from app.web.servers import DualWebServerManager

    logger = logging.getLogger("network_monitor.gate")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    with tempfile.TemporaryDirectory(prefix="nm-gate-") as tmp:
        root = Path(tmp)
        static_dir = root / "static"
        static_dir.mkdir()
        (static_dir / "index.html").write_text(GATE_PAGE, encoding="utf-8")
        runtime_dir = root / "runtime"
        runtime_dir.mkdir(mode=0o700)
        done = threading.Event()
        outcome: dict[str, Any] = {"ok": False, "detail": "timeout"}
        supervisor_box: list[WindowSupervisor] = []
        manager = DualWebServerManager(
            _gate_runtime(root), on_show_window=lambda: supervisor_box[0].open_or_focus(),
            logger=logger, static_dir=static_dir,
        )
        port = manager.start_local()
        auth, app = manager.auth, manager.local_app
        assert auth is not None and app is not None
        write_runtime_discovery(runtime_dir, port, auth.wakeup_token)

        def gate_result(body: Annotated[dict[str, Any], Body()]) -> dict[str, bool]:
            stage, ok = str(body.get("stage")), bool(body.get("ok"))
            logger.info("WINDOW_GATE stage=%s ok=%s detail=%s ua=%s", stage, ok, body.get("detail", ""), body.get("ua", ""))
            if not ok or stage == "after_reload":
                outcome.update(ok=ok and stage == "after_reload", detail=str(body.get("detail") or stage))
                done.set()
            return {"ok": True}

        guard = [Depends(auth.verify_request)]
        app.add_api_route("/api/local/gate/result", gate_result, methods=["POST"], dependencies=guard)
        app.add_api_route("/api/local/gate/probe", lambda: {"ok": True}, methods=["POST"], dependencies=guard)
        supervisor = WindowSupervisor(
            runtime_dir, lambda: auth.issue_bootstrap_file(runtime_dir),
            lambda: app.state.window_events.broadcast("focus_window"), logger, browser_mode=browser_mode,
        )
        supervisor_box.append(supervisor)
        try:
            supervisor.open_or_focus()
            done.wait(timeout)
        finally:
            manager.stop_all()
            supervisor.shutdown()
            remove_runtime_discovery(runtime_dir)
    if outcome["ok"]:
        print("WINDOW_GATE_OK", flush=True)
        return 0
    print(f"WINDOW_GATE_FAIL {outcome['detail']}", flush=True)
    return 1
