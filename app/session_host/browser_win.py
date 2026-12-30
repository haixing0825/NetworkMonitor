"""Windows session browser. Only the STA owns the native objects.

HTTP workers can wait for the STA. The reverse is forbidden (vault lock).
Generators on the STA yield incomplete .NET tasks to the WinForms message loop.
"""
from __future__ import annotations

import atexit
import base64
import ctypes
import hashlib
import importlib.util
import json
import logging
import os
import platform
import shutil
import stat
import sys
import tempfile
import threading
import time
import types
import uuid
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import autofill_policy as policy
from .browser_contract import (
    AutofillRequest, BrowserController, BrowserServices, BrowserUnavailable, Layout,
    TabRequest, clean_url, tab_not_found,
)
from .errors import HostApiError, invalid
from .trust_store import clean_sha256, host_port_of

_DLL_HANDLES = []
_log = logging.getLogger("network_monitor.session_host")


def _unavailable():
    return HostApiError(503, "EMBEDDED_BROWSER_UNAVAILABLE", "内置浏览器暂时不可用，请稍后重试。")


def _runtime():
    import clr

    arch = "x86" if sys.maxsize < 2**32 else "arm64" if platform.machine().lower() == "arm64" else "x64"
    roots = []
    if hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
        roots.extend((base / "webview/lib", base))
    spec = importlib.util.find_spec("webview")
    if spec and spec.origin:
        roots.append(Path(spec.origin).parent / "lib")
    for lib in roots:
        if not (lib / "Microsoft.Web.WebView2.Core.dll").is_file():
            continue
        for native in (lib / f"runtimes/win-{arch}/native", lib):
            if (native / "WebView2Loader.dll").is_file():
                _DLL_HANDLES.extend(os.add_dll_directory(str(p)) for p in {native, lib})
                for name in ("System.Windows.Forms", "System.Drawing"):
                    clr.AddReference(name)
                for name in ("Core", "WinForms"):
                    clr.AddReference(str(lib / f"Microsoft.Web.WebView2.{name}.dll"))
                import Microsoft.Web.WebView2.Core as web
                import System
                import System.Drawing as drawing
                import System.Windows.Forms as forms

                return types.SimpleNamespace(sys=System, drawing=drawing, forms=forms, web=web)
    raise BrowserUnavailable("找不到 WebView2 组件或加载器，请修复安装。")


def _memory_mb():
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total", ctypes.c_uint64), ("free", ctypes.c_uint64), ("other", ctypes.c_uint64 * 5)]

    info = MemoryStatus()
    info.length = ctypes.sizeof(info)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
        raise ctypes.WinError()
    return info.total >> 20, info.free >> 20


def _place(url):
    parts = urlsplit(url)
    return host_port_of(parts.hostname, parts.port or 443)


@dataclass(eq=False)
class _Tab:
    request: TabRequest
    url: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    machine: policy.AutofillMachine = field(default_factory=policy.AutofillMachine)
    handlers: list = field(default_factory=list)
    chain: list = field(default_factory=list)
    title: str = ""
    warning: str | None = None
    cert: dict | None = None
    pending: tuple | None = None
    deciding: bool = False
    controller: Any = None
    profile: Any = None
    picture: Any = None
    loading: bool = True
    busy: bool = False
    restoring: bool = False
    dirty: bool = False
    downloading: bool = False
    idle: float = field(default_factory=time.monotonic)
    navigation: int = 0
    navigation_id: int = 0
    capture: int = 0
    frozen: bool = False
    result: policy.AutofillResult | None = None

    @property
    def name(self):
        return "nm" + self.id

    @property
    def core(self):
        return self.controller.CoreWebView2

    def bind(self, source, event, handler):
        def guarded(sender, args):
            try:
                handler(args)
            except Exception:
                # Never unwind Python exceptions through a native event dispatcher.
                self.warning = "浏览器事件处理失败，请重新加载。"

        hook = getattr(source, event)
        hook += guarded
        self.handlers.append((source, event, guarded))
        return guarded

    def row(self, active):
        state = self.machine.state
        result = self.result if self.result and self.result.state == state else None
        banner = dict(policy.BANNERS[state], state=state, code=state, warnings=[])
        if result:
            banner.update(code=result.code, message=result.message, warnings=list(result.warnings))
        cert = self.cert.copy() if self.cert else None
        return dict(tab_id=self.id, asset_id=self.request.asset_id, endpoint_id=self.request.endpoint_id,
                    profile_name=self.name, url=self.url, title=self.title or self.request.asset_name,
                    active=active == self.id, loading=self.loading, banner=banner, banner_state=state,
                    banner_message=banner["message"], certificate=cert, cert_info=cert, warning=self.warning)


