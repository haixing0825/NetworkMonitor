"""Desktop window shell (spec §5.2).

Daemon side
    * ``runtime.json`` (``0600``) publishes the local port and a wakeup token;
    * :class:`WindowSupervisor` opens the window subprocess, focuses it when it
      is already open, and falls back to a system browser ``--app=`` window
      when the subprocess reports that no WebView is available;
    * :func:`notify_existing_instance_to_show` lets a second launch ask the
      running daemon to show its window, then exit quietly.

Window side
    :func:`run_ui_window_subprocess` runs in its own process (``--ui-window``)
    and imports only the standard library and pywebview -- never the monitor
    core -- so a WebView crash can never take monitoring down.  It cannot read
    the WebView's cookies, so it follows ``/api/local/window-events`` with the
    wakeup token instead and brings itself to the front on ``focus_window``.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from app.utils.private_files import write_private_file
from app.utils.proc_env import spawn_clean

EXIT_WEBVIEW_UNAVAILABLE = 42
EXIT_BAD_ARGS = 2
RUNTIME_FILE = "runtime.json"
BOOTSTRAP_FILE = "bootstrap.html"
WAKEUP_HEADER = "X-NM-Wakeup-Token"
_EVENT_READ_TIMEOUT_SECONDS = 45.0  # the server sends a heartbeat every 15 s
_RECONNECT_DELAY_SECONDS = 2.0
# Chromium-family browsers that honour --app=; Kylin ships qaxbrowser/360.
_LINUX_APP_BROWSERS = (
    "microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable",
    "chromium", "chromium-browser", "qaxbrowser-safe", "browser360-cn",
)
# A proxy from the environment must never see loopback traffic or the token.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# -- runtime discovery ---------------------------------------------------------
def default_runtime_dir() -> Path:
    """Per-user private directory for ``runtime.json`` and bootstrap pages (0700).

    Both the daemon and a second launch of the same user resolve the same path:
    ``$XDG_RUNTIME_DIR/network-monitor`` on Linux desktops, otherwise
    ``%LOCALAPPDATA%\\NetworkMonitor\\runtime`` on Windows or
    ``~/.cache/network-monitor/runtime``.
    """
    xdg = os.environ.get("XDG_RUNTIME_DIR", "")
    if xdg and os.path.isdir(xdg) and os.access(xdg, os.W_OK):
        path = Path(xdg) / "network-monitor"
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        path = Path(os.environ["LOCALAPPDATA"]) / "NetworkMonitor" / "runtime"
    else:
        path = Path.home() / ".cache" / "network-monitor" / "runtime"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)
    return path


def write_runtime_discovery(runtime_dir: Path, port: int, wakeup_token: str) -> Path:
    payload = {"port": int(port), "wakeup_token": str(wakeup_token), "pid": os.getpid()}
    return write_private_file(Path(runtime_dir) / RUNTIME_FILE, json.dumps(payload))


def read_runtime_discovery(runtime_dir: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads((Path(runtime_dir) / RUNTIME_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    port, token = raw.get("port"), raw.get("wakeup_token")
    if not isinstance(port, int) or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
        return None
    return {"port": port, "wakeup_token": token}


def remove_runtime_discovery(runtime_dir: Path) -> None:
    try:
        (Path(runtime_dir) / RUNTIME_FILE).unlink()
    except OSError:
        pass


def notify_existing_instance_to_show(runtime_dir: Path, *, timeout: float = 3.0) -> bool:
    """Ask the running daemon to show its window; False when it cannot be reached."""
    info = read_runtime_discovery(runtime_dir)
    if info is None:
        return False
    request = urllib.request.Request(
        f"http://127.0.0.1:{info['port']}/api/local/show-window",
        data=b"", method="POST", headers={WAKEUP_HEADER: info["wakeup_token"]},
    )
    try:
        with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


# -- browser fallback ----------------------------------------------------------
def find_app_mode_browser() -> str | None:
    if sys.platform == "win32":
        roots = [os.environ.get(name, "") for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        for root in filter(None, roots):
            for relative in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
                candidate = Path(root) / relative
                if candidate.is_file():
                    return str(candidate)
        return shutil.which("msedge") or shutil.which("chrome")
    for name in _LINUX_APP_BROWSERS:
        found = shutil.which(name)
        if found:
            return found
    return None


def _spawn_detached(args: list[str]) -> None:
    spawn_clean(args, start_new_session=sys.platform != "win32")


def open_with_default_handler(url: str) -> bool:
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            _spawn_detached(["open", url])
        elif shutil.which("xdg-open"):
            _spawn_detached(["xdg-open", url])
        else:
            return False
    except OSError:
        return False
    return True


def open_in_system_browser_app(bootstrap_path: Path) -> bool:
    """Open the bootstrap page in a chromeless ``--app=`` window, else any browser."""
    uri = Path(bootstrap_path).resolve().as_uri()
    browser = find_app_mode_browser()
    if browser:
        try:
            _spawn_detached([browser, f"--app={uri}"])
            return True
        except OSError:
            pass
    return open_with_default_handler(uri)


# -- daemon side: the window supervisor -------------------------------------------
def build_ui_window_command(runtime_dir: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--ui-window", "--runtime-dir", str(runtime_dir)]
    return [sys.executable, "-m", "app.main", "--ui-window", "--runtime-dir", str(runtime_dir)]


class WindowSupervisor:
    """Owns the single window subprocess of the daemon."""

    def __init__(
        self,
        runtime_dir: Path,
        issue_bootstrap: Callable[[], Path],
        focus_window: Callable[[], None],
        logger: logging.Logger,
        *,
        browser_mode: bool = False,
        supersede_browser_windows: Callable[[], None] | None = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        # A page cannot raise its own window, so each 显示窗口 in browser mode opens a
        # new --app= window; the open ones are told to close (or go inert) first.
        self._supersede_browser_windows = supersede_browser_windows
        self._issue_bootstrap = issue_bootstrap
        self._focus_window = focus_window
        self._logger = logger
        self.browser_mode = browser_mode
        self._lock = threading.Lock()
        self._proc: Any = None

    def is_window_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def open_or_focus(self) -> None:
        with self._lock:
            if self.browser_mode:
                if self._supersede_browser_windows is not None:
                    self._supersede_browser_windows()
                open_in_system_browser_app(self._issue_bootstrap())
                return
            if self._proc is not None and self._proc.poll() is None:
                self._focus_window()
                return
            bootstrap = self._issue_bootstrap()
            try:
                proc = spawn_clean(build_ui_window_command(self.runtime_dir), cwd=str(Path(__file__).resolve().parents[1]))
            except OSError as error:
                self._logger.warning("无法启动桌面窗口进程（%s），改用系统浏览器打开。", error)
                self.browser_mode = True  # do not try the window process again
                open_in_system_browser_app(bootstrap)
                return
            self._proc = proc
        threading.Thread(target=self._watch, args=(proc,), name="ui-window-watch", daemon=True).start()

    def _watch(self, proc: Any) -> None:
        try:
            proc.wait()
        except Exception:  # noqa: BLE001  (never let the watcher die loudly)
            return
        self.handle_child_exit_if_needed(proc)

    def handle_child_exit_if_needed(self, proc: Any = None) -> None:
        """React once to the window process exiting (browser fallback on code 42)."""
        with self._lock:
            current = self._proc
            if current is None or (proc is not None and proc is not current):
                return
            code = current.poll()
            if code is None:
                return
            self._proc = None
            # Still under the lock: a concurrent caller sees _proc None and stops.
            if code == EXIT_WEBVIEW_UNAVAILABLE:
                self._logger.warning("当前系统没有可用的 WebView 组件，改用系统浏览器应用窗口打开界面。")
                self.browser_mode = True  # later opens go straight to the browser window
                open_in_system_browser_app(self._issue_bootstrap())
            elif code != 0:
                self._logger.warning("桌面窗口进程异常退出（退出码 %s）。", code)

    def shutdown(self, timeout: float = 3.0) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.wait(timeout=timeout)
        except Exception:  # noqa: BLE001
            proc.terminate()


# -- window side -------------------------------------------------------------------
class DesktopWindowBridge:
    """Keep native close decisions synchronous, but never call JS on the GUI thread."""

    def __init__(self, window: Any = None) -> None:
        self._window = window
        self._lock = threading.Lock()
        self.active_sessions = 0
        self.allow_close = False

    def set_active_sessions(self, count: int) -> dict:
        with self._lock:
            self.active_sessions = max(0, int(count))
            return {"ok": True, "active_sessions": self.active_sessions}

    def minimize_to_tray(self) -> dict:
        try:
            self._window.hide()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "action": "minimized_to_tray"}

    def force_close(self) -> dict:
        with self._lock:
            self.allow_close = True
        try:
            self._window.destroy()
        except Exception as exc:
            with self._lock:
                self.allow_close = False
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "action": "closed"}

    def on_closing(self) -> bool:
        with self._lock:
            if self.allow_close or self.active_sessions <= 0:
                return True
        threading.Thread(target=self._request_close, name="ui-request-close", daemon=True).start()
        return False

    def _request_close(self) -> None:
        try:
            self._window.evaluate_js("window.dispatchEvent(new CustomEvent('nm:request-window-close'))")
        except Exception:
            logging.getLogger(__name__).warning("无法通知主窗口确认关闭。")


def iter_sse_events(lines: Iterable[bytes]) -> Iterator[str]:
    """Yield the ``event:`` name of every complete server-sent event."""
    event = ""
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if event:
                yield event
            event = ""
        elif line.startswith("event:"):
            event = line[len("event:"):].strip()


def listen_for_window_events(info: dict[str, Any], window: Any, stop: threading.Event,
                             bridge: DesktopWindowBridge | None = None) -> None:
    """Follow the daemon's window-control stream until shutdown or ``stop``."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{info['port']}/api/local/window-events",
        headers={WAKEUP_HEADER: info["wakeup_token"], "Accept": "text/event-stream"},
    )
    while not stop.is_set():
        try:
            with _NO_PROXY_OPENER.open(request, timeout=_EVENT_READ_TIMEOUT_SECONDS) as response:
                for event in iter_sse_events(response):
                    if event == "focus_window":
                        window.restore()
                        window.show()
                    elif event == "shutdown_window":
                        if bridge is None:
                            window.destroy()
                        else:
                            bridge.force_close()
                        return
        except (urllib.error.URLError, OSError, ValueError):
            pass
        stop.wait(_RECONNECT_DELAY_SECONDS)


