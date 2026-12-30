"""The built-in browser, as the rest of the host sees it.

``browser_win.py`` (Windows with WebView2) holds ``create_controller(services: BrowserServices) -> BrowserController``; it
raises ``BrowserUnavailable`` if the runtime is missing. Everywhere else there is ``NullBrowserController``.

For a controller:

* Its methods are called from threads of the HTTP server, several at a time, and return when the work is done.
* ``clear_all`` comes when the vault locks, *while the vault is still held*: it must not ask the vault for anything, nor wait for a
  thread that does. It has to close all tabs and forget cookies, cache and certificate decisions of every profile.
* ``revoke_cert_pin`` has to make every open tab and profile forget what it was allowed (``ClearServerCertificateErrorActions``).
* Tabs belong to one endpoint of the ledger: ``TabRequest`` says what they may do, not the page that has asked for them.
* To fill in a password: ``autofill_policy.run_autofill`` with ``services.credential``, and nothing beside it.
* ``AutofillRequest.auto_triggered``: nobody has clicked, the page asks by itself. The form is then sent only if the ``TabRequest`` of the
  tab has ``auto_submit_allowed``; else it is filled in and *not* sent, whatever ``submit`` says.
* After a login that is known to have gone well (a signal of the template, never a guess): ``services.record_login_result`` with ``set_id``
  and ``slot`` of the ``Credential`` that was filled in *in that tab*. If it is not known, nothing. Not within ``clear_all``: it asks the vault.
* If ``clear_all`` fails or takes too long, no tab is opened, shown or filled in until it was called again and has worked.
"""
from __future__ import annotations

import importlib
import json
import logging
import math
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Protocol

from app.session_host.autofill_policy import BUILTIN_ADAPTERS, AdapterError, classify_certificate, origin_of, validate_adapter_config
from app.session_host.errors import HostApiError, invalid
from app.session_host.ledger_view import auto_submit_allowed, endpoint_changed, find_endpoint
from app.session_host.trust_store import TrustStore, clean_sha256
from app.session_host.vault import SLOTS, Vault, clean_text, valid_id
from app.utils.address import format_host_port

Row = dict[str, Any]
WINDOWS_MODULE = "app.session_host.browser_win"
NOT_HERE = "当前系统或安装不支持内置浏览器，请使用系统浏览器打开。"
TAB_ID = r"[A-Za-z0-9_.\-]{1,80}"
ACTIONS = ("goto", "back", "forward", "reload", "stop")
logger = logging.getLogger("network_monitor.session_host")


class BrowserUnavailable(Exception):
    """The text can be shown."""


@dataclass(frozen=True)
class TabRequest:
    asset_id: str
    endpoint_id: str
    asset_name: str
    url: str
    expected_origin: str  # as ``location.origin`` writes it
    allow_http_autofill: bool
    adapter: Row
    auto_submit_allowed: bool = False  # without a click; see above
    adapter_id: str = ""  # as the ledger has it


@dataclass(frozen=True)
class AutofillRequest:
    slot: str | None  # None: the one in use, else A
    username: str
    submit: bool
    auto_triggered: bool = False  # nobody has clicked; see above


@dataclass(frozen=True)
class Layout:
    """Where the page has left room, in CSS pixels of its window. ``scale``: its ``devicePixelRatio``. ``overlay_depth``: how many
    dialogs lie over it. ``dragging``: somebody moves the line between two pages. ``dock_width``: of the panel at the right, which is
    taken off ``width``. ``split``: the second page beside the active one: its ``tab_id``, True for any, or ``{"enabled": True,
    "tab_id"?, "ratio"?}`` with the share of the first one."""

    x: float
    y: float
    width: float
    height: float
    visible: bool = True
    scale: float = 1.0
    overlay_depth: int = 0
    dragging: bool = False
    dock_width: float = 0.0
    split: Row | str | bool | None = None


@dataclass(frozen=True)
class Credential:
    set_id: str
    slot: str
    username: str
    password: str = field(repr=False)


