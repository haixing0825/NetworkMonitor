"""Opens a login endpoint in a program of this computer (V4.4). Passwords are typed there by the user, or come from
the vault by the host; here there is none, neither in a command nor in a file."""
from __future__ import annotations

from typing import Any

from app.core import client_launcher
from app.core.ledger_model import DEFAULT_PORTS, WEB_PORTS, endpoint_url
from app.utils.address import format_host_port, has_login, parse_address, strip_login
from app.utils.netutil import is_safe_username

MODES = {"web": "external_browser", "ssh": "external_ssh", "rdp": "external_rdp"}
# Embedded pages and terminals come with the next phase; RDP is always outside.
DEGRADED = {"web": "phase_not_released", "ssh": "phase_not_released", "rdp": None}
# In "host:port" of a monitoring target the port may be that of another service than the one to log in to.
_OTHER_SERVICES = {21, 22, 23, 25, 53, 110, 135, 139, 143, 161, 389, 445, 636, 1433, 1521, 3306, 3389, 5432, 5900, 6379, *WEB_PORTS}
MOVE_LOGIN = "监控地址中仍带有账号密码，打开时已去除；建议移入密码保险箱后，把监控地址改为不带账号的形式。"
TYPE_ACCOUNT = "账号含特殊字符，未自动带入，请手动输入账号。"


class LaunchError(Exception):
    """The text can be shown."""


def open_endpoint(endpoint: dict[str, Any], *, login_in_address: bool = False) -> dict[str, Any]:
    kind, notes = endpoint["kind"], []
    if kind == "web":
        ok, message = client_launcher.open_url(endpoint_url(endpoint))
    else:
        user = str(endpoint.get("username_hint") or "")
        if user and not is_safe_username(user):
            user, notes = "", [TYPE_ACCOUNT]
        port = endpoint["port"] if endpoint["port"] != DEFAULT_PORTS[kind] else None
        ok, message = (client_launcher.launch_ssh if kind == "ssh" else client_launcher.launch_rdp)(endpoint["host"], port, user)
    if not ok:
        raise LaunchError(message)
    if login_in_address:
        notes.append(MOVE_LOGIN)
    return {"mode": MODES[kind], "session_id": None, "degraded_reason": DEGRADED[kind], "message": "；".join([message, *notes])}


def open_address(kind: str, address: str, programs: Any = client_launcher) -> tuple[bool, str]:
    """For the target pages, which know only the monitoring address. ``kind``: browser, ssh or rdp. Raises ``AddressError``."""
    parsed = parse_address(address)
    note = "；" + MOVE_LOGIN if has_login(address) else ""
    if kind == "browser":
        if parsed.scheme:
            ok, message = programs.open_url(strip_login(address))
        else:
            port = parsed.port if parsed.port in WEB_PORTS or parsed.port not in _OTHER_SERVICES else None
            scheme = WEB_PORTS.get(port or 80, "http")
            ok, message = programs.open_url(
                f"{scheme}://{format_host_port(parsed.host, port if port != DEFAULT_PORTS[scheme] else None)}")
    else:
        port = parsed.port if not parsed.scheme and parsed.port not in _OTHER_SERVICES else None
        launch = programs.launch_ssh if kind == "ssh" else programs.launch_rdp
        ok, message = launch(parsed.host, port) if port else launch(parsed.host)
    return ok, message + note if ok else message