def _arg_value(argv: Sequence[str], flag: str) -> str | None:
    args = list(argv)
    if flag in args:
        index = args.index(flag)
        if index + 1 < len(args):
            return args[index + 1]
    return None


def run_ui_window_subprocess(argv: Sequence[str]) -> int:
    runtime_dir_text = _arg_value(argv, "--runtime-dir")
    if not runtime_dir_text:
        return EXIT_BAD_ARGS
    runtime_dir = Path(runtime_dir_text)
    info = read_runtime_discovery(runtime_dir)
    bootstrap = runtime_dir / BOOTSTRAP_FILE
    if info is None or not bootstrap.is_file():
        return EXIT_BAD_ARGS
    try:
        import webview  # noqa: PLC0415  (only the window process needs it)
    except Exception:  # noqa: BLE001  ImportError, or a GUI toolkit failing to load
        return EXIT_WEBVIEW_UNAVAILABLE
    from app.version import APP_EN_NAME, APP_NAME

    # The 数据与报告 page exports CSV / ZIP / HTML through plain download links,
    # which pywebview refuses unless downloads are switched on.
    settings = getattr(webview, "settings", None)
    if isinstance(settings, dict):
        settings["ALLOW_DOWNLOADS"] = True
    stop = threading.Event()
    try:
        bridge = DesktopWindowBridge()
        window = webview.create_window(
            f"{APP_NAME} {APP_EN_NAME}", url=bootstrap.resolve().as_uri(), width=1440, height=900, min_size=(1100, 700),
            js_api=bridge,
        )
        bridge._window = window
        window.events.closing += bridge.on_closing

        def on_gui_started(win: Any) -> None:
            # pywebview runs this on its own worker thread once the GUI loop is up.
            listen_for_window_events(info, win, stop, bridge)

        webview.start(on_gui_started, window)
    except Exception:  # noqa: BLE001  no usable WebView backend (WebView2 / WebKitGTK / Qt)
        return EXIT_WEBVIEW_UNAVAILABLE
    finally:
        stop.set()
    return 0