class BrowserController(Protocol):
    """A tab is ``{"tab_id", "asset_id", "endpoint_id", "url", "title", "active", "loading", "banner": {"state", "level", "code", "message",
    "warnings"}, "certificate": {"host_port", "sha256", "cn", "state", "expected_sha256"} | None}``. An unknown tab: ``tab_not_found()``."""

    # {"available", "engine", "engine_version", "reason", "tabs_count", "active_tab_id", "split_mode", "free_memory_mb", "soft_limit", "hard_limit"}
    def status(self) -> Row: ...
    def open_tab(self, request: TabRequest) -> Row: ...
    def list_tabs(self) -> Row: ...  # {"items": [tab], "active_tab_id"}
    def activate(self, tab_id: str) -> Row: ...
    def navigate(self, tab_id: str, action: str, url: str | None) -> Row: ...  # ``url`` with "goto" only
    def close_tab(self, tab_id: str) -> None: ...
    def autofill(self, tab_id: str, request: AutofillRequest) -> Row: ...  # AutofillResult.to_dict() with "tab_id" and "auth_slot_used"
    def tofu_decision(self, tab_id: str, trust: bool, sha256: str | None, accept_change: bool) -> Row: ...  # the tab
    def set_layout(self, layout: Layout) -> None: ...
    def clear_all(self) -> None: ...
    def revoke_cert_pin(self, host_port: str) -> None: ...


def tab_not_found() -> HostApiError:
    return HostApiError(404, "TAB_NOT_FOUND", "标签页不存在或已关闭。")


class NullBrowserController:
    """No browser here. What has nothing to do is done, the rest is refused."""

    def __init__(self, reason: str = NOT_HERE) -> None:
        self._reason = reason

    def _refuse(self) -> HostApiError:
        return HostApiError(501, "EMBEDDED_BROWSER_UNAVAILABLE", self._reason)

    def status(self) -> Row:
        return {"available": False, "engine": None, "engine_version": None, "reason": self._reason, "tabs_count": 0, "active_tab_id": None, "split_mode": False,
                "free_memory_mb": None, "soft_limit": 0, "hard_limit": 0}

    def open_tab(self, request: TabRequest) -> Row:
        raise self._refuse()

    def list_tabs(self) -> Row:
        return {"items": [], "active_tab_id": None}

    def activate(self, tab_id: str) -> Row:
        raise self._refuse()

    def navigate(self, tab_id: str, action: str, url: str | None) -> Row:
        raise self._refuse()

    def close_tab(self, tab_id: str) -> None:
        raise self._refuse()

    def autofill(self, tab_id: str, request: AutofillRequest) -> Row:
        raise self._refuse()

    def tofu_decision(self, tab_id: str, trust: bool, sha256: str | None, accept_change: bool) -> Row:
        raise self._refuse()

    def set_layout(self, layout: Layout) -> None:
        raise self._refuse()

    def clear_all(self) -> None:
        pass

    def revoke_cert_pin(self, host_port: str) -> None:
        pass


