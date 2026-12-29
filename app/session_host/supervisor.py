"""Keeps the session host running beside the desktop program. Whatever happens to the host, the monitoring goes on.

It is started again at the same port: a page that is open may reach only the port that the host had when the page
was loaded (its ``connect-src``). ``NM_SESSION_HOST=off`` switches the host off.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from app.utils.proc_env import spawn_clean

LONGEST_DELAY, STEADY_SECONDS = 60.0, 60.0


def host_enabled() -> bool:
    return os.environ.get("NM_SESSION_HOST", "").strip().lower() not in ("0", "off", "false", "no") and importlib.util.find_spec("app.session_host.server") is not None


class SessionHostSupervisor:
    def __init__(self, runtime_dir: Path, data_dir: Path, logger: logging.Logger, *, enabled: bool | None = None,
                 command: Callable[[int], list[str]] | None = None, first_delay: float = 1.0) -> None:
        self._runtime_dir, self._data_dir, self._logger = Path(runtime_dir), Path(data_dir), logger
        self._enabled = host_enabled() if enabled is None else enabled
        self._command, self._first_delay = command or self._own_command, first_delay
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._handshake = ""
        self._port = 0

    def _own_command(self, port: int) -> list[str]:
        program = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "app.main"]
        return [*program, "--session-host", "--runtime-dir", str(self._runtime_dir), "--data-dir", str(self._data_dir), "--port", str(port),
                "--parent-pid", str(os.getpid()), "--handshake-stdin"]

    def start(self) -> None:
        """Also after ``stop``. Returns at once."""
        with self._lock:
            if not self._enabled or self._thread is not None:
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._keep_running, name="session-host-watch", daemon=True)
            self._thread.start()

    def _discovered(self) -> dict | None:
        """What our own host has written about itself."""
        from app.session_host.server import made_with, read_discovery

        found = read_discovery(self._runtime_dir)
        return found if found is not None and self._handshake and made_with(found["secret"], self._handshake) else None

    def wait_ready(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while self._thread is not None and not self._stopping.is_set():
            if self._discovered() is not None:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)
        return False

    def _spawn(self) -> subprocess.Popen | None:
        with self._lock:
            if self._stopping.is_set():
                return None
            self._handshake = secrets.token_hex(32)
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}  # type: ignore[attr-defined]
            process = spawn_clean(self._command(self._port), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  cwd=str(Path(__file__).resolve().parents[2]), **options)
            self._process = process
        try:
            assert process.stdin is not None
            process.stdin.write(self._handshake.encode() + b"\n")
            process.stdin.flush()
        except OSError:
            pass  # it has ended already: its exit says so
        return process

    def _keep_running(self) -> None:
        delay = self._first_delay
        while not self._stopping.is_set():
            begun = time.monotonic()
            try:
                process = self._spawn()
                if process is None:
                    return
                self._remember_port(process)
                code = process.wait()
                self._clean_up(process)
            except Exception as error:  # never let the watcher die loudly
                code = type(error).__name__
            if self._stopping.is_set():
                return
            if time.monotonic() - begun > STEADY_SECONDS:
                delay = self._first_delay
            self._logger.warning("登录会话组件已退出（%s），%.0f 秒后重新启动；监控不受影响", code, delay)
            self._stopping.wait(delay)
            delay = min(delay * 2, LONGEST_DELAY)

    def _remember_port(self, process: subprocess.Popen) -> None:
        while process.poll() is None and not self._stopping.wait(0.05):
            if (found := self._discovered()) is not None:
                self._port = found["port"]
                return

    def _clean_up(self, process: subprocess.Popen) -> None:
        """What a killed host leaves behind."""
        from app.session_host.server import made_with, remove_discovery

        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        remove_discovery(self._runtime_dir, lambda secret: made_with(secret, self._handshake))

    def stop(self, seconds: float = 5.0) -> None:
        """The host ends itself when its standard input is closed; if it does not, it is ended."""
        with self._lock:
            self._stopping.set()
            process, thread, self._process, self._thread = self._process, self._thread, None, None
        if process is not None:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except OSError:
                pass
            for end in (lambda: None, process.terminate, process.kill):
                end()
                try:
                    process.wait(seconds)
                    break
                except subprocess.TimeoutExpired:
                    continue
            self._clean_up(process)
        if thread is not None:
            thread.join(seconds)
