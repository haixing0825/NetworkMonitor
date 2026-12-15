"""Bounded manager for live ping / traceroute streams (spec §5.5 item 3).

At most ``max_concurrent`` children run at once.  A child is killed when its
reader stops (user clicked stop, closed the drawer, or the SSE connection
dropped -- all three end the ``stream_lines`` generator), when it outlives
``max_runtime_seconds``, or on ``shutdown_all``.  The host is validated with
``is_safe_host_argument`` and passed as its own argv element; no shell is used.
"""
from __future__ import annotations

import asyncio
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Callable, Literal

from app.utils.netutil import is_safe_host_argument
from app.utils.proc_env import spawn_clean

DiagKind = Literal["ping", "traceroute"]
DIAG_KINDS: tuple[str, ...] = ("ping", "traceroute")
DEFAULT_MAX_RUNTIME_SECONDS = 3600.0
FINISHED_TASK_RETENTION_SECONDS = 60.0
_STREAM_POLL_SECONDS = 0.05
_END = None  # sentinel put on a task's queue after the child's output ends


class DiagCapacityError(RuntimeError):
    """Raised when ``max_concurrent`` diagnostics are already running."""


def default_command(kind: str, host: str) -> list[str]:
    """The OS command for a continuous ping or a numeric traceroute."""
    if sys.platform == "win32":
        return ["ping", "-t", host] if kind == "ping" else ["tracert", "-d", host]
    if kind == "ping":
        return ["ping", host]
    if shutil.which("traceroute"):
        return ["traceroute", "-n", host]
    return ["tracepath", "-n", host]


def _decode(raw: bytes) -> str:
    encoding = "gbk" if sys.platform == "win32" else "utf-8"
    return raw.decode(encoding, errors="replace").rstrip("\r\n")


@dataclass
class _DiagTask:
    task_id: str
    kind: str
    host: str
    proc: subprocess.Popen
    lines: "queue.Queue[str | None]"
    watchdog: threading.Timer | None = None
    ended_at: float | None = None
    reader: threading.Thread | None = field(default=None, repr=False)


class LiveDiagManager:
    def __init__(
        self,
        max_concurrent: int = 2,
        *,
        command_builder: Callable[[str, str], list[str]] = default_command,
        max_runtime_seconds: float = DEFAULT_MAX_RUNTIME_SECONDS,
        max_buffered_lines: int = 2000,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self._command_builder = command_builder
        self._max_runtime = float(max_runtime_seconds)
        self._max_buffered = max(1, int(max_buffered_lines))
        self._lock = threading.Lock()
        self._tasks: dict[str, _DiagTask] = {}

    def start_task(self, kind: DiagKind, host: str) -> str:
        if kind not in DIAG_KINDS:
            raise ValueError(f"不支持的诊断类型：{kind}")
        host = str(host or "")
        if not host or not is_safe_host_argument(host):
            raise ValueError("主机地址只能包含字母、数字、点、横线、下划线和冒号，且不能以横线开头。")
        with self._lock:
            self._prune_finished_locked()
            running = sum(1 for task in self._tasks.values() if task.proc.poll() is None)
            if running >= self.max_concurrent:
                raise DiagCapacityError(f"最多同时运行 {self.max_concurrent} 个诊断任务，请先停止一个。")
            proc = spawn_clean(
                self._command_builder(kind, host),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            task_id = secrets.token_hex(8)
            task = _DiagTask(task_id, kind, host, proc, queue.Queue(maxsize=self._max_buffered))
            self._tasks[task_id] = task
        task.reader = threading.Thread(target=self._pump, args=(task,), name=f"diag-{task_id}", daemon=True)
        task.reader.start()
        if self._max_runtime > 0:
            task.watchdog = threading.Timer(self._max_runtime, self.stop_task, args=(task_id,))
            task.watchdog.daemon = True
            task.watchdog.start()
        return task_id

    def _pump(self, task: _DiagTask) -> None:
        assert task.proc.stdout is not None
        try:
            for raw in iter(task.proc.stdout.readline, b""):
                self._offer(task, _decode(raw))
        except (OSError, ValueError):
            pass  # pipe closed by stop_task
        finally:
            try:
                task.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            task.ended_at = time.monotonic()
            self._offer(task, _END)

    @staticmethod
    def _offer(task: _DiagTask, item: str | None) -> None:
        """Enqueue, dropping the oldest line when nobody is reading fast enough."""
        while True:
            try:
                task.lines.put_nowait(item)
                return
            except queue.Full:
                try:
                    task.lines.get_nowait()
                except queue.Empty:
                    pass

    async def stream_lines(self, task_id: str) -> AsyncIterator[str]:
        """Yield output lines until the child exits; stops the child when closed."""
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        try:
            while True:
                try:
                    item = task.lines.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(_STREAM_POLL_SECONDS)
                    continue
                if item is None:  # _END
                    return
                yield item
        finally:
            # Runs on the event loop: terminating can wait up to 4 s for a child that
            # ignores SIGTERM, so free the slot now and kill the child off-loop.
            task = self._detach(task_id)
            if task is not None:
                threading.Thread(target=self._terminate, args=(task.proc,),
                                 name=f"diag-stop-{task_id}", daemon=True).start()

    def stop_task(self, task_id: str) -> bool:
        task = self._detach(task_id)
        if task is None:
            return False
        self._terminate(task.proc)
        return True

    def _detach(self, task_id: str) -> _DiagTask | None:
        with self._lock:
            task = self._tasks.pop(task_id, None)
        if task is not None and task.watchdog is not None:
            task.watchdog.cancel()
        return task

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    def _prune_finished_locked(self) -> None:
        """Forget exited tasks nobody streamed, so the table cannot grow forever."""
        now = time.monotonic()
        for task_id in [
            tid for tid, task in self._tasks.items()
            if task.ended_at is not None and now - task.ended_at > FINISHED_TASK_RETENTION_SECONDS
        ]:
            task = self._tasks.pop(task_id)
            if task.watchdog is not None:
                task.watchdog.cancel()

    def shutdown_all(self) -> None:
        with self._lock:
            task_ids = list(self._tasks)
        for task_id in task_ids:
            self.stop_task(task_id)
