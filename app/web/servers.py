"""The two uvicorn servers of the daemon (spec §5.3).

* Local management service: ``127.0.0.1`` on an ephemeral port, runs for the
  daemon's lifetime.  The socket is bound *before* the app is built so the
  auth layer knows the exact ``Host``/``Origin`` to require.
* LAN read-only service: optional, separate app object and route table, and
  hot-restarted whenever its host/port/password/enabled settings change.

Each server runs ``uvicorn.Server.run`` on its own daemon thread (uvicorn only
installs signal handlers on the main thread, so these never steal Ctrl+C).
"""
from __future__ import annotations

import logging
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import uvicorn
from fastapi import FastAPI

from app.core.desktop_alert import as_bool
from app.core.web_server import exposed_without_password_message, is_loopback_host
from app.web.local_app import create_local_app
from app.web.local_auth import LocalAuthManager
from app.web.readonly_app import create_readonly_app

START_TIMEOUT_SECONDS = 10.0
STOP_TIMEOUT_SECONDS = 5.0


def bind_listening_socket(host: str, port: int) -> socket.socket:
    """Bind and listen, refusing to share the port with another process."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            # Without this another program could bind the same port on Windows.
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", 0), 1)
        else:
            # Lets a hot restart rebind while old connections sit in TIME_WAIT.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.set_inheritable(False)
    except OSError:
        sock.close()
        raise
    return sock


class _ThreadedServer:
    def __init__(self, app: FastAPI, sock: socket.socket, name: str) -> None:
        self.sock = sock
        self.port = int(sock.getsockname()[1])
        config = uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", timeout_graceful_shutdown=2)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, name=name, daemon=True)

    def start(self) -> bool:
        self.thread.start()
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while not self.server.started and self.thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        return bool(self.server.started)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(STOP_TIMEOUT_SECONDS)
        try:
            self.sock.close()
        except OSError:
            pass


class DualWebServerManager:
    def __init__(
        self,
        runtime: Any,
        *,
        on_show_window: Callable[[], None],
        logger: logging.Logger,
        static_dir: Path | None = None,
    ) -> None:
        self.runtime = runtime
        self._on_show_window = on_show_window
        self._logger = logger
        self._static_dir = static_dir
        self._lock = threading.Lock()
        self.auth: LocalAuthManager | None = None
        self.local_app: FastAPI | None = None
        self._local_server: _ThreadedServer | None = None
        self._lan_server: _ThreadedServer | None = None
        self._lan_signature: tuple[Any, ...] | None = None
        self._lan_error = ""

    @property
    def local_port(self) -> int | None:
        return self._local_server.port if self._local_server else None

    def start_local(self) -> int:
        if self._local_server is not None:
            return self._local_server.port
        sock = bind_listening_socket("127.0.0.1", 0)
        port = int(sock.getsockname()[1])
        self.auth = LocalAuthManager(expected_port=port)
        self.local_app = create_local_app(
            self.runtime, self.auth, on_show_window=self._on_show_window, static_dir=self._static_dir,
        )
        self.local_app.state.lan_status = self.lan_status
        server = _ThreadedServer(self.local_app, sock, "nm-local-http")
        if not server.start():
            server.stop()
            raise RuntimeError("本机管理服务启动失败")
        self._local_server = server
        self._logger.info("本机管理服务已启动：127.0.0.1:%s", port)
        return port

    def lan_status(self) -> dict[str, Any]:
        with self._lock:
            server = self._lan_server
            return {
                "running": server is not None,
                "port": server.port if server else None,
                "error": self._lan_error,
            }

    def apply_lan_settings(self, settings: dict[str, Any]) -> tuple[bool, str]:
        """Start, restart or stop the LAN read-only server to match ``settings``."""
        enabled = as_bool(settings.get("web_dashboard_enabled", False))
        host = str(settings.get("web_dashboard_host") or "127.0.0.1").strip() or "127.0.0.1"
        try:
            port = int(settings.get("web_dashboard_port", 8765) or 8765)
        except (TypeError, ValueError):
            port = 8765
        password = str(settings.get("web_dashboard_password") or "").strip()
        signature = (enabled, host, port, password)
        with self._lock:
            if signature == self._lan_signature and (self._lan_server is not None or not enabled):
                return True, "局域网只读大屏设置未变化。"
            self._stop_lan_locked()
            self._lan_signature = signature
            if not enabled:
                self._lan_error = ""
                return True, "局域网只读大屏已关闭。"
            if not password and not is_loopback_host(host):
                self._lan_error = exposed_without_password_message(host)
                self._logger.warning("局域网只读大屏未启动：%s", self._lan_error)
                return False, self._lan_error
            try:
                sock = bind_listening_socket(host, port)
            except OSError as error:
                self._lan_error = f"局域网只读大屏无法监听 {host}:{port}：{error}"
                self._logger.error(self._lan_error)
                return False, self._lan_error
            app = create_readonly_app(self.runtime.build_legacy_web_state, password=password,
                                      static_dir=self._static_dir, bind_host=host)
            server = _ThreadedServer(app, sock, "nm-lan-http")
            if not server.start():
                server.stop()
                self._lan_error = f"局域网只读大屏启动失败（{host}:{port}）"
                return False, self._lan_error
            self._lan_server = server
            self._lan_error = ""
        self._logger.info("局域网只读大屏已启动：%s:%s", host, port)
        return True, f"局域网只读大屏已在 {host}:{port} 启动。"

    def _stop_lan_locked(self) -> None:
        if self._lan_server is not None:
            self._lan_server.stop()
            self._lan_server = None

    def stop_all(self) -> None:
        with self._lock:
            self._stop_lan_locked()
            self._lan_signature = None
        if self._local_server is not None:
            if self.local_app is not None:
                self.local_app.state.window_events.broadcast("shutdown_window")
                self.local_app.state.diag.shutdown_all()
            self._local_server.stop()
            self._local_server = None