class _Browser:
    def __init__(self, services, *, memory_probe=_memory_mb, suspend_after=300, release_after=1800):
        self.services = services
        self.memory_probe = memory_probe
        self.suspend_after, self.release_after = suspend_after, release_after
        self.tabs = {}
        self._visible = set()
        self.active = None
        self.layout = Layout(0, 0, 0, 0, False, 1)
        self.parent = 0
        self.env = self.root = None
        self._owner = None
        self._stale_roots = set()
        self.jobs = []
        self.creating = 0
        self.clearing = False
        self.epoch = 0
        self.pins = {}
        self.next_sweep = 0
        self.ready = Future()
        self.rt = _runtime()
        self._sweep_orphans()
        threads = self.rt.sys.Threading
        self.thread = threads.Thread(threads.ThreadStart(self._main))
        self.thread.SetApartmentState(threads.ApartmentState.STA)
        self.thread.IsBackground = True
        self.thread.Start()
        self.ready.result(10)
        # CreateAsync is retryable. Keep the dispatcher alive on a transient
        # failure so the next open can retry instead of installing a null browser.
        try:
            self._call(self._environment)
        except HostApiError as exc:
            if exc.code != "EMBEDDED_BROWSER_UNAVAILABLE":
                self.shutdown()
                raise
        atexit.register(self.shutdown)

    def _main(self):
        try:
            user = ctypes.windll.user32
            if hasattr(user, "SetThreadDpiAwarenessContext"):
                user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor V2
            forms = self.rt.forms
            self.version = self.rt.web.CoreWebView2Environment.GetAvailableBrowserVersionString(None)
            # Only the presentation form is parented to the desktop process.
            # Its HWND can disappear at any time, including just before a vault lock.
            self.dispatcher = forms.Control()
            self.dispatcher.CreateControl()
            self._new_form()
            self.timer = forms.Timer()
            self.timer.Interval = 10
            self.tick = self._tick
            self.timer.Tick += self.tick
            self.timer.Start()
            self.ready.set_result(True)
            forms.Application.Run()
            self.timer.Stop()
            self.timer.Tick -= self.tick
            self.timer.Dispose()
            self.form.Dispose()
            self.dispatcher.Dispose()
        except Exception as exc:
            if not self.ready.done():
                self.ready.set_exception(exc)

    def _new_form(self):
        forms = self.rt.forms
        form = forms.Form()
        form.FormBorderStyle = getattr(forms.FormBorderStyle, "None")
        form.AutoScaleMode = getattr(forms.AutoScaleMode, "None")
        form.StartPosition = forms.FormStartPosition.Manual
        form.ShowInTaskbar = False
        form.ControlBox = False
        self.hwnd = form.Handle
        self.form = form

    def _form_alive(self):
        return (not self.form.IsDisposed and self.form.IsHandleCreated
                and ctypes.windll.user32.IsWindow(ctypes.c_void_p(self.hwnd.ToInt64())))

    def _ensure_form(self):
        if self._form_alive():
            return
        self.parent = 0
        for tab in self.tabs.values():
            self._dispose(tab)
        with suppress(Exception):
            self.form.Dispose()
        try:
            self._new_form()
        except Exception as exc:
            raise _unavailable() from exc

    def _call(self, fn, *args, timeout=15):
        future = Future()

        def invoke():
            nonlocal args
            if future.cancelled():
                return
            try:
                value = fn(*args)
                if isinstance(value, types.GeneratorType):
                    self._step(value, future)
                else:
                    future.set_result(value)
            except Exception as exc:
                if not future.done():
                    future.set_exception(exc)
            finally:
                args = ()  # release dispatch arguments, including any short-lived script

        try:
            self.dispatcher.BeginInvoke(self.rt.sys.Action(invoke))
        except Exception as exc:
            raise _unavailable() from exc
        try:
            return future.result(timeout)
        except (FutureTimeoutError, TimeoutError, BrowserUnavailable) as exc:
            future.cancel()
            raise _unavailable() from exc

    def _step(self, gen, future, task=None):
        try:
            if future.cancelled():
                gen.close()
                return
            try:
                value = task.GetAwaiter().GetResult() if task is not None else None
            except Exception as exc:
                wait = gen.throw(exc)
            else:
                wait = gen.send(value)
            self.jobs.append((wait, gen, future))
        except StopIteration as done:
            if not future.done():
                future.set_result(done.value)
        except Exception as exc:
            if not future.done():
                future.set_exception(exc)

    def _tick(self, *_):
        jobs, self.jobs = self.jobs, []
        for task, gen, future in jobs:
            if future.cancelled() or task is None or task.IsCompleted:
                self._step(gen, future, task)
            else:
                self.jobs.append((task, gen, future))
        now = time.monotonic()
        if now >= self.next_sweep and not self.clearing:
            self.next_sweep = now + min(10, max(.1, self.suspend_after / 2))
            for tab in list(self.tabs.values()):
                self._step(self._idle(tab, now), Future())

    def _sweep_orphans(self):
        with suppress(OSError):
            for path in Path(tempfile.gettempdir()).glob("nm-webview-*"):
                if path.is_dir():
                    self._stale_roots.add(path)
        self._retry_stale()

    def _retry_stale(self):
        for path in self._stale_roots.copy():
            try:
                # Windows denies deletion while another host holds the marker open.
                if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    self._stale_roots.discard(path)
                    continue
                (path / ".owner").unlink(missing_ok=True)
                shutil.rmtree(path)
            except FileNotFoundError:
                if path.exists():
                    continue
            except OSError:
                continue
            self._stale_roots.discard(path)

    def _detach_root(self):
        root, self.root = self.root, None
        if self._owner:
            self._owner.close()
            self._owner = None
        if root:
            self._stale_roots.add(root)
        return root

    def _environment(self):
        epoch = self.epoch
        while self.env is None and self.root is not None and self.creating:
            yield None
        if self.clearing or epoch != self.epoch:
            raise _unavailable()
        if self.env is None:
            self._retry_stale()
            if self.root is not None:
                raise _unavailable()
            self.creating += 1
            root = None
            try:
                root = self.root = Path(tempfile.mkdtemp(prefix="nm-webview-"))
                self._owner = (root / ".owner").open("xb")
                opts = self.rt.web.CoreWebView2EnvironmentOptions()
                opts.AdditionalBrowserArguments = "--disable-background-networking --disable-sync --no-first-run"
                env = yield self.rt.web.CoreWebView2Environment.CreateAsync(None, str(root), opts)
                if epoch != self.epoch or self.clearing or root != self.root or env is None:
                    raise _unavailable()
                self.env = env
            except HostApiError:
                raise
            except Exception as exc:
                _log.warning("浏览器环境初始化失败（%s）", type(exc).__name__)
                raise _unavailable() from exc
            finally:
                self.creating -= 1
                if self.env is None and self.root == root:
                    self._detach_root()
                    self._retry_stale()

    def _limits(self):
        total, free = self.memory_probe()
        return (8, 12, free) if total <= 10240 else (12, 20, free)

    def status(self):
        soft, hard, free = self._limits()
        return self._call(lambda: dict(available=True, engine="webview2", engine_version=self.version,
                                      reason=None, tabs_count=len(self.tabs), active_tab_id=self.active,
                                      split_mode=len(self._panes()) > 1, free_memory_mb=free,
                                      soft_limit=soft, hard_limit=hard))

    def list_tabs(self):
        return self._call(lambda: dict(items=[t.row(self.active) for t in self.tabs.values()],
                                       active_tab_id=self.active))

    def _tab(self, key):
        if key not in self.tabs:
            raise tab_not_found()
        return self.tabs[key]

    def open_tab(self, request: TabRequest):
        clean_url(request.url)
        return self._call(self._open, request, self._limits())

    def _open(self, request, limits):
        if self.clearing:
            raise HostApiError(409, "BROWSER_CLEARING", "正在清理登录会话。")
        for tab in self.tabs.values():
            if (tab.request.asset_id, tab.request.endpoint_id) == (request.asset_id, request.endpoint_id):
                return (yield from self._activate(tab.id))
        soft, hard, free = limits
        if free < 1024:
            raise HostApiError(507, "LOW_MEMORY_BLOCKED", "可用内存不足 1 GB，请使用系统浏览器打开。")
        if len(self.tabs) >= hard:
            raise HostApiError(429, "TAB_LIMIT_REACHED", "已达标签页上限，请先关闭部分标签页。")
        tab = _Tab(request, request.url)
        if len(self.tabs) >= soft:
            tab.warning = "标签页较多，建议关闭不使用的页面以节省内存。"
        self.tabs[tab.id] = tab
        try:
            yield from self._environment()
            return (yield from self._activate(tab.id))
        except (Exception, GeneratorExit):
            if self.tabs.pop(tab.id, None):
                self._dispose(tab)
            raise

    def _restore(self, tab, *, navigate=True):
        while tab.restoring:
            yield None
        self._tab(tab.id)
        self._ensure_form()
        if self.env is None:
            yield from self._environment()
            self._tab(tab.id)
        if tab.controller is not None:
            if tab.core.IsSuspended and navigate:
                tab.core.Resume()
            return
        tab.restoring = True
        self.creating += 1
        try:
            opts = self.env.CreateCoreWebView2ControllerOptions()
            opts.ProfileName = tab.name
            opts.IsInPrivateModeEnabled = True
            form = self.form
            ctrl = yield self.env.CreateCoreWebView2ControllerAsync(self.hwnd, opts)
            if tab.id not in self.tabs:
                ctrl.Close()
                raise tab_not_found()
            if form is not self.form or not self._form_alive():
                ctrl.Close()
                raise _unavailable()
            tab.controller = ctrl
            ctrl.IsVisible = False
            ctrl.AllowExternalDrop = False
            tab.profile = tab.core.Profile
            tab.profile.DefaultDownloadFolderPath = str(self.root)
            settings = tab.core.Settings
            settings.AreDevToolsEnabled = settings.AreDefaultContextMenusEnabled = False
            settings.AreBrowserAcceleratorKeysEnabled = settings.AreHostObjectsAllowed = False
            settings.IsPasswordAutosaveEnabled = settings.IsGeneralAutofillEnabled = False
            settings.IsBuiltInErrorPageEnabled = settings.AreDefaultScriptDialogsEnabled = False
            self._events(tab)
            if navigate:
                tab.loading = True
                tab.core.Navigate(tab.url)
        except HostApiError:
            raise
        except Exception as exc:
            self._dispose(tab)
            raise _unavailable() from exc
        finally:
            tab.restoring = False
            self.creating -= 1

    def activate(self, tab_id):
        return self._call(self._activate, tab_id)

    def _activate(self, key):
        tab = self._tab(key)
        yield from self._restore(tab)
        self.active = key
        for other in self._panes()[1:]:
            yield from self._restore(other)
        self._arrange()
        return tab.row(self.active)

    def navigate(self, tab_id, action, url=None):
        if action == "goto":
            clean_url(url)
        return self._call(self._navigate, tab_id, action, url)

    def _navigate(self, key, action, url):
        tab = self._tab(key)
        yield from self._restore(tab)
        self._resolve(tab, False)
        core = tab.core
        if action == "goto":
            core.Navigate(url)
        elif action == "reload":
            tab.machine.reloaded()
            core.Reload()
        elif action == "stop":
            core.Stop()
        elif action == "back":
            if core.CanGoBack:
                core.GoBack()
        elif action == "forward":
            if core.CanGoForward:
                core.GoForward()
        else:
            raise invalid("不支持的浏览操作。")
        return tab.row(self.active)

    def _events(self, tab):
        core = tab.core

        def starting(e):
            try:
                clean_url(e.Uri)
            except HostApiError:
                e.Cancel = True
                return
            self._resolve(tab, False)
            tab.loading = True
            tab.navigation += 1
            tab.navigation_id = e.NavigationId
            if not e.IsRedirected:
                tab.chain.clear()
            tab.chain.append(e.Uri)
            tab.url = e.Uri
            tab.cert = None
            if not tab.busy:
                tab.machine = policy.AutofillMachine()
                tab.result = None

        def completed(e):
            if e.NavigationId != tab.navigation_id:
                return
            if e.IsSuccess:
                tab.url, tab.title = core.Source, core.DocumentTitle
                tab.dirty = False
                if tab.url.startswith("https:") and not tab.cert:
                    # Refresh after commit: the earlier security notification may
                    # still refer to the previous Source while navigating.
                    core.CallDevToolsProtocolMethodAsync("Security.disable", "{}")
                    core.CallDevToolsProtocolMethodAsync("Security.enable", "{}")
                core.ExecuteScriptAsync("""
                    for (const name of ['input','change']) window.addEventListener(name, () =>
                        window.chrome.webview.postMessage('nm-edited'), true);
                """)
            elif tab.pending is None and not tab.warning:
                tab.warning = "页面加载失败，请检查设备地址和连接。"
            tab.loading = False

        def popup(e):
            e.Handled = True
            clean_url(e.Uri)
            core.Navigate(e.Uri)

        def edited(e):
            if e.WebMessageAsJson == '"nm-edited"':
                tab.dirty = True

        downloads = set()

        def download(e):
            e.Cancel = True
            tab.url = core.Source
            tab.warning = "已阻止自动下载，请使用系统浏览器下载文件。"
            operation = e.DownloadOperation
            in_progress = self.rt.web.CoreWebView2DownloadState.InProgress

            def changed(_):
                if operation.State != in_progress:
                    downloads.discard(operation)
                    tab.downloading = bool(downloads)
                    operation.StateChanged -= handler
                    tab.handlers.remove((operation, "StateChanged", handler))

            handler = tab.bind(operation, "StateChanged", changed)
            downloads.add(operation)
            tab.downloading = True
            changed(None)

        def security(e):
            # Cached exceptions do not raise ServerCertificateErrorDetected on
            # every navigation. Inspect the actual top document's leaf instead.
            if tab.pending or tab.loading or not tab.url.startswith("https:") or core.Source != tab.url:
                return
            visible = json.loads(e.ParameterObjectAsJson)["visibleSecurityState"]
            details = visible.get("certificateSecurityState", {})
            chain = details.get("certificate")
            if not chain:
                return
            digest = hashlib.sha256(base64.b64decode(chain[0], validate=True)).hexdigest()
            place = _place(tab.url)
            trusted = visible.get("securityState") == "secure" and not details.get("certificateNetworkError")
            self._visible_cert(tab, place, digest, details.get("subjectName", ""), trusted)

        receiver = core.GetDevToolsProtocolEventReceiver("Security.visibleSecurityStateChanged")
        tab.bind(receiver, "DevToolsProtocolEventReceived", security)
        tab.bind(core, "NavigationStarting", starting)
        tab.bind(core, "NavigationCompleted", completed)
        tab.bind(core, "DocumentTitleChanged", lambda _: setattr(tab, "title", core.DocumentTitle))
        tab.bind(core, "NewWindowRequested", popup)
        tab.bind(core, "WebMessageReceived", edited)
        tab.bind(core, "DownloadStarting", download)
        tab.bind(core, "LaunchingExternalUriScheme", lambda e: setattr(e, "Cancel", True))
        tab.bind(core, "ServerCertificateErrorDetected", lambda e: self._certificate(tab, e))
        tab.bind(tab.controller, "AcceleratorKeyPressed", self._accelerator)

    def _visible_cert(self, tab, place, digest, cn, trusted):
        if self.clearing or tab.id not in self.tabs or tab.deciding:
            return
        epoch = self.epoch
        cert = tab.cert = dict(host_port=place, sha256=digest, cn=cn, state=policy.CERT_UNKNOWN, expected_sha256=None)

        def apply(expected):
            if tab.cert is not cert or self.epoch != epoch or tab.id not in self.tabs:
                return
            if expected:
                self.pins[place] = expected
            state = policy.classify_certificate(expected, digest, system_trusted=trusted)
            cert["state"] = state
            if state == policy.CERT_CHANGED:
                cert["expected_sha256"] = expected
                tab.machine.apply("tls_changed")

        if place in self.pins:
            apply(self.pins[place])
            return

        # After restart or vault lock the persistent pin may not be in memory.
        # Keep the gate closed until the off-STA lookup has completed.
        def lookup():
            try:
                rows = self.services.pins(place)
                if self.thread.IsAlive:
                    self._call(apply, rows[0]["sha256"] if rows else None)
            except Exception:
                _log.warning("读取浏览器证书固定记录失败")

        threading.Thread(target=lookup, daemon=True).start()

    def _accelerator(self, e):
        user = ctypes.windll.user32
        if e.VirtualKey in (9, 75, 87, 220, *range(49, 58)) and user.GetKeyState(17) & 0x8000:
            kind = self.rt.web.CoreWebView2KeyEventKind
            if e.KeyEventKind in (kind.KeyDown, kind.KeyUp) and self.parent:
                e.Handled = True
                user.PostMessageW(ctypes.c_void_p(self.parent), 0x100 if e.KeyEventKind == kind.KeyDown else 0x101,
                                  e.VirtualKey, e.KeyEventLParam)

    def _certificate(self, tab, e):
        e.Action = self.rt.web.CoreWebView2ServerCertificateErrorAction.Cancel
        place = _place(e.RequestUri)
        if (self.clearing or tab.id not in self.tabs or tab.pending or not tab.loading
                or e.RequestUri.split("#")[0] != tab.url.split("#")[0]
                or not tab.url.startswith("https:") or place != _place(tab.url)):
            return  # no prompt or trust expansion for third-party resources
        cert = e.ServerCertificate
        x509 = cert.ToX509Certificate2()
        try:
            digest = hashlib.sha256(bytes(x509.RawData)).hexdigest()
            cn = x509.GetNameInfo(self.rt.sys.Security.Cryptography.X509Certificates.X509NameType.SimpleName, False)
        finally:
            x509.Dispose()
        tab.cert = dict(host_port=place, sha256=digest, cn=cn, subject=cert.Subject,
                        state=policy.CERT_UNKNOWN, expected_sha256=None)
        pending = tab.pending = (e, e.GetDeferral())
        epoch = self.epoch

        def check():
            state, expected = policy.CERT_UNKNOWN, None
            try:
                state = self.services.certificate_state(place, digest, system_trusted=False)
                if state == policy.CERT_CHANGED:
                    rows = self.services.pins(place)
                    expected = rows[0]["sha256"] if rows else None
            except Exception:
                state = policy.CERT_UNKNOWN
            if self.thread.IsAlive:
                self._call(self._checked, tab, pending, epoch, state, expected)

        threading.Thread(target=check, daemon=True).start()

    def _checked(self, tab, pending, epoch, state, expected):
        if tab.pending is not pending:
            return
        cert = tab.cert
        cert.update(state=state, expected_sha256=(expected or self.pins.get(cert["host_port"]))
                    if state == policy.CERT_CHANGED else None)
        if epoch != self.epoch:
            self._resolve(tab, False)
        elif state == policy.CERT_PINNED:
            self.pins[cert["host_port"]] = cert["sha256"]
            self._resolve(tab, True)
        elif state in (policy.CERT_FIRST_VISIT, policy.CERT_CHANGED):
            tab.machine.apply("tls_changed" if state == policy.CERT_CHANGED else "tls_first_visit")
            tab.loading = False
        else:
            self._resolve(tab, False)

    def _resolve(self, tab, allow):
        if tab.pending:
            e, deferral = tab.pending
            tab.pending = None
            action = self.rt.web.CoreWebView2ServerCertificateErrorAction
            try:
                e.Action = action.AlwaysAllow if allow else action.Cancel
            finally:
                deferral.Complete()

    def tofu_decision(self, tab_id, trust, sha256, accept_change):
        def claim():
            tab = self._tab(tab_id)
            state = tab.cert["state"] if tab.cert else None
            if tab.deciding or not (state == policy.CERT_CHANGED or (tab.pending and state == policy.CERT_FIRST_VISIT)):
                raise invalid("没有待确认的证书。")
            if trust:
                if clean_sha256(sha256) != tab.cert["sha256"]:
                    raise invalid("证书指纹与当前页面不一致。")
                if state == policy.CERT_CHANGED and not accept_change:
                    raise HostApiError(409, "CERT_CHANGED", "请确认接受设备的新证书。")
                tab.deciding = True
            return tab.cert.copy(), tab.navigation, bool(tab.pending), self.epoch

        cert, nav, pending, epoch = self._call(claim)
        place = cert["host_port"]

        def current():
            tab = self._tab(tab_id)
            if bool(tab.pending) != pending or tab.navigation != nav or tab.cert != cert or epoch != self.epoch:
                raise invalid("当前证书已变化，请重新确认。")
            return tab

        def replace_pin():
            nonlocal epoch
            current()
            epoch += 1  # _revoke invalidates all other in-flight certificate checks
            yield from self._revoke(place, preserve=tab_id)
            current()

        def finish():
            tab = current()
            if trust:
                self.pins[place] = cert["sha256"]
                tab.cert["state"] = policy.CERT_PINNED
                tab.cert["expected_sha256"] = None
                tab.machine.apply("tls_trusted")
                tab.loading = True
                if not pending:
                    tab.core.Reload()
            self._resolve(tab, trust)
            return tab.row(self.active)

        if not trust:
            return self._call(finish)
        try:
            if accept_change:
                self._call(replace_pin)
            self.services.pin_certificate(place, cert["sha256"], cert["cn"], accept_change=accept_change)
            return self._call(finish)
        finally:
            self._call(lambda: tab_id in self.tabs and setattr(self.tabs[tab_id], "deciding", False))

    def revoke_cert_pin(self, host_port):
        self._call(self._revoke, host_port)

    @staticmethod
    def _clear_actions(tab):
        return tab.core.ClearServerCertificateErrorActionsAsync()

    def _revoke(self, place, *, preserve=None):
        self.epoch += 1
        if preserve is None:
            self.pins.pop(place, None)
        failed = False
        tasks = []
        for tab in list(self.tabs.values()):
            try:
                parked = tab.controller is None and not tab.restoring
                if parked or tab.restoring:
                    yield from self._restore(tab, navigate=False)
                tasks.append((tab, parked, self._clear_actions(tab)))
                if tab.id != preserve and tab.cert and tab.cert["host_port"] == place and not tab.pending:
                    tab.cert["state"] = policy.CERT_UNKNOWN
            except Exception:
                failed = True
        for tab, parked, task in tasks:
            try:
                yield task
                if parked and tab.id != self.active:
                    self._dispose(tab)
            except Exception:
                failed = True
        if failed:
            raise HostApiError(500, "CERT_REVOKE_INCOMPLETE", "部分标签页未能撤销证书授权。")

    def _script(self, key, script, stamp=None):
        tab = self._tab(key)
        if stamp is not None and (stamp != (tab.navigation, self.epoch) or tab.loading or tab.pending):
            raise invalid("登录页面已变化，请重新确认。")
        task = tab.core.ExecuteScriptAsync(script)
        del script
        value = yield task
        return json.loads(value) if value else None

    def _snapshot(self, key):
        tab = self._tab(key)
        stamp = (tab.navigation, self.epoch)
        actual = tab.core.Source if tab.controller and not tab.loading else ""
        cert = tab.cert.copy() if tab.cert else None
        return stamp, actual, tuple(tab.chain), cert

    def autofill(self, tab_id, request: AutofillRequest):
        def begin():
            tab = self._tab(tab_id)
            if tab.busy or not tab.controller:
                raise invalid("请先激活标签页，或等待上次填充完成。")
            tab.busy = True
            return tab.request, tab.machine, (tab.navigation, self.epoch)

        target, machine, stamp = self._call(begin)
        slot = None

        def context():
            current, actual, chain, cert = self._call(self._snapshot, tab_id)
            state = policy.CERT_UNKNOWN
            if cert and cert["state"] != policy.CERT_UNKNOWN:
                state = self.services.certificate_state(cert["host_port"], cert["sha256"],
                                                        system_trusted=cert["state"] == policy.CERT_TRUSTED)
            return policy.GateContext(self.services.vault_unlocked(), target.expected_origin,
                                      actual if current == stamp else "", chain, state,
                                      target.allow_http_autofill, True)

        def credential():
            nonlocal slot
            found = self.services.credential(target.asset_id, target.endpoint_id, request.username, request.slot)
            slot = found.slot
            return found.username, found.password

        def execute(script):
            return self._call(self._script, tab_id, script, stamp)

        def finish():
            tab = self._tab(tab_id)
            if result.move_focus:
                tab.controller.MoveFocus(self.rt.web.CoreWebView2MoveFocusReason.Programmatic)
            tab.result = result
            return dict(result.to_dict(), tab_id=tab_id, auth_slot_used=slot,
                        banner_state=result.state, banner_message=result.message)

        try:
            result = policy.run_autofill(machine, context, target.adapter, credential, execute, submit=request.submit)
            if result.submitted and result.state == policy.FILLED_WAIT_SUBMIT:
                js = policy.build_outcome_js(target.adapter, target.expected_origin)
                deadline = time.monotonic() + 5
                while True:
                    answer = self._call(self._script, tab_id, js) or {}
                    event = policy.judge_login(policy.Observation(
                        success_signal=answer.get("success_signal") is True,
                        failure_signal=answer.get("failure_signal") is True,
                        password_visible=answer.get("password_visible") is True,
                        same_origin=answer.get("code") != "ORIGIN_MISMATCH",
                        timed_out=time.monotonic() >= deadline))
                    if event:
                        state = machine.apply(event)
                        result = replace(result, state=state, code=state, message=policy.BANNERS[state]["message"])
                        break
                    time.sleep(.08)
            return self._call(finish)
        finally:
            self._call(lambda: tab_id in self.tabs and setattr(self.tabs[tab_id], "busy", False))

    def _panes(self):
        if self.active not in self.tabs:
            return []
        panes = [self.tabs[self.active]]
        split = getattr(self.layout, "split", None)
        if split:
            other = split
            if isinstance(split, dict):
                if not split.get("enabled", True):
                    return panes
                other = split.get("tab_id")
                if other is None:
                    other = True
            if other is True:
                other = next((key for key in self.tabs if key != self.active), None)
            if isinstance(other, str) and other in self.tabs and other != self.active:
                panes.append(self.tabs[other])
        return panes

    def _attach(self):
        user = ctypes.windll.user32
        self._ensure_form()
        if self.parent and not user.IsWindow(ctypes.c_void_p(self.parent)):
            self.parent = 0
        if self.parent or "--session-host" not in sys.argv:
            return
        from app.version import APP_EN_NAME, APP_NAME

        process = self.rt.sys.Diagnostics.Process
        current = process.GetCurrentProcess()
        for candidate in process.GetProcessesByName(current.ProcessName):
            try:
                if (candidate.SessionId != current.SessionId or candidate.MainWindowTitle != f"{APP_NAME} {APP_EN_NAME}"
                        or candidate.MainModule.FileName != current.MainModule.FileName):
                    continue
                parent = candidate.MainWindowHandle.ToInt64()
                if parent and user.IsWindow(ctypes.c_void_p(parent)):
                    hwnd = ctypes.c_void_p(self.hwnd.ToInt64())
                    style = user.GetWindowLongW(hwnd, -16)
                    user.SetWindowLongW(hwnd, -16, (style & 0x7fffffff) | 0x40000000)
                    user.SetParent(hwnd, ctypes.c_void_p(parent))
                    if user.IsChild(ctypes.c_void_p(parent), hwnd):
                        self.parent = parent
                        return
            finally:
                candidate.Dispose()

    def set_layout(self, layout: Layout):
        self._call(self._layout, layout)

    def _layout(self, layout):
        self.layout = layout
        for tab in self._panes():
            yield from self._restore(tab)
        self._arrange()

    def _arrange(self):
        self._ensure_form()
        layout, panes = self.layout, self._panes()
        visible = set(panes)
        for tab in self._visible - visible:
            tab.idle = time.monotonic()
        self._visible = visible
        scale = layout.scale
        x, y = round(layout.x * scale), round(layout.y * scale)
        w = max(0, round((layout.width - getattr(layout, "dock_width", 0)) * scale))
        h = round(layout.height * scale)
        split = getattr(layout, "split", None)
        ratio = split.get("ratio", .5) if isinstance(split, dict) else .5
        left_w = round(w * max(.2, min(.8, ratio))) if len(panes) == 2 else w
        show = bool(panes and w and h and layout.visible and getattr(layout, "overlay_depth", 0) <= 0)
        if show:
            self._attach()
            show = bool(self.parent or "--session-host" not in sys.argv)
            self.form.SetBounds(x, y, w, h)
        freeze = not show or getattr(layout, "dragging", False)
        for tab in self.tabs.values():
            if not tab.controller:
                continue
            if tab not in panes:
                tab.controller.IsVisible = False
                self._thaw(tab)
                continue
            left, width = (0, left_w) if tab is panes[0] else (left_w, w - left_w)
            rect = self.rt.drawing.Rectangle(left, 0, width, h)
            if w and h:
                tab.controller.Bounds = rect
                tab.controller.NotifyParentWindowPositionChanged()
            if freeze:
                if not tab.frozen and tab.controller.IsVisible:
                    self._step(self._freeze(tab), Future())
                if tab.picture:
                    tab.picture.Bounds = rect
            else:
                self._thaw(tab)
                if tab.core.IsSuspended:
                    tab.core.Resume()
            if not freeze or not tab.frozen:
                tab.controller.IsVisible = not freeze
        self.form.Visible = show

    def _thaw(self, tab):
        tab.capture += 1
        tab.frozen = False
        if tab.picture is not None:
            if tab.picture.Image is not None:
                tab.picture.Image.Dispose()
                tab.picture.Image = None
            tab.picture.Dispose()
            tab.picture = None

    def _capture(self, tab, stream):
        return tab.core.CapturePreviewAsync(self.rt.web.CoreWebView2CapturePreviewImageFormat.Jpeg, stream)

    def _freeze(self, tab):
        tab.frozen = True
        tab.picture = self.rt.forms.PictureBox()
        tab.picture.SizeMode = self.rt.forms.PictureBoxSizeMode.StretchImage
        tab.picture.BackColor = self.rt.drawing.Color.DimGray
        self.form.Controls.Add(tab.picture)
        tab.picture.BringToFront()
        token = tab.capture
        stream = self.rt.sys.IO.MemoryStream()
        try:
            tasks = self.rt.sys.Threading.Tasks.Task
            timeout = tasks.Delay(80)
            task = self._capture(tab, stream)
            winner = yield tasks.WhenAny(task, timeout)
            if token == tab.capture:
                tab.controller.IsVisible = False
            if token != tab.capture or winner == timeout:
                # The solid backdrop is already painted. A late JPEG must never replace it.
                yield task
                return
            task.GetAwaiter().GetResult()
            stream.Position = 0
            image = self.rt.drawing.Image.FromStream(stream)
            try:
                tab.picture.Image = self.rt.drawing.Bitmap(image)
            finally:
                image.Dispose()
        finally:
            if token == tab.capture and tab.controller:
                tab.controller.IsVisible = False
            stream.Dispose()

    def _idle(self, tab, now):
        def exempt():
            return (tab not in self.tabs.values() or tab in self._visible or tab in self._panes() or not tab.controller
                    or now - tab.idle < self.suspend_after
                    or tab.loading or tab.restoring or tab.pending or tab.busy or tab.dirty or tab.downloading)

        if exempt():
            return
        if not tab.core.IsSuspended:
            dirty = yield tab.core.ExecuteScriptAsync("""
                Array.from(document.querySelectorAll('input,textarea,select')).some(e =>
                  e.type === 'checkbox' || e.type === 'radio' ? e.checked !== e.defaultChecked :
                  e.tagName === 'SELECT' ? Array.from(e.options).some(o => o.selected !== o.defaultSelected) :
                  e.value !== e.defaultValue)
            """)
            if exempt() or dirty != "false":
                return
            suspended = yield tab.core.TrySuspendAsync()
            if exempt() or not suspended:
                if tab.controller and tab.core.IsSuspended:
                    tab.core.Resume()
                return
        if now - tab.idle >= self.release_after:
            self._dispose(tab)

    def _dispose(self, tab):
        # Disconnect even if a parent process already destroyed the native window.
        with suppress(Exception):
            self._resolve(tab, False)
        with suppress(Exception):
            self._thaw(tab)
        tab.picture = None
        for source, event, handler in tab.handlers:
            with suppress(Exception):
                hook = getattr(source, event)
                hook -= handler
        tab.handlers.clear()
        if tab.controller is not None:
            with suppress(Exception):
                tab.controller.Close()
            tab.controller = None
        tab.downloading = False
        tab.navigation += 1
        tab.cert = None
        tab.machine.reloaded()

    def close_tab(self, tab_id):
        self._call(self._close, tab_id)

    def _close(self, key):
        self._ensure_form()
        tab = self._tab(key)
        del self.tabs[key]
        self._resolve(tab, False)
        profile_dir = Path(tab.profile.ProfilePath) if tab.profile else None
        root = self.root
        if self.active == key:
            self.active = next(iter(self.tabs), None)
        if tab.controller:
            tab.controller.IsVisible = False
        try:
            if tab.controller:
                yield self._clear_actions(tab)
            if tab.profile:
                yield tab.profile.ClearBrowsingDataAsync()
                tab.profile.Delete()
        finally:
            self._dispose(tab)
            tab.profile = None
            if self.active:
                yield from self._activate(self.active)
            else:
                self._arrange()
        # Delete() can defer physical deletion until a browser restart. Only
        # touch the exact per-tab directory under this instance's temporary root.
        if (profile_dir and root and profile_dir.name == "WV2Profile_" + tab.name
                and profile_dir.resolve().is_relative_to(root.resolve())):
            yield from self._remove_directory(profile_dir, time.monotonic() + 2)

    @staticmethod
    def _remove_directory(path, deadline):
        while path.exists():
            try:
                shutil.rmtree(path)
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                yield None

    def clear_all(self):
        self._call(self._clear, timeout=4.95)

    def _clear(self):
        if self.clearing:
            while self.clearing:
                yield None
            return
        self.clearing = True
        self.epoch += 1
        self.pins.clear()
        self._visible.clear()
        with suppress(Exception):
            if self._form_alive():
                self.form.Hide()
        tabs, self.tabs, self.active = list(self.tabs.values()), {}, None
        try:
            deadline = time.monotonic() + 4.7
            tasks = []
            for tab in tabs:
                try:
                    self._resolve(tab, False)
                    if tab.controller:
                        tab.controller.IsVisible = False
                        tasks.append(self._clear_actions(tab))
                    if tab.profile:
                        tasks.append(tab.profile.ClearBrowsingDataAsync())
                except Exception:
                    _log.warning("浏览器清理接口不可用，将销毁整个临时目录")
            try:
                while (self.creating or any(not task.IsCompleted for task in tasks)) and time.monotonic() < deadline - 2:
                    yield None
            except Exception:
                _log.warning("浏览器清理任务已失效，将销毁整个临时目录")
            finally:
                for tab in tabs:
                    self._dispose(tab)
                    tab.profile = None
                self.env = None
                root = self._detach_root()
            if root:
                try:
                    yield from self._remove_directory(root, deadline)
                except OSError:
                    _log.warning("浏览器临时目录仍被占用，将稍后重试清理")
                else:
                    self._stale_roots.discard(root)
            else:
                self._retry_stale()
        finally:
            self.clearing = False

    def shutdown(self):
        atexit.unregister(self.shutdown)
        if self.thread.IsAlive:
            try:
                self.clear_all()
            finally:
                self._call(self.rt.forms.Application.ExitThread)
                self.thread.Join(2000)


def create_controller(services: BrowserServices) -> BrowserController:
    if sys.platform != "win32":
        raise BrowserUnavailable("内置浏览器仅支持 Windows，请使用系统浏览器打开。")
    try:
        return _Browser(services)
    except BrowserUnavailable:
        raise
    except Exception as exc:
        raise BrowserUnavailable("无法初始化内置浏览器，请检查 pythonnet、WebView2 组件和运行时。") from exc
