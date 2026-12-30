"""Opens a login endpoint in a program of this computer (V4.4). Passwords are typed there by the user, or come from
the vault by the host; here there is none, neither in a command nor in a file."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.core import client_launcher
from app.core.ledger_model import DEFAULT_PORTS, WEB_PORTS, endpoint_url
from app.utils.address import format_host_port, has_login, parse_address, strip_login
from app.utils.netutil import is_safe_username

MODES = {"web": "external_browser", "ssh": "external_ssh", "rdp": "external_rdp"}
OPEN_MODES = ("auto", "embedded", "external")
# In the window of the program, if this computer can: the feature it takes, and what the page is told. RDP is always outside.
EMBEDDED = {"web": ("embedded_tabs", "embedded_tab"), "ssh": ("ssh_embedded", "embedded_ssh")}
# In "host:port" of a monitoring target the port may be that of another service than the one to log in to.
_OTHER_SERVICES = {21, 22, 23, 25, 53, 110, 135, 139, 143, 161, 389, 445, 636, 1433, 1521, 3306, 3389, 5432, 5900, 6379, *WEB_PORTS}
MOVE_LOGIN = "监控地址中仍带有账号密码，打开时已去除；建议移入密码保险箱后，把监控地址改为不带账号的形式。"
TYPE_ACCOUNT = "账号含特殊字符，未自动带入，请手动输入账号。"


class LaunchError(Exception):
    """The text can be shown."""


def open_login(endpoint: dict[str, Any], asset: dict[str, Any], features: dict[str, Any], adapter: Callable[[], dict[str, Any]], mode: str = "auto") -> dict[str, Any]:
    """Where a login opens. Inside, nothing is started here: the page asks the session host itself, which goes by the ledger
    and not by this answer. ``asset``: as the ledger shows it; ``adapter``: the template for a page."""
    gone = {**endpoint, "auto_submit": bool(endpoint.get("auto_submit")), "auto_submit_eligible": False}  # deleted just now
    shown = {"endpoint": next((item for item in asset["endpoints"] if item["endpoint_id"] == endpoint["endpoint_id"]), gone),
             "asset_id": asset["asset_id"], "asset_name": asset["name"]}
    why = None
    if mode != "external" and (inside := EMBEDDED.get(endpoint["kind"])):
        feature, name = features[inside[0]], inside[1]
        if feature["supported"]:
            return {"mode": name, "session_id": None, "degraded_reason": None, "message": "", **shown,
                    **({"adapter": adapter()} if endpoint["kind"] == "web" else {})}
        why = feature["message"]
        if mode == "embedded":
            return {"mode": "unavailable", "session_id": None, "degraded_reason": why, "message": why + "可改用外部方式打开。", **shown}
    opened = open_endpoint(endpoint, login_in_address=bool(asset["monitor"] and asset["monitor"]["credential_url"]))
    if why:
        opened.update(degraded_reason=why, message=why + opened["message"])
    return {**opened, **shown}


def open_endpoint(endpoint: dict[str, Any], *, login_in_address: bool = False) -> dict[str, Any]:
    """In a program of this computer."""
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
    return {"mode": MODES[kind], "session_id": None, "degraded_reason": None, "message": "；".join([message, *notes])}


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
