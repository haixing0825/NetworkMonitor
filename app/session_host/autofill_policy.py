"""When a password may go into a login page, and how. Only rules and texts: nothing here knows a window or a browser.

``run_autofill`` is the whole way in its order; the browser of the platform gives it the facts and runs its scripts:

1. ``evaluate_autofill_gate`` with what the browser knows: vault, origin, redirects, certificate, plain HTTP, a click.
2. ``build_probe_js`` looks at the page, without a password; the gate is asked again, now with the form.
3. Only then the password is taken from the vault, and ``build_atomic_fill_js`` puts it in. That script looks at all of
   it once more in the page itself, in one go, so that nothing can change between the look and the writing.
4. ``judge_login`` says what became of it. That the page has changed is no success.

A password is sent at most once for one click, never where a captcha is asked for, and no other one is tried after it.
A captcha is known by its name; and whatever its name, any field beside account and password that wants to be typed in counts as one.
Only a button that is surely the one for the login is clicked. Without one the user does it.
Templates for the pages of vendors (``login_adapter``) are data: selectors and texts, compared and never run.
"""
from __future__ import annotations

import ipaddress
import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

Row = dict[str, Any]

# ---------------------------------------------------------------------- the ten states of the banner
VAULT_LOCKED, TLS_SELF_SIGNED_FIRST, TLS_FINGERPRINT_CHANGED = "VAULT_LOCKED", "TLS_SELF_SIGNED_FIRST", "TLS_FINGERPRINT_CHANGED"
HTTP_PLAINTEXT_WARN, DETECTING_FORM, FORM_UNRECOGNIZED = "HTTP_PLAINTEXT_WARN", "DETECTING_FORM", "FORM_UNRECOGNIZED"
FILLED_WAIT_SUBMIT, FILLED_WAIT_CAPTCHA = "FILLED_WAIT_SUBMIT", "FILLED_WAIT_CAPTCHA"
LOGIN_SUCCEEDED, LOGIN_FAILED_AUTH = "LOGIN_SUCCEEDED", "LOGIN_FAILED_AUTH"
BANNERS: dict[str, dict[str, str]] = {
    VAULT_LOCKED: {"level": "warning", "message": "保险箱已锁定，请解锁后再填充密码。"},
    TLS_SELF_SIGNED_FIRST: {"level": "warning", "message": "首次访问该设备的自签名证书，请核对指纹并确认信任后再填充密码。"},
    TLS_FINGERPRINT_CHANGED: {"level": "danger", "message": "高危警告：设备证书指纹已变化，已阻断自动填充。"},
    HTTP_PLAINTEXT_WARN: {"level": "warning", "message": "该页面使用 HTTP 明文传输，密码可能被同一网络中的人看到。"},
    DETECTING_FORM: {"level": "info", "message": "正在识别登录表单…"},
    FILLED_WAIT_SUBMIT: {"level": "info", "message": "账号和密码已填入，等待登录结果；如未自动提交，请点击页面上的登录按钮。"},
    FILLED_WAIT_CAPTCHA: {"level": "info", "message": "账号和密码已填入，请输入验证码后手动登录。"},
    LOGIN_SUCCEEDED: {"level": "success", "message": "登录成功。"},
    LOGIN_FAILED_AUTH: {"level": "danger", "message": "登录失败或无法确认结果，已停止，未尝试其他密码。请核对后再手动重试，以免账号被锁定。"},
    FORM_UNRECOGNIZED: {"level": "info", "message": "未能识别登录表单，请使用复制功能手动登录。"},
}

