"""``--session-host``: the process itself. See ``app.core.session_host_protocol`` for the discovery file."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import importlib.util
import json
import logging
import logging.handlers
import os
import secrets
import signal
import socket
import sys
import threading
from pathlib import Path

from app.core.session_host_protocol import CONTRACT_VERSION, DISCOVERY_FILE, MIN_SECRET_LENGTH
from app.utils.private_files import write_private_file

BAD_START = 2
MAX_WS_BYTES = 1024 * 1024
logger = logging.getLogger("network_monitor.session_host")


def new_secret(handshake: str = "") -> str:
    """New at each start. With a handshake it also shows who started this host (``made_with``), without telling it."""
    fresh = secrets.token_hex(32)
    return fresh + (hmac.new(handshake.encode(), fresh.encode(), hashlib.sha256).hexdigest() if handshake else secrets.token_hex(32))


def made_with(secret: str, handshake: str) -> bool:
    return hmac.compare_digest(secret[64:].encode(), hmac.new(handshake.encode(), secret[:64].encode(), hashlib.sha256).hexdigest().encode())


def read_discovery(runtime_dir: Path) -> dict | None:
    try:
        found = json.loads((runtime_dir / DISCOVERY_FILE).read_text(encoding="utf-8"))
        return found if isinstance(found, dict) and isinstance(found["secret"], str) and type(found["port"]) is int else None
    except (OSError, ValueError, KeyError):
        return None


def remove_discovery(runtime_dir: Path, is_ours) -> None:
    """Not the file of another host that has started since."""
    found = read_discovery(runtime_dir)
    if found is not None and is_ours(found["secret"]):
        try:
            (runtime_dir / DISCOVERY_FILE).unlink()
        except OSError:
            pass


def _arguments(args: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="--session-host", add_help=False, allow_abbrev=False)
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--handshake-stdin", action="store_true")
    return parser.parse_known_args(args)[0]


def _handshake(stop: threading.Event) -> str:
    """The first line of standard input. When the other end is closed, the program that started us is gone."""
    source = sys.stdin
    if source is None:  # a Windows program without a console may have none: ``--parent-pid`` is enough then
        return ""
    line = source.readline().strip()

    def wait() -> None:
        try:
            while source.read(1):
                pass
        except (OSError, ValueError):
            pass
        stop.set()

    threading.Thread(target=wait, name="nm-host-stdin", daemon=True).start()
    return line


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _bind(port: int) -> socket.socket:
    """At this port, or at any other if it is taken."""
    for wanted in dict.fromkeys((port, 0)):
        found = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                found.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)  # type: ignore[attr-defined]
            else:
                found.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            found.bind(("127.0.0.1", wanted))
            return found
        except (OSError, OverflowError):
            found.close()
    raise OSError("no port on 127.0.0.1")


def _start_logging(data_dir: Path) -> None:
    try:
        folder = data_dir.parent / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.handlers.RotatingFileHandler(folder / "session-host.log", maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    except OSError:
        handler = logging.StreamHandler() if sys.stderr is not None else logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def run_session_host(args: list[str]) -> int:
    """Until SIGTERM, SIGINT, or the end of the program that started it."""
    options, stop = _arguments(args), threading.Event()
    handshake = _handshake(stop) if options.handshake_stdin else ""
    if handshake and len(handshake) < MIN_SECRET_LENGTH:
        return BAD_START
    if options.data_dir is None:
        from app.utils.config import application_root

        options.data_dir = application_root() / "data"
    if options.runtime_dir is None:
        from app.desktop_shell import default_runtime_dir

        options.runtime_dir = default_runtime_dir()
    _start_logging(options.data_dir)
    for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"):
        if hasattr(signal, name) and threading.current_thread() is threading.main_thread():
            signal.signal(getattr(signal, name), lambda *_args: stop.set())

    import uvicorn

    from app.session_host.browser_contract import load_browser
    from app.session_host.host import SessionHost
    from app.session_host.system_events import SystemWatch
    from app.session_host.web import create_host_app

    host, secret, listening = SessionHost(options.data_dir), new_secret(handshake), _bind(options.port)
    host.browser = load_browser(host.browser_services)
    port = int(listening.getsockname()[1])
    websockets = importlib.util.find_spec("wsproto") is not None  # only the terminal needs them
    host.ssh.usable = websockets
    server = uvicorn.Server(uvicorn.Config(create_host_app(host, secret, port), log_config=None, access_log=False, lifespan="off", server_header=False,
                                           ws="wsproto" if websockets else "none", ws_max_size=MAX_WS_BYTES, proxy_headers=False, timeout_keep_alive=5, timeout_graceful_shutdown=3))
    # In a thread of its own uvicorn leaves the signals to us: the clean-up below has to run.
    serving = threading.Thread(target=server.run, kwargs={"sockets": [listening]}, name="nm-host-http", daemon=True)
    watch = SystemWatch(host.system_locked)
    try:
        serving.start()
        while not server.started and serving.is_alive() and not stop.wait(0.01):
            pass
        write_private_file(options.runtime_dir / DISCOVERY_FILE, json.dumps(
            {"contract_version": CONTRACT_VERSION, "port": port, "secret": secret, "pid": os.getpid()}))
        logger.info("登录会话组件已启动（端口 %d）", port)
        watch.start()
        while not stop.wait(1.0) and serving.is_alive():
            host.tick()
            if options.parent_pid and not _alive(options.parent_pid):
                stop.set()
        return 0 if stop.is_set() else 1
    finally:
        remove_discovery(options.runtime_dir, lambda found: hmac.compare_digest(found.encode(), secret.encode()))
        server.should_exit = True
        host.close()  # the key, the import and the clipboard go first; open requests may take longer
        watch.stop()
        serving.join(5)
        logger.info("登录会话组件已退出")
