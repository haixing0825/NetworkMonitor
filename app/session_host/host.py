"""All that the session host holds in memory, and what makes it let go of it."""
from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.session_host import backup_file, crypto
from app.session_host.browser_contract import BrowserController, BrowserServices, NullBrowserController
from app.session_host.clipboard import CLEAR_AFTER_SECONDS, Backend, ClipboardError, ClipboardGuard, system_clipboard
from app.session_host.errors import HostApiError, invalid, vault_locked
from app.session_host.imports import Imports
from app.session_host.ssh_bridge import SshManager
from app.session_host.trust_store import TrustStore
from app.session_host.vault import Vault, valid_id
from app.session_host.vault_db import remove_unfinished

SESSION_SECONDS, MAX_SESSIONS = 3600, 16
RESTORE_SECONDS = 10 * 60
BROWSER_CLEAR_SECONDS = 5.0
SLEPT_SECONDS = 20  # the clock on the wall went on without us for this long: the computer was asleep
logger = logging.getLogger("network_monitor.session_host")


class SessionHost:
    def __init__(self, data_dir: Path, *, clock: Callable[[], float] = time.monotonic, clipboard: Backend | None = None,
                 kdf: crypto.KdfParams | None = None) -> None:
        self._clock = clock
        self.clipboard = ClipboardGuard(clipboard if clipboard is not None else system_clipboard())
        self.vault = Vault(data_dir, clock, kdf or crypto.KdfParams(), self._forget)
        self.trust = TrustStore(self.vault)
        self.ssh = SshManager(self.vault, self.trust, clock)
        self.browser_services = BrowserServices(self.vault, self.trust, data_dir, self.ensure_browser_clean)
        self.browser: BrowserController = NullBrowserController()  # ``server`` puts the real one here
        self.imports = Imports(clock, lambda: self.vault.lock_generation)
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}
        self._restores: dict[str, tuple[list[dict[str, Any]], float]] = {}
        self._pending_cert_revokes: set[str] = set()  # places where the browser may still trust what is no longer pinned
        self._browser_dirty = False  # it may still hold what was open when the vault was locked
        self._browser_clears = 0  # how often that was begun; only the last one can say that all is gone
        self._browser_retries = 0  # how often it was tried again, to the end
        self._browser_retry = threading.Lock()  # taken before ``_lock``, and never while the vault is held
        self._wall: float | None = None

    # ---- sessions of the page
    def open_session(self, origin: str) -> dict[str, Any]:
        token, now = secrets.token_urlsafe(32), self._clock()
        with self._lock:
            alive = sorted((item for item in self._sessions.items() if item[1][1] > now), key=lambda item: item[1][1])
            self._sessions = dict(alive[-(MAX_SESSIONS - 1):])
            self._sessions[token] = origin, now + SESSION_SECONDS
        return {"session_token": token, "expires_in": SESSION_SECONDS}

    def is_session(self, token: str, origin: str) -> bool:
        with self._lock:
            sessions, now = list(self._sessions.items()), self._clock()
        found = False
        for known, (owner, until) in sessions:
            found |= hmac.compare_digest(known.encode(), token.encode("utf-8", "surrogateescape")) and owner == origin and now < until
        return found

    # ---- letting go
    def _forget(self) -> None:
        """The vault was locked. A part that fails does not keep the others from letting go."""
        try:
            self.ssh.close_all()
        except Exception as error:
            logger.error("锁定时未能关闭全部 SSH 会话（%s）", type(error).__name__)
        self.imports.clear()
        with self._lock:
            self._restores.clear()
        try:
            self.clipboard.clear()
        except ClipboardError:
            logger.warning("锁定时未能清空剪贴板，稍后重试")
        self._clear_browser()

    def _clear_browser(self) -> None:
        """In a thread of its own: a browser that hangs must not keep the vault, which is held here, from anybody."""
        with self._lock:
            self._browser_clears += 1
            number, self._browser_dirty = self._browser_clears, True

        def clear() -> None:
            try:
                self.browser.clear_all()
            except Exception as error:
                logger.error("未能清空内置浏览器（%s），清空前不再打开网页", type(error).__name__)
                return
            with self._lock:
                if number == self._browser_clears:
                    self._browser_dirty = False

        thread = threading.Thread(target=clear, name="nm-browser-clear", daemon=True)
        thread.start()
        thread.join(BROWSER_CLEAR_SECONDS)
        if thread.is_alive():
            logger.error("清空内置浏览器超时，清空前不再打开网页")

    def ensure_browser_clean(self) -> None:
        """Before a page is shown or filled in. What could not be cleared when the vault was locked is cleared now, or nothing is
        shown. Those that come while this goes on share its end. Not to be called with the vault held."""
        with self._lock:
            dirty, seen = self._browser_dirty, self._browser_retries
        if not dirty:
            return
        with self._browser_retry:
            with self._lock:
                again = self._browser_dirty and self._browser_retries == seen
            if again:
                self._clear_browser()
            with self._lock:
                self._browser_retries += again
                dirty = self._browser_dirty
        if dirty:
            raise HostApiError(503, "BROWSER_CLEANUP_PENDING", "上次锁定时未能清空内置浏览器，已暂停使用；请稍后重试，仍不行请重启网哨。")

    def system_locked(self) -> None:
        """The screen was locked, or the computer goes to sleep."""
        logger.info("系统锁屏或休眠，保险箱已锁定")
        self.vault.lock()

    def tick(self, wall: float | None = None) -> None:
        """About once a second."""
        wall = time.time() if wall is None else wall
        before, self._wall = self._wall, wall
        if before is not None and wall - before > SLEPT_SECONDS:
            self.system_locked()
        self.vault.expire()
        self.imports.tick()
        self.ssh.tick()
        with self._lock:
            now = self._clock()
            self._restores = {token: item for token, item in self._restores.items() if item[1] > now}

    def close(self) -> None:
        self.vault.lock()
        remove_unfinished(self.vault.db)

    # ---- what needs more than one part
    def copy(self, set_id: str, slot: str) -> dict[str, Any]:
        password = self.vault.password(set_id, slot)
        try:
            warning = self.clipboard.copy(password)
        except ClipboardError as error:
            raise HostApiError(501, "CLIPBOARD_NOT_AVAILABLE", str(error)) from None
        return {"copied": True, "clear_after_seconds": CLEAR_AFTER_SECONDS, "warning": warning}

    def clear_clipboard(self) -> dict[str, Any]:
        try:
            self.clipboard.clear()
        except ClipboardError as error:
            raise HostApiError(503, "CLIPBOARD_BUSY", str(error)) from None
        return {"cleared": True}

    def pin_certificate(self, body: dict[str, Any]) -> dict[str, Any]:
        if type(accept_change := body.get("accept_change", False)) is not bool:
            raise invalid("accept_change 只能是 true 或 false。")
        pin, changed = self.trust.pin(body.get("host_port"), body.get("sha256"), body.get("cn"), body.get("note"), accept_change=accept_change)
        with self._lock:
            pending = pin["host_port"] in self._pending_cert_revokes
        if changed or accept_change or pending:  # when it is tried again, nothing changes any more
            self._revoke(pin["host_port"])
        return {"pin": pin}

    def unpin_certificate(self, host_port: str) -> dict[str, Any]:
        self._revoke(self.trust.unpin(host_port))
        return {"revoked": True}

    def _revoke(self, host_port: str) -> None:
        """A browser remembers what it was allowed to open: without this it would go on trusting the certificate."""
        with self._lock:
            self._pending_cert_revokes.add(host_port)
        try:
            self.browser.revoke_cert_pin(host_port)
        except Exception as error:
            logger.error("撤销证书固定时未能清除浏览器的缓存（%s）", type(error).__name__)
            raise HostApiError(500, "CERT_REVOKE_INCOMPLETE", "证书固定记录已更新，但未能清除内置浏览器的证书缓存；请关闭全部标签页后重试。") from None
        with self._lock:
            self._pending_cert_revokes.discard(host_port)

    def inspect_restore(self, raw: bytes, password: str) -> dict[str, Any]:
        """Not while the vault is locked: the passwords of the backup would stay in memory."""
        since = self.vault.lock_generation
        self.vault.refuse_if_locked()
        sets, shown = self.vault.inspect(backup_file.unpack(raw, password))
        token = secrets.token_urlsafe(24)
        with self._lock:
            if since != self.vault.lock_generation:  # ``_forget`` of that locking has gone by already
                raise vault_locked()
            self._restores = {token: (sets, self._clock() + RESTORE_SECONDS)}
        return {"restore_token": token, **shown}

    def commit_restore(self, token: Any, mode: Any) -> dict[str, Any]:
        """The password of the backup was checked with ``inspect_restore``; the token stands for it."""
        with self._lock:
            item = self._restores.get(token) if isinstance(token, str) else None
        if item is None or item[1] <= self._clock():
            raise HostApiError(410, "RESTORE_EXPIRED", "备份校验已过期，请重新选择备份文件。")
        count = self.vault.restore(item[0], mode)
        with self._lock:
            self._restores.pop(token, None)
        return {"ok": True, "restored_sets": count}

    # ---- the daemon's calls (``app.core.session_host_protocol``)
    def internal(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        if action == "status":
            return {"state": self.vault.op_state(valid_id(body["op_id"], "操作编号")) if body.get("op_id") else "ready"}
        if action == "rows":
            return self.imports.rows(body.get("import_id"), body.get("offset"), body.get("limit"))
        op_id = valid_id(body.get("op_id"), "操作编号")
        if action == "stage":
            return {"state": self._stage(op_id, body.get("import_id"), body.get("items"))}
        if action == "discard":
            return {"state": self.vault.discard(op_id)}
        state, import_id = self.vault.activate(op_id)
        self.imports.delete(import_id)  # its passwords are in the vault now
        return {"state": state}

    def _stage(self, op_id: str, import_id: Any, items: Any) -> str:
        if not isinstance(items, list) or any(not isinstance(item, dict) or type(item.get("row_no")) is not int for item in items):
            raise HostApiError(400, "INVALID_INPUT", "导入的行格式不正确。")
        for item in items:
            valid_id(item.get("asset_id"), "资产编号")
        return self.vault.stage(op_id, str(import_id), self.imports.credentials(import_id, items))