# ---------------------------------------------------------------------- how one state follows another
EVENTS = {
    "vault_locked": VAULT_LOCKED, "vault_unlocked": DETECTING_FORM, "tls_first_visit": TLS_SELF_SIGNED_FIRST, "tls_changed": TLS_FINGERPRINT_CHANGED,
    "tls_trusted": DETECTING_FORM, "http_blocked": HTTP_PLAINTEXT_WARN, "form_unrecognized": FORM_UNRECOGNIZED, "filled": FILLED_WAIT_SUBMIT,
    "captcha": FILLED_WAIT_CAPTCHA, "login_succeeded": LOGIN_SUCCEEDED, "confirmed_by_user": LOGIN_SUCCEEDED, "login_failed": LOGIN_FAILED_AUTH,
    "uncertain": LOGIN_FAILED_AUTH}
_HELD = frozenset({VAULT_LOCKED, TLS_SELF_SIGNED_FIRST, TLS_FINGERPRINT_CHANGED})  # left only by what puts them right
_WAITING = frozenset({FILLED_WAIT_SUBMIT, FILLED_WAIT_CAPTCHA})
_FREE = frozenset(BANNERS) - _HELD
_FROM = {
    "vault_locked": frozenset(BANNERS), "vault_unlocked": frozenset({VAULT_LOCKED}), "tls_first_visit": _FREE, "tls_changed": _FREE | {TLS_SELF_SIGNED_FIRST},
    "tls_trusted": frozenset({TLS_SELF_SIGNED_FIRST, TLS_FINGERPRINT_CHANGED}), "http_blocked": _FREE, "form_unrecognized": _FREE, "filled": frozenset({DETECTING_FORM}),
    "captcha": frozenset({DETECTING_FORM, FILLED_WAIT_SUBMIT}), "login_succeeded": _WAITING, "confirmed_by_user": _WAITING | {LOGIN_FAILED_AUTH},
    "login_failed": _WAITING, "uncertain": _WAITING}


class AutofillMachine:
    """One for each tab. An event that does not fit the state changes nothing."""

    def __init__(self) -> None:
        self.state = DETECTING_FORM
        self._submits = 0

    def begin(self) -> bool:
        """The user has clicked "fill in". False: something else has to be put right before."""
        self._submits = 0
        if self.state in _HELD:
            return False
        self.state, self._submits = DETECTING_FORM, 1
        return True

    def take_submit(self) -> bool:
        """The right to send the form, once for each click. To be taken before the script runs, not after."""
        if self._submits < 1 or self.state != DETECTING_FORM:
            return False
        self._submits = 0
        return True

    def reloaded(self) -> None:
        """The page was loaded again, or the tab came back: nothing is sent again."""
        self._submits = 0

    def apply(self, event: str) -> str:
        if event not in EVENTS:
            raise ValueError("no such event")
        if self.state in _FROM[event]:
            self.state = EVENTS[event]
        return self.state


# ---------------------------------------------------------------------- templates for login pages
class AdapterError(ValueError):
    """The text can be shown."""


MAX_TEXTS, MAX_TEXT, MAX_NAME = 20, 300, 100
_SELECTORS, _SIGNALS = ("username", "password", "submit", "captcha"), ("selector_present", "text_contains")
_KEYS = {"id", "name", "selectors", "allow_same_origin_iframe", "success", "failure"}
_SCRIPT = re.compile(r"<|\\|\beval\b|\bon[a-z]+\s*[*^$~|]?=|\b(?:function|settimeout|setinterval|import|fetch|require)\s*\(")
_SCRIPT_URL = re.compile(r"(?:java|vb|live)script:|data:(?:text|application|image)/")


def _called(word: str) -> str:
    return f'input:is([name*="{word}" i],[id*="{word}" i],[placeholder*="{word}" i])'


# Always added to those of a template, and one selector for each word: a template may have ``MAX_TEXTS`` of them.
_CAPTCHA = [
    *map(_called, ("captcha", "kaptcha", "yzm", "randcode", "validatecode", "validcode", "verifycode", "vcode", "checkcode", "authcode", "seccode")),
    # These are also in the names of accounts ("usercode").
    *(_called(word) + ':not([name*="user" i],[id*="user" i],[name*="account" i],[id*="account" i],[placeholder*="用户"],[placeholder*="账号"],[placeholder*="帐号"])'
      for word in ("code", "sms", "otp", "token")),
    'input:is([placeholder*="验证码"],[placeholder*="校验码"],[placeholder*="动态"],[placeholder*="口令"],[placeholder*="短信"],[placeholder*="令牌"])',
    'input[autocomplete="one-time-code"]', 'iframe[src*="captcha" i]']