class BrowserServices:
    """What a controller may ask of the host. Faults are ``HostApiError``."""

    def __init__(self, vault: Vault, trust: TrustStore, data_dir: Path, ensure_clean: Callable[[], None] = lambda: None) -> None:
        self._vault, self._trust, self._data_dir = vault, trust, data_dir
        self.ensure_clean = ensure_clean  # raises if something from before the vault was locked may still be there

    def vault_unlocked(self) -> bool:
        return self._vault.status()["state"] == "unlocked"

    def credential(self, asset_id: str, endpoint_id: str, username: str, slot: str | None) -> Credential:
        """With the password: only for ``run_autofill``."""
        set_id, slot, username = self._vault.find_login(asset_id, endpoint_id, username, slot)
        if not username:  # it would empty the field that the page may have filled itself
            raise HostApiError(409, "USERNAME_MISSING", "这组凭据没有保存登录账号，未填充；请先在密码保险箱中补充账号。")
        return Credential(set_id, slot, username, self._vault.password(set_id, slot))

    def record_login_result(self, set_id: str, slot: str, success: bool = True) -> Row:
        """The slot becomes the one in use, and has worked now. When its password was changed stays as it was. A login that failed
        changes neither."""
        return self._vault.login_result(set_id, slot, success)

    def pins(self, host_port: str) -> list[Row]:
        """What the user has trusted there, one or none: ``host_port``, ``sha256``, ``cn``, ``pinned_at``, ``note``."""
        return self._trust.pins(host_port)

    def certificate_state(self, host_port: str, sha256: str, *, system_trusted: bool) -> str:
        """``autofill_policy.CERT_*``, for the certificate that the device shows now."""
        pins = self.pins(host_port)
        return classify_certificate(pins[0]["sha256"] if pins else None, clean_sha256(sha256) if sha256 else "", system_trusted=system_trusted)

    def pin_certificate(self, host_port: str, sha256: str, cn: str = "", *, accept_change: bool = False) -> Row:
        """The user trusts it. ``sha256``: of the certificate that was seen, which the caller has compared with what the user was
        shown. After a change the caller also forgets what the old one was allowed."""
        return self._trust.pin(host_port, sha256, cn, accept_change=accept_change)[0]

    # ---- the ledger, which is only read here
    def tab_request(self, body: Row) -> TabRequest:
        """The address and what may be done there come from the ledger; ``url`` may name another page of the same origin."""
        _only(body, "asset_id", "endpoint_id", "url")
        asset_id, endpoint_id = valid_id(body.get("asset_id"), "资产编号"), valid_id(body.get("endpoint_id"), "入口编号")
        row = find_endpoint(self._data_dir, asset_id, endpoint_id)
        if row["scheme"] not in ("http", "https"):
            raise invalid("该入口不是网页登录方式。")
        address = f"{row['scheme']}://{format_host_port(row['host'], row['port'])}{row['path']}"
        try:
            origin = origin_of(address)
        except ValueError:
            raise invalid("台账中的登录地址不正确，请先修改。") from None
        address = origin + (row["path"] or "/")
        if (url := body.get("url")) not in (None, ""):
            if clean_url(url)[1] != origin:
                raise endpoint_changed()
            address = url
        adapter = self._adapter(row)
        return TabRequest(asset_id, endpoint_id, row["name"], address, origin, row["allow_http_autofill"] == 1, adapter,
                          auto_submit_allowed(row, adapter), row["adapter_id"] or "")

    @staticmethod
    def _adapter(row: Row) -> Row:
        if row["config_json"] is None:
            return BUILTIN_ADAPTERS.get(row["adapter_id"] or "", BUILTIN_ADAPTERS["generic_password"])
        try:
            return validate_adapter_config(json.loads(row["config_json"]))
        except AdapterError as error:
            raise HostApiError(422, "ADAPTER_INVALID", str(error)) from None
        except (ValueError, RecursionError):
            raise HostApiError(422, "ADAPTER_INVALID", "登录模板不是有效的 JSON。") from None


def load_browser(services: BrowserServices) -> BrowserController:
    if sys.platform != "win32":
        return NullBrowserController()
    try:
        return importlib.import_module(WINDOWS_MODULE).create_controller(services)
    except ImportError:
        return NullBrowserController()
    except BrowserUnavailable as error:
        return NullBrowserController(str(error))
    except Exception as error:  # the vault and the terminal go on without it
        logger.error("内置浏览器无法启动（%s）", type(error).__name__)
        return NullBrowserController("内置浏览器无法启动，请使用系统浏览器打开；详情见日志。")


# ---------------------------------------------------------------------- what the page sends
def _only(body: Row, *names: str) -> None:
    """A field that is passed over in silence may have been the one that says which password."""
    if set(body) - set(names):
        raise invalid("请求中有不支持的字段，请确认各组件版本一致。")


def clean_url(value: Any) -> tuple[str, str]:
    """The address and its origin."""
    try:
        if not isinstance(value, str) or len(value) > 4000:
            raise ValueError
        return value, origin_of(value)
    except ValueError:
        raise invalid("只能打开 http 或 https 网页地址，且地址中不能带账号密码。") from None


def _flag(body: Row, name: str, usual: bool) -> bool:
    if type(value := body.get(name, usual)) is not bool:
        raise invalid(f"{name} 只能是 true 或 false。")
    return value


def _number(body: Row, name: str, least: float, most: float, usual: float | None = None) -> float:
    value = body.get(name, usual)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not least <= value <= most:
        raise invalid("浏览器区域的位置或大小不正确。")
    return value


def _tab_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(TAB_ID, value):
        raise invalid("标签页编号格式不正确。")
    return value


def _split(value: Any) -> Row | str | bool | None:
    if value is None or isinstance(value, bool):
        return value
    if not isinstance(value, dict):
        return _tab_id(value)
    _only(value, "enabled", "tab_id", "ratio")
    if type(value.get("enabled")) is not bool:
        raise invalid("split.enabled 只能是 true 或 false。")
    if value.get("tab_id") is not None:
        _tab_id(value["tab_id"])
    if "ratio" in value:
        _number(value, "ratio", 0.1, 0.9)
    return dict(value) if value["enabled"] else None


def _layout(body: Row) -> Layout:
    _only(body, *(item.name for item in fields(Layout)))
    if type(depth := body.get("overlay_depth", 0)) is not int or not 0 <= depth <= 100:
        raise invalid("overlay_depth 只能是 0 到 100 的整数。")
    return Layout(_number(body, "x", -100000, 100000), _number(body, "y", -100000, 100000), _number(body, "width", 0, 100000), _number(body, "height", 0, 100000),
                  _flag(body, "visible", True), _number(body, "scale", 0.1, 10, 1.0), depth, _flag(body, "dragging", False), _number(body, "dock_width", 0, 10000, 0.0),
                  _split(body.get("split")))


def _navigation(body: Row) -> tuple[str, str | None]:
    _only(body, "action", "url")
    action = body.get("action", "goto")
    if action not in ACTIONS:
        raise invalid("不支持的浏览操作。")
    return action, clean_url(body.get("url"))[0] if action == "goto" else None


def _autofill(body: Row) -> AutofillRequest:
    _only(body, "auth_slot", "username", "submit", "auto_triggered")
    slot = body.get("auth_slot") or None
    if slot not in (None, *SLOTS):
        raise invalid("槽位只能是 A 或 B。")
    return AutofillRequest(slot, clean_text(body.get("username"), 128, "登录账号"), _flag(body, "submit", False), _flag(body, "auto_triggered", False))


def _decision(body: Row) -> tuple[bool, str | None, bool]:
    _only(body, "decision", "sha256", "accept_change")
    decision = body.get("decision")
    if decision not in ("trust", "reject"):
        raise invalid("decision 只能是 trust 或 reject。")
    trust = decision == "trust"
    return trust, clean_sha256(body.get("sha256")) if trust or body.get("sha256") else None, _flag(body, "accept_change", False)


def routes(browser: Callable[[], BrowserController], services: BrowserServices) -> list[tuple[str, str, Callable[..., Any]]]:
    """For ``web.HostApp``: method, path, and what is done with the body and the parts of the path."""
    def there() -> BrowserController:
        """Before the body is looked at: without a browser, no other fault matters."""
        found = browser()
        status = found.status()
        if not status["available"]:
            raise HostApiError(501, "EMBEDDED_BROWSER_UNAVAILABLE", status.get("reason") or NOT_HERE)
        return found

    def clean() -> BrowserController:
        """For what shows a tab or acts in one: nothing of what was open when the vault was locked."""
        found = there()
        services.ensure_clean()
        return found

    def close(_body: Row, tab_id: str) -> Row:
        there().close_tab(tab_id)
        return {"closed": True}

    def layout(body: Row) -> Row:
        found, wanted = there(), _layout(body)
        if wanted.visible:  # to hide it is always right
            services.ensure_clean()
        found.set_layout(wanted)
        return {"ok": True}

    def clear(_body: Row) -> Row:
        browser().clear_all()
        return {"cleared": True}

    tab = f"/browser/tabs/({TAB_ID})"
    return [
        ("GET", "/browser/status", lambda _body: browser().status()),
        ("GET", "/browser/tabs", lambda _body: browser().list_tabs()),
        ("POST", "/browser/tabs", lambda body: clean().open_tab(services.tab_request(body))),
        ("POST", tab + "/activate", lambda _body, tab_id: clean().activate(tab_id)),
        ("POST", tab + "/navigate", lambda body, tab_id: clean().navigate(tab_id, *_navigation(body))),
        ("POST", tab + "/close", close),
        ("POST", tab + "/autofill", lambda body, tab_id: clean().autofill(tab_id, _autofill(body))),
        ("POST", tab + "/tofu-decision", lambda body, tab_id: clean().tofu_decision(tab_id, *_decision(body))),
        ("POST", "/browser/layout", layout),
        ("POST", "/browser/clear-all", clear),
    ]