_DEFAULTS = {
    "username": ['input[autocomplete="username"]', '#username', 'input[name="username" i]', 'input[name="user" i]', 'input[name="account" i]', 'input[name="loginname" i]',
                 'input[name*="user" i]', 'input[id*="user" i]', 'input[type="text"]', 'input:not([type])'],
    "password": ['input[type="password"]'],
    # After these comes a button that says so (``_FORM_JS``). Never just any button.
    "submit": ['button[type="submit"]', 'input[type="submit"]', 'button:is([id*="login" i],[name*="login" i])', 'input[type="button"]:is([id*="login" i],[name*="login" i])'],
    "captcha": _CAPTCHA}


def _checked_text(value: Any, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AdapterError("登录模板中的文字为空、过长或类型不正确。")
    plain = unicodedata.normalize("NFKC", value)
    if re.search(r"[\x00-\x1f\x7f]", value) or re.search(r"\bFunction\b", plain) or _SCRIPT.search(plain.casefold()) or _SCRIPT_URL.search(re.sub(r"\s", "", plain.casefold())):
        raise AdapterError("登录模板只能包含选择器和文字，不能包含脚本。")
    return value


def _checked_texts(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_TEXTS:
        raise AdapterError("登录模板的列表格式不正确或过长。")
    return [_checked_text(text) for text in value]


def _checked_group(value: Any, names: tuple[str, ...], defaults: dict[str, list[str]]) -> dict[str, list[str]]:
    if not isinstance(value, dict) or set(value) - set(names):
        raise AdapterError("登录模板中有不支持的字段。")
    return {name: _checked_texts(value[name]) if name in value else list(defaults.get(name, ())) for name in names}


def validate_adapter_config(config: Any) -> Row:
    """The template with all its fields. Raises ``AdapterError`` for whatever is not known, script or not."""
    if not isinstance(config, dict) or set(config) - _KEYS:
        raise AdapterError("登录模板中有不支持的字段。")
    if not isinstance(config.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,80}", config["id"]):
        raise AdapterError("登录模板的编号不正确。")
    iframe = config.get("allow_same_origin_iframe", False)
    if type(iframe) is not bool:
        raise AdapterError("allow_same_origin_iframe 只能是 true 或 false。")
    return {"id": config["id"], "name": _checked_text(config.get("name", config["id"]), MAX_NAME), "selectors": _checked_group(config.get("selectors", {}), _SELECTORS, _DEFAULTS),
            "allow_same_origin_iframe": iframe, "success": _checked_group(config.get("success", {}), _SIGNALS, {}),
            "failure": _checked_group(config.get("failure", {}), _SIGNALS, {})}


_LOGGED_IN = ['[id*="logout" i]', 'a[href*="logout" i]', '[class*="logout" i]', '[title="注销"]', '[title="退出"]']
_REFUSED = ["用户名或密码错误", "用户名或密码不正确", "账号或密码错误", "密码错误", "用户已被锁定", "账号已被锁定", "验证码错误", "Invalid username or password", "Incorrect username or password"]


def _vendor(adapter_id: str, name: str, username: list[str], password: list[str], submit: list[str]) -> Row:
    """What is said here of a vendor's page comes first; the general rules follow, for releases that look different."""
    return {"id": adapter_id, "name": name, "success": {"selector_present": _LOGGED_IN}, "failure": {"text_contains": _REFUSED},
            "selectors": {"username": [*username, *_DEFAULTS["username"]], "password": [*password, *_DEFAULTS["password"]], "submit": [*submit, *_DEFAULTS["submit"]]}}


# The vendors' selectors are from what their pages usually look like; no real device was at hand to try them on.
BUILTIN_ADAPTERS: dict[str, Row] = {config["id"]: validate_adapter_config(config) for config in (
    {"id": "generic_password", "name": "通用账号密码表单"},
    {"id": "generic_captcha", "name": "通用验证码表单"},
    _vendor("huawei_usg", "华为 USG 防火墙", ["#user_name"], ["#user_password"], ["#login_button", "#btn_login"]),
    _vendor("h3c_secpath", "华三 SecPath 防火墙", ["#user_name"], ["#password"], ["#login_button"]),
    _vendor("sangfor_af", "深信服 AF 防火墙", ["#user"], ["#password"], ["#button", "#login-btn"]),
    _vendor("qianxin_wangshen", "奇安信网神防火墙", ['input[name="admin_name"]'], ['input[name="admin_pwd"]'], ["#login"]),
    _vendor("topsec", "天融信防火墙", ['input[name="name"]'], ['input[name="passwd"]'], ["#login"]),
    _vendor("hillstone", "山石网科防火墙", ['input[name="userName"]'], ['input[name="password"]'], ["#login"]),
)}

# ---------------------------------------------------------------------- the gate
CERT_TRUSTED, CERT_PINNED, CERT_FIRST_VISIT, CERT_CHANGED, CERT_UNKNOWN = "trusted", "pinned", "first_visit", "cert_changed", "unknown"
FRAME_TOP, FRAME_SAME_ORIGIN, FRAME_CROSS_ORIGIN = "top", "same_origin", "cross_origin"


def origin_of(url: Any) -> str:
    """As ``location.origin`` writes it. Raises ``ValueError`` for all but plain http and https addresses."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("not an address")
    parts = urlsplit(url)
    host, port = parts.hostname, parts.port
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc or port == 0:
        raise ValueError("not an address")
    try:
        address = ipaddress.ip_address(host)
        host = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9._\-]+", host):
            raise ValueError("not an address") from None
    return f"{parts.scheme}://{host}" + ("" if port in (None, {"http": 80, "https": 443}[parts.scheme]) else f":{port}")


def _same_origin(url: Any, origin: str) -> bool:
    try:
        return origin_of(url) == origin
    except ValueError:
        return False


def classify_certificate(pinned: str | None, seen: str, *, system_trusted: bool) -> str:
    """``pinned`` and ``seen``: SHA-256 in hex. Where something is pinned, only that counts, whoever has signed another."""
    if not seen:
        return CERT_UNKNOWN
    if pinned:
        return CERT_PINNED if pinned.lower() == seen.lower() else CERT_CHANGED
    return CERT_TRUSTED if system_trusted else CERT_FIRST_VISIT


@dataclass(frozen=True)
class GateContext:
    """What the browser and the ledger know at this moment."""

    vault_unlocked: bool
    expected_origin: str  # of the endpoint in the ledger
    actual_url: str  # of the page that is there now
    redirect_chain: tuple[str, ...] = ()  # all addresses since the tab went there
    cert_state: str = CERT_UNKNOWN  # ``classify_certificate``
    allow_http_autofill: bool = False  # of the endpoint in the ledger
    user_triggered: bool = False


@dataclass(frozen=True)
class FormSnapshot:
    """What ``build_probe_js`` has found."""

    password_fields: int
    username_fields: int
    same_origin_action: bool
    captcha: bool
    frame: str = FRAME_TOP

    @classmethod
    def of(cls, answer: Any) -> FormSnapshot | None:
        """None if the script has refused, or its answer is not what we have written."""
        if not isinstance(answer, dict) or answer.get("ok") is not True:
            return None
        values = [answer.get(name) for name in ("password_fields", "username_fields", "same_origin_action", "captcha", "frame")]
        return cls(*values) if [type(value) for value in values] == [int, int, bool, bool, str] else None  # type: ignore[arg-type]


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    state: str
    code: str = "OK"
    message: str = ""
    warnings: tuple[str, ...] = ()
    origin: str = ""
    allow_http: bool = False


def evaluate_autofill_gate(context: GateContext, adapter: Row, form: FormSnapshot | None = None) -> GateDecision:
    """``form`` None: the page has not been looked at yet, and the rest is judged."""
    def no(state: str, code: str, message: str = "") -> GateDecision:
        return GateDecision(False, state, code, message or BANNERS[state]["message"], warnings)

    warnings: tuple[str, ...] = ()
    if context.vault_unlocked is not True:
        return no(VAULT_LOCKED, "VAULT_LOCKED")
    try:
        origin = origin_of(context.expected_origin)
    except ValueError:
        return no(FORM_UNRECOGNIZED, "ORIGIN_MISMATCH", "台账中的登录地址不是有效的网页地址，未填充密码。")
    # 4 before 1: a certificate that has changed is what the user must hear of first.
    if origin.startswith("https:") and context.cert_state == CERT_CHANGED:
        return no(TLS_FINGERPRINT_CHANGED, "CERT_CHANGED")
    if not _same_origin(context.actual_url, origin):  # 1
        return no(FORM_UNRECOGNIZED, "ORIGIN_MISMATCH", "当前页面的协议、地址或端口与台账中的登录地址不一致，未填充密码。")
    if not all(_same_origin(url, origin) for url in context.redirect_chain):  # 2
        return no(FORM_UNRECOGNIZED, "CROSS_ORIGIN_REDIRECT", "页面经过了其他地址的跳转，未填充密码。")
    allow_http = context.allow_http_autofill is True
    if origin.startswith("http:"):  # 3
        warnings = (HTTP_PLAINTEXT_WARN,)
        if not allow_http:
            return no(HTTP_PLAINTEXT_WARN, "HTTP_AUTOFILL_DISABLED", "该设备使用 HTTP 明文登录，默认不自动填充；如确需使用，请在台账中为此入口单独开启。")
    elif context.cert_state not in (CERT_TRUSTED, CERT_PINNED):  # 4
        return no(TLS_SELF_SIGNED_FIRST, "CERT_NOT_TRUSTED")
    if context.user_triggered is not True:  # 7
        return no(DETECTING_FORM, "USER_ACTION_REQUIRED", "请点击“填充密码”后再填充。")
    if form is not None:
        if form.frame not in (FRAME_TOP, FRAME_SAME_ORIGIN):  # 5
            return no(FORM_UNRECOGNIZED, "CROSS_ORIGIN_IFRAME", "登录表单在其他来源的内嵌页面中，未填充密码。")
        if form.frame == FRAME_SAME_ORIGIN and adapter.get("allow_same_origin_iframe") is not True:
            return no(FORM_UNRECOGNIZED, "IFRAME_NOT_ALLOWED", "登录表单在内嵌页面中，当前登录模板不允许填充。")
        if form.password_fields != 1 or form.username_fields != 1 or form.same_origin_action is not True:  # 6
            return no(FORM_UNRECOGNIZED, "FORM_UNRECOGNIZED")
    return GateDecision(True, HTTP_PLAINTEXT_WARN if warnings else DETECTING_FORM, warnings=warnings, origin=origin, allow_http=allow_http)


# ---------------------------------------------------------------------- the scripts
_COMMON_JS = r"""
  function out(ok, code, more) { var r = {ok: ok, code: code, submitted: false}; for (var k in more || {}) { r[k] = more[k]; } return r; }
  if (location.origin !== c.origin) { return out(false, "ORIGIN_MISMATCH"); }
  if (window.top !== window.self) { return out(false, "NOT_TOP_DOCUMENT"); }
  if (location.protocol !== "https:" && !c.http) { return out(false, "HTTP_AUTOFILL_DISABLED"); }
  var docs = [document];
  if (c.iframes) {
    document.querySelectorAll("iframe,frame").forEach(function (f) {
      try { if (f.contentWindow.location.origin === c.origin && f.contentDocument) { docs.push(f.contentDocument); } } catch (e) { /* of another origin */ }
    });
  }
  function visible(e) {
    var box = e.getBoundingClientRect();
    if (box.width < 2 || box.height < 2) { return false; }
    for (var n = e; n && n.nodeType === 1; n = n.parentElement) {
      var s = n.ownerDocument.defaultView.getComputedStyle(n);
      if (s.display === "none" || parseFloat(s.opacity) < 0.05 || n === e && s.visibility !== "visible") { return false; }
    }
    return true;
  }
  function find(root, selector) {
    try { return Array.prototype.filter.call(root.querySelectorAll(selector), visible); } catch (e) { return []; }
  }
  function any(selectors) { return docs.some(function (d) { return selectors.some(function (s) { return find(d, s).length > 0; }); }); }
"""
_FORM_JS = r"""
  function same(value, base) { try { return new URL(value, base).origin === c.origin; } catch (e) { return false; } }
  function one(root, selectors, fits) {
    for (var i = 0; i < selectors.length; i++) {
      var found = find(root, selectors[i]).filter(fits);
      if (found.length === 1) { return found[0]; }
    }
    return null;
  }
  function usable(e) { return !e.disabled && !e.readOnly; }
  function typed(e) { return e.tagName === "INPUT" && !/^(hidden|checkbox|radio|submit|button|reset|image)$/.test((e.getAttribute("type") || "").toLowerCase()); }
  function fits(e, selectors) { return selectors.some(function (s) { try { return e.matches(s); } catch (x) { return false; } }); }
  function asks(e) { return fits(e, c.captcha) || (typed(e) || e.tagName === "IFRAME") && fits(e, c.codes); }
  function owner(e) { return e.form === undefined ? e.closest("form") : e.form; }
  var passwords = [];
  docs.forEach(function (d) { passwords = passwords.concat(find(d, 'input[type="password"]')); });
  var pw = passwords.length === 1 && usable(passwords[0]) && c.password.some(function (s) { try { return passwords[0].matches(s); } catch (e) { return false; } }) ? passwords[0] : null;
  var doc = pw && pw.ownerDocument, form = pw && pw.closest("form"), root = form || doc;
  var user = pw && one(root, c.username, function (e) { return e !== pw && e.tagName === "INPUT" && /^(text|email|tel|)$/.test((e.getAttribute("type") || "").toLowerCase()) && usable(e) && !asks(e); });
  function challenge() {
    var named = [], others = [], rest = [];
    docs.forEach(function (d) {
      var there = [];
      ["input,iframe"].concat(c.captcha).forEach(function (s) { there = there.concat(find(d, s)); });
      there.forEach(function (e) {
        if (e === pw || e === user) { return; }
        if (asks(e)) { (typed(e) ? named : rest).push(e); } else if (typed(e) && pw && d === doc && (!form || e.form === form || form.contains(e))) { others.push(e); }
      });
    });
    return named.concat(others, rest)[0] || null;  // the first to be typed in, for the keyboard
  }
  function label(e) { return (e.tagName === "INPUT" ? e.value : e.textContent).replace(/\s+/g, " ").trim(); }
  function clickable(e) {
    return !e.disabled && owner(e) === form && !/forg[eo]t|reset|regist|cancel|help|忘记|找回|重置|注册|取消|帮助/i.test([e.id, e.getAttribute("name"), label(e)].join(" "));
  }
  function button() {
    var found = one(root, c.button, clickable);
    if (found) { return found; }
    found = find(root, 'button,input[type="button"],[role="button"]').filter(function (e) { return clickable(e) && /^((立即|安全)?登 ?[录陆入](系统)?|log ?in|sign ?in|submit)$/i.test(label(e)); });
    return found.length === 1 ? found[0] : null;
  }
  var action = !!pw;
  if (form) {
    var to = form.getAttribute("action");
    action = to && to.trim() ? same(to, doc.baseURI) : same(doc.URL);
    form.querySelectorAll("[formaction]").forEach(function (e) { action = action && same(e.getAttribute("formaction"), doc.baseURI); });
  }
"""
_PROBE_JS = r"""
  return out(true, "FORM_FOUND", {password_fields: passwords.length === 1 && !pw ? 0 : passwords.length, username_fields: user ? 1 : 0, same_origin_action: action,
    captcha: !!challenge(), frame: pw && doc !== document ? "same_origin" : "top"});
"""
_FILL_JS = r"""
  if (!pw || !user || !action) { return out(false, "FORM_UNRECOGNIZED"); }
  function put(e, value) {
    var view = e.ownerDocument.defaultView;
    e.focus();
    Object.getOwnPropertyDescriptor(view.HTMLInputElement.prototype, "value").set.call(e, value);
    e.dispatchEvent(new view.Event("input", {bubbles: true}));
    e.dispatchEvent(new view.Event("change", {bubbles: true}));
  }
  put(user, c.user);
  if (location.origin !== c.origin || !pw.isConnected || pw.ownerDocument !== doc || pw.closest("form") !== form) { return out(false, "PAGE_CHANGED"); }
  put(pw, c.secret);
  var asked = challenge();
  if (asked) { asked.focus(); return out(true, "WAIT_CAPTCHA"); }
  if (!c.submit) { return out(true, "FILLED"); }
  var login = button();
  if (!login) { return out(true, "FILLED"); }
  login.click();
  return out(true, "SUBMITTED", {submitted: true});
"""
_OUTCOME_JS = r"""
  function says(texts) {
    return docs.some(function (d) { var t = d.body ? d.body.innerText : ""; return texts.some(function (x) { return t.indexOf(x) >= 0; }); });
  }
  return out(true, "OUTCOME", {success_signal: any(c.good.selector_present) || says(c.good.text_contains), failure_signal: any(c.bad.selector_present) || says(c.bad.text_contains),
    password_visible: any(['input[type="password"]'])});
"""


def _script(steps: str, values: Row) -> str:
    """An expression whose value is the answer. All that varies is data in one JSON literal."""
    data = json.dumps(values, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c")
    return f'(function (c) {{ "use strict"; try {{{steps}}} catch (e) {{ return {{ok: false, code: "SCRIPT_ERROR", submitted: false}}; }} }})({data})'


def _common(adapter: Row, origin: str, allow_http: bool) -> Row:
    selectors = adapter["selectors"]
    return {"origin": origin, "http": allow_http, "iframes": adapter["allow_same_origin_iframe"], "username": selectors["username"], "password": selectors["password"],
            "button": selectors["submit"], "captcha": [selector for selector in selectors["captcha"] if selector not in _CAPTCHA], "codes": _CAPTCHA}  # no template can switch these off


def build_probe_js(adapter: Row, expected_origin: str, *, allow_http: bool = False) -> str:
    """Looks and changes nothing. The answer is for ``FormSnapshot.of``."""
    return _script(_COMMON_JS + _FORM_JS + _PROBE_JS, _common(adapter, origin_of(expected_origin), allow_http))


def build_atomic_fill_js(decision: GateDecision, adapter: Row, username: str, password: str, *, submit: bool) -> str:
    """The only text here that holds a password: not to be logged. ``submit``: only with ``AutofillMachine.take_submit``."""
    if not decision.allowed or not decision.origin:
        raise ValueError("the gate is closed")
    return _script(_COMMON_JS + _FORM_JS + _FILL_JS,
                   {**_common(adapter, decision.origin, decision.allow_http), "user": username, "secret": password, "submit": submit is True})


def build_outcome_js(adapter: Row, expected_origin: str) -> str:
    """For ``Observation``. It reads no field, so plain HTTP does not matter."""
    return _script(_COMMON_JS + _OUTCOME_JS, {**_common(adapter, origin_of(expected_origin), True), "good": adapter["success"], "bad": adapter["failure"]})


# ---------------------------------------------------------------------- what became of it
@dataclass(frozen=True)
class Observation:
    success_signal: bool = False
    failure_signal: bool = False
    password_visible: bool = False
    navigated: bool = False
    timed_out: bool = False
    same_origin: bool = True


def judge_login(seen: Observation) -> str | None:
    """The event for ``AutofillMachine.apply``, None as long as nothing is certain. ``navigated`` alone says nothing."""
    if not seen.same_origin:
        return "uncertain"
    if seen.failure_signal:
        return "login_failed"
    if seen.success_signal and not seen.password_visible:
        return "login_succeeded"
    return "uncertain" if seen.timed_out else None


@dataclass(frozen=True)
class AutofillResult:
    state: str
    code: str
    message: str
    warnings: tuple[str, ...] = ()
    submitted: bool = False
    move_focus: bool = False  # give the keyboard to the page (WebView2: MoveFocus), for the captcha

    def to_dict(self) -> Row:
        return {"state": self.state, "code": self.code, "message": self.message, "warnings": list(self.warnings), "submitted": self.submitted, "move_focus": self.move_focus}


_BLOCKED = {VAULT_LOCKED: "vault_locked", TLS_SELF_SIGNED_FIRST: "tls_first_visit", TLS_FINGERPRINT_CHANGED: "tls_changed", HTTP_PLAINTEXT_WARN: "http_blocked",
            FORM_UNRECOGNIZED: "form_unrecognized"}


def run_autofill(machine: AutofillMachine, context: Callable[[], GateContext], adapter: Row, credential: Callable[[], tuple[str, str]],
                 run_script: Callable[[str], Any], *, submit: bool) -> AutofillResult:
    """For one click of the user. ``context`` is asked each time anew. ``credential``: account and password, asked only when
    all is well. ``run_script``: runs it in the top document and gives back its value, None if there is none."""
    warnings: tuple[str, ...] = ()

    def done(event: str, code: str, message: str = "", *, submitted: bool = False) -> AutofillResult:
        state = machine.apply(event) if event else machine.state
        return AutofillResult(state, code, message or BANNERS[state]["message"], warnings, submitted, state == FILLED_WAIT_CAPTCHA)

    if not machine.begin():
        return done("", machine.state)
    decision = evaluate_autofill_gate(context(), adapter)
    if decision.allowed:
        form = FormSnapshot.of(run_script(build_probe_js(adapter, decision.origin, allow_http=decision.allow_http)))
        if form is None:
            return done("form_unrecognized", "FORM_UNRECOGNIZED")
        decision = evaluate_autofill_gate(context(), adapter, form)
    warnings = decision.warnings
    if not decision.allowed:
        return done(_BLOCKED.get(decision.state, ""), decision.code, decision.message)
    username, password = credential()
    sending = submit is True and not form.captcha and machine.take_submit()
    answer = run_script(build_atomic_fill_js(decision, adapter, username, password, submit=sending))
    if not isinstance(answer, dict) or type(answer.get("ok")) is not bool:
        if not sending:
            return done("form_unrecognized", "RESULT_UNKNOWN")
        machine.apply("filled")  # it may have been sent: so it counts as sent
        return done("uncertain", "RESULT_UNKNOWN", submitted=True)
    if not answer["ok"]:
        return done("form_unrecognized", str(answer.get("code")))
    if answer.get("code") == "WAIT_CAPTCHA":
        return done("captcha", "WAIT_CAPTCHA")
    return done("filled", "SUBMITTED" if answer.get("submitted") is True else "FILLED", submitted=answer.get("submitted") is True)
