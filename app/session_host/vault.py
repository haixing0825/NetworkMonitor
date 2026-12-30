"""The vault: for each login of a device two passwords, A and B, under a key that only the master password opens.

The master password makes a key (Argon2id) that wraps the key of the vault; each password is sealed with that one
(AES-256-GCM), bound to its place. The key is in memory only while the vault is unlocked.

An import comes in two steps, because the daemon writes other files between them: ``stage`` seals its passwords as
pending rows (this needs the key), ``activate`` puts them in use (this does not, so that it can be done after a crash).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag

from app.session_host import backup_file, crypto, dpapi
from app.session_host.backoff import Backoff
from app.session_host.errors import HostApiError, invalid, vault_locked
from app.session_host.vault_db import VAULT_NAME, VaultDatabase, remove_unfinished, save_copy, unavailable
from app.version import APP_VERSION

Row = dict[str, Any]
SLOTS = ("A", "B")
MIN_MASTER, MIN_BACKUP, MAX_PASSWORD = 12, 8, 1024
IDLE_SECONDS, REVEAL_SECONDS, EXPIRING_DAYS = 600, 15, 30
MAX_HISTORY, KEEP_OPS_DAYS = 200, 90
_ID = re.compile(r"[A-Za-z0-9_.\-]{1,80}")
_UNSET: Any = object()
_SET_TEXTS = {"label": 100, "username": 128, "endpoint_id": 80}
logger = logging.getLogger("network_monitor.session_host")


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def valid_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise invalid(f"{label}格式不正确。")
    return value


def clean_text(value: Any, limit: int, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > limit or re.search(r"[\x00-\x1f\x7f]", value.strip()):
        raise invalid(f"{label}过长或含有不能使用的字符。")
    return value.strip()


def clean_date(value: Any) -> str | None:
    """A day or a time, as the user knows it; None: not known."""
    if value in (None, ""):
        return None
    try:
        return (date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)).isoformat()
    except (TypeError, ValueError):
        raise invalid("有效期格式应为 YYYY-MM-DD。") from None


def day_of(text: str) -> date:
    moment = datetime.fromisoformat(text)
    return (moment.astimezone() if moment.tzinfo else moment).date()


def clean_password(value: Any, label: str = "密码") -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_PASSWORD or "\x00" in value:
        raise invalid(f"{label}不能为空，且不能超过 {MAX_PASSWORD} 个字符。")
    return value


def clean_slot(value: Any) -> str:
    if value not in SLOTS:
        raise invalid("槽位只能是 A 或 B。")
    return value


def new_master(value: Any) -> str:
    if len(clean_password(value, "主密码")) < MIN_MASTER:
        raise HostApiError(400, "PASSWORD_TOO_SHORT", f"主密码至少需要 {MIN_MASTER} 位。")
    return value


def set_not_found() -> HostApiError:
    return HostApiError(404, "SET_NOT_FOUND", "凭据不存在或已被删除，请刷新后重试。")


def slot_empty(slot: str) -> HostApiError:
    return HostApiError(409, "SLOT_EMPTY", f"槽位 {slot} 还没有保存密码。")


def dpapi_failed(message: str = "Windows 本机快捷解锁加密失败，请检查当前 Windows 账户凭据服务。") -> HostApiError:
    return HostApiError(500, "DPAPI_FAILED", message)


class Vault:
    def __init__(self, data_dir: Path, clock: Callable[[], float], kdf: crypto.KdfParams, on_lock: Callable[[], None]) -> None:
        self.data_dir = data_dir
        self.db = VaultDatabase(data_dir / VAULT_NAME)
        self._clock, self._kdf, self._on_lock = clock, kdf, on_lock
        self._lock = threading.RLock()
        self._key: bytearray | None = None
        self.lock_generation = 0  # one more at each locking: what was begun before must not leave anything after it
        self._last_used = 0.0
        self._checked: bool | None = None  # None: the file has not been looked at yet
        # ``_confirm_tries``: of all that asks for the master password although the vault is open. One count for all doors.
        self._unlock_tries, self._confirm_tries = Backoff(clock), Backoff(clock)
        remove_unfinished(self.db)

    # ------------------------------------------------------------------ the key
    def _there(self) -> bool:
        if not self._checked:
            self._checked = self.db.check()
        return self._checked

    def _head(self) -> sqlite3.Row:
        if not self._there():
            raise HostApiError(409, "VAULT_NOT_INITIALIZED", "保险箱尚未初始化，请先设置主密码。")
        with self.db.read() as connection:
            return connection.execute("SELECT * FROM vault").fetchone()

    def _require_key(self, *, used: bool = True) -> bytearray:
        """``used``: the user did something, so that the time until the automatic lock starts again."""
        self.expire()
        if self._key is None:
            self._there()
            raise vault_locked()
        if used:
            self._last_used = self._clock()
        return self._key

    def exists(self) -> bool:
        with self._lock:
            return self._there()

    def require_unlocked(self) -> None:
        with self._lock:
            self._require_key()

    def touch(self) -> None:
        """Somebody works with what the vault has opened. Opens nothing, and does not bring back what is over."""
        with self._lock:
            self.expire()
            if self._key is not None:
                self._last_used = self._clock()

    def refuse_if_locked(self) -> None:
        """A vault that is not set up yet is not locked."""
        if self.status()["state"] == "locked":
            raise vault_locked()

    def _open_with(self, password: str, head: sqlite3.Row) -> bytearray | None:
        """The key of the vault, None for a wrong password."""
        try:
            params = crypto.KdfParams.from_dict(json.loads(head["kdf_json"]))
        except ValueError:
            raise unavailable("保险箱文件的参数已损坏，请从备份恢复；监控不受影响。") from None
        wrapping = crypto.derive(password, head["salt"], params)
        try:
            return bytearray(crypto.unseal(wrapping, head["key_nonce"], head["wrapped_key"], crypto.bound("key", head["vault_id"])))
        except InvalidTag:
            return None
        finally:
            crypto.wipe(wrapping)

    def _wrap(self, key: bytearray, password: str, vault_id: str) -> Row:
        salt = os.urandom(crypto.SALT_BYTES)
        wrapping = crypto.derive(password, salt, self._kdf)
        try:
            nonce, wrapped = crypto.seal(wrapping, key, crypto.bound("key", vault_id))
        finally:
            crypto.wipe(wrapping)
        return {"kdf_json": json.dumps(self._kdf.to_dict()), "salt": salt, "key_nonce": nonce, "wrapped_key": wrapped}

    def _check_master(self, password: Any, tries: Backoff) -> bytearray:
        """The key; the caller wipes it. A wrong password counts."""
        tries.check()
        key = self._open_with(clean_password(password, "主密码"), self._head())
        if key is None:
            raise tries.failed()
        tries.succeeded()
        return key

    def _confirm(self, password: Any) -> None:
        """The master password once more, even though the vault is open: somebody else may sit there now."""
        self._require_key()
        if not isinstance(password, str) or not password:
            self._confirm_tries.check()
            raise HostApiError(403, "MASTER_PASSWORD_REQUIRED", "请输入主密码以确认此操作。")
        crypto.wipe(self._check_master(password, self._confirm_tries))

    def _take_key(self, key: bytearray) -> None:
        if self._key is not None:
            crypto.wipe(self._key)
        self._key, self._last_used = key, self._clock()

    # ------------------------------------------------------------------ states
    def status(self) -> Row:
        with self._lock:
            self.expire()
            if not self._there():
                return {"state": "uninitialized", "idle_remaining_seconds": None, "dpapi_enabled": False, "backup_exported": False}
            head = self._head()
            left = None if self._key is None else max(0, int(self._last_used + IDLE_SECONDS - self._clock()))
            return {"state": "locked" if self._key is None else "unlocked", "idle_remaining_seconds": left,
                    "dpapi_enabled": bool(head["dpapi_enabled"]), "backup_exported": bool(head["backup_exported"])}

    def init(self, password: Any) -> Row:
        password = new_master(password)
        with self._lock:
            if self._there():
                raise HostApiError(409, "VAULT_EXISTS", "保险箱已经存在，请用主密码解锁。")
            key, vault_id, now = bytearray(os.urandom(crypto.KEY_BYTES)), uuid.uuid4().hex, now_text()
            row = {"id": 1, "vault_id": vault_id, **self._wrap(key, password, vault_id), "created_at": now, "updated_at": now}
            self.db.create()
            with self.db.write() as connection:
                _insert(connection, "vault", row)
            self._checked = True
            self._take_key(key)
            return self.status()

    def unlock(self, password: Any = None) -> Row:
        """Without a password: by Windows, if the user switched that on."""
        with self._lock:
            head = self._head()
            if password is None and head["dpapi_enabled"] and dpapi.available():
                try:
                    key = bytearray(dpapi.unprotect(head["dpapi_blob"], head["vault_id"].encode()))
                except OSError:
                    raise dpapi_failed("Windows 本机快捷解锁解密失败，请改用主密码解锁。") from None
            else:
                key = self._check_master(password, self._unlock_tries)
            self._take_key(key)
            return self.status()

    def lock(self) -> None:
        with self._lock:
            crypto.wipe(self._key)
            self._key = None
            self.lock_generation += 1
        self._on_lock()

    def expire(self) -> None:
        with self._lock:
            if self._key is not None and self._clock() - self._last_used >= IDLE_SECONDS:
                logger.info("保险箱因长时间未使用而自动锁定")
                self.lock()

    def change_master(self, current: Any, new: Any) -> None:
        """Only the wrapping changes: no password of a device is sealed anew."""
        new = new_master(new)
        with self._lock:
            self.expire()
            key = self._check_master(current, self._unlock_tries if self._key is None else self._confirm_tries)
            try:
                wrapped = self._wrap(key, new, self._head()["vault_id"])
            finally:
                crypto.wipe(key)
            with self._write() as connection:
                _update(connection, "vault", wrapped, "id = 1")
            if self._key is not None:
                self._last_used = self._clock()

    def set_dpapi(self, enabled: Any, master_password: Any = None) -> Row:
        """To switch it on takes the master password: from then on Windows opens the vault without it."""
        if type(enabled) is not bool:
            raise invalid("dpapi_enabled 只能是 true 或 false。")
        with self._lock:
            if enabled and not dpapi.available():
                raise HostApiError(400, "DPAPI_NOT_SUPPORTED", "快捷解锁依赖 Windows 的 DPAPI，当前系统不支持；请继续使用主密码解锁。")
            blob, head = None, self._head()
            if enabled:
                self._confirm(master_password)
                try:
                    blob = dpapi.protect(bytes(self._require_key()), head["vault_id"].encode())
                except OSError:
                    raise dpapi_failed() from None
            with self._write() as connection:
                _update(connection, "vault", {"dpapi_enabled": int(enabled), "dpapi_blob": blob}, "id = 1")
            return self.status()

    # ------------------------------------------------------------------ rows
    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self.db.write() as connection:
            yield connection

    @staticmethod
    def _set(connection: sqlite3.Connection, set_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM credential_set WHERE set_id = ? AND state = 'active'", (set_id,)).fetchone()
        if row is None:
            raise set_not_found()
        return row

    @staticmethod
    def _slot(connection: sqlite3.Connection, set_id: str, slot: str) -> sqlite3.Row | None:
        return connection.execute("SELECT * FROM credential_slot WHERE set_id = ? AND slot = ? AND state = 'active'", (set_id, slot)).fetchone()

    @staticmethod
    def _place(vault_id: str, asset_id: str, set_id: str, slot: str, version: int) -> bytes:
        return crypto.bound(vault_id, asset_id, set_id, slot, version)

    def _sealed(self, connection: sqlite3.Connection, set_id: str, asset_id: str, slot: str, password: str) -> Row:
        """The columns for a new password. Higher than every version so far: the later writing is the later password."""
        version = 1 + (connection.execute("SELECT MAX(version) FROM credential_slot WHERE set_id = ? AND slot = ?", (set_id, slot)).fetchone()[0] or 0)
        vault_id = connection.execute("SELECT vault_id FROM vault").fetchone()[0]
        nonce, text = crypto.seal(self._require_key(), password.encode(), self._place(vault_id, asset_id, set_id, slot, version))
        return {"set_id": set_id, "slot": slot, "version": version, "nonce": nonce, "ciphertext": text}

    def _store(self, connection: sqlite3.Connection, set_id: str, asset_id: str, slot: str, password: str, changed_at: str = "", **known: Any) -> None:
        """In use at once, in the place of what was there and of all that was known about it."""
        row = self._sealed(connection, set_id, asset_id, slot, password)
        connection.execute("DELETE FROM credential_slot WHERE set_id = ? AND slot = ? AND state = 'active'", (set_id, slot))
        _insert(connection, "credential_slot", {**row, "changed_at": changed_at or now_text(), **known})

    def _password(self, connection: sqlite3.Connection, owner: sqlite3.Row, row: sqlite3.Row) -> str:
        vault_id = connection.execute("SELECT vault_id FROM vault").fetchone()[0]
        try:
            return crypto.unseal(self._require_key(), row["nonce"], row["ciphertext"],
                                 self._place(vault_id, owner["asset_id"], owner["set_id"], row["slot"], row["version"])).decode()
        except InvalidTag:
            raise HostApiError(500, "CREDENTIAL_DAMAGED", "这条凭据的密文未通过完整性校验，无法使用；请重新保存密码或从备份恢复。") from None

    @staticmethod
    def _note(connection: sqlite3.Connection, set_id: str, action: str, slot: str | None, detail: str = "", note: str = "", at: str = "") -> None:
        _insert(connection, "credential_history",
                {"set_id": set_id, "action": action, "slot": slot, "at": at or now_text(), "detail": detail or None, "note": note or None})

    def _meta(self, connection: sqlite3.Connection, owner: sqlite3.Row) -> Row:
        """All that the page learns of a login without asking for the password."""
        slots = {}
        for slot in SLOTS:
            row = self._slot(connection, owner["set_id"], slot)
            slots[f"slot_{slot.lower()}"] = {"slot": slot, "has_value": row is not None, **{
                name: row[name] if row is not None else None for name in ("changed_at", "expires_at", "expiry_policy", "last_success_at")}}
        return {"set_id": owner["set_id"], "asset_id": owner["asset_id"], "endpoint_id": owner["endpoint_id"], "label": owner["label"] or None,
                "username": owner["username"], "active_slot": owner["active_slot"], **slots, "updated_at": owner["updated_at"]}

    def _touched(self, connection: sqlite3.Connection, set_id: str, **values: Any) -> Row:
        _update(connection, "credential_set", {**values, "updated_at": now_text()}, "set_id = ?", set_id)
        return self._meta(connection, self._set(connection, set_id))

    # ------------------------------------------------------------------ what the page asks for
    def list_sets(self, asset_id: Any) -> list[Row]:
        valid_id(asset_id, "资产编号")
        with self._lock:
            self._require_key()
            with self.db.read() as connection:
                rows = connection.execute("SELECT * FROM credential_set WHERE asset_id = ? AND state = 'active' ORDER BY created_at, rowid", (asset_id,)).fetchall()
                return [self._meta(connection, row) for row in rows]

    def put_slot(self, set_id: str, slot: str, body: Row) -> Row:
        password = clean_password(body.get("password"))
        texts = {name: clean_text(body[name], limit, "账号、名称或入口编号") for name, limit in _SET_TEXTS.items() if body.get(name) is not None}
        known = self._known(body)
        with self._lock:
            self._require_key()
            with self._write() as connection:
                if set_id == "new":
                    set_id = uuid.uuid4().hex
                valid_id(set_id, "凭据编号")
                owner = connection.execute("SELECT * FROM credential_set WHERE set_id = ?", (set_id,)).fetchone()
                if owner is None:
                    _insert(connection, "credential_set", {"set_id": set_id, "asset_id": valid_id(body.get("asset_id"), "资产编号"),
                                                           "created_at": now_text(), "updated_at": now_text()})
                elif owner["state"] == "pending":  # of an import on its way, which then finds it in use and adds to it
                    _update(connection, "credential_set", {"state": "active", "op_id": ""}, "set_id = ?", set_id)
                owner = self._set(connection, set_id)
                if body.get("asset_id") not in (None, owner["asset_id"]):
                    raise HostApiError(409, "ASSET_MISMATCH", "这组凭据属于另一个资产，请刷新后重试。")
                self._put(connection, owner, slot, password, known, "保存密码")
                return self._touched(connection, set_id, **texts)

    @staticmethod
    def _known(body: Row) -> Row:
        known: Row = {}
        if "expires_at" in body:
            known["expires_at"] = clean_date(body["expires_at"])
        if "expiry_policy" in body:
            known["expiry_policy"] = clean_text(body["expiry_policy"], 100, "有效期规则") or None
        return known

    def _put(self, connection: sqlite3.Connection, owner: sqlite3.Row, slot: str, password: str, known: Row, action: str, note: str = "") -> None:
        present = self._slot(connection, owner["set_id"], slot)
        if present is not None and self._readable(connection, owner, present) == password:
            if known:
                _update(connection, "credential_slot", known, "set_id = ? AND slot = ? AND state = 'active'", owner["set_id"], slot)
            self._note(connection, owner["set_id"], action, slot, "密码未变化", note)
            return
        self._store(connection, owner["set_id"], owner["asset_id"], slot, password, **known)
        self._note(connection, owner["set_id"], action, slot, "密码已更换" if present is not None else "首次保存", note)

    def _readable(self, connection: sqlite3.Connection, owner: sqlite3.Row, row: sqlite3.Row) -> str | None:
        """None for a damaged one, so that a new password can take its place."""
        try:
            return self._password(connection, owner, row)
        except HostApiError as error:
            if error.code != "CREDENTIAL_DAMAGED":
                raise
            return None

    def password(self, set_id: str, slot: str) -> str:
        """For the clipboard."""
        with self._lock:
            self._require_key()
            with self.db.read() as connection:
                owner = self._set(connection, set_id)
                row = self._slot(connection, set_id, slot)
                if row is None:
                    raise slot_empty(slot)
                return self._password(connection, owner, row)

    def find_login(self, asset_id: Any, endpoint_id: str, username: str, slot: str | None) -> tuple[str, str, str]:
        """Set, slot and account of the login that is meant. No slot: the one in use, else A. Never another one than that,
        and never the password of another account or of another way in (``endpoint_id``; without one it is of the whole asset)."""
        with self._lock:
            sets = [row for row in self.list_sets(asset_id) if (not username or row["username"] in ("", username)) and row["endpoint_id"] in (None, "", endpoint_id)]
            # Of this very account first, then of this way in; what was made first, first.
            sets.sort(key=lambda row: (row["username"] != username, row["endpoint_id"] != endpoint_id))
        if not sets:
            raise HostApiError(404, "CREDENTIAL_NOT_FOUND", "保险箱中没有这个资产和账号的凭据，请先保存密码。")
        found = sets[0]
        slot = slot or (found["active_slot"] if found["active_slot"] in SLOTS else "A")
        if not found[f"slot_{slot.lower()}"]["has_value"]:
            raise slot_empty(slot)
        return found["set_id"], slot, username or found["username"]

    def reveal(self, set_id: str, slot: str, master_password: Any) -> Row:
        """The master password each time."""
        with self._lock:
            self._require_key()
            crypto.wipe(self._check_master(master_password, self._confirm_tries))
            password = self.password(set_id, slot)
            with self._write() as connection:
                self._note(connection, set_id, "查看密码", slot)
            return {"password": password, "ttl_seconds": REVEAL_SECONDS}

    def login_result(self, set_id: str, slot: Any, success: Any) -> Row:
        clean_slot(slot)
        if type(success) is not bool:
            raise invalid("success 只能是 true 或 false。")
        with self._lock:
            self._require_key()
            with self._write() as connection:
                self._set(connection, set_id)
                if self._slot(connection, set_id, slot) is None:
                    raise slot_empty(slot)
                self._note(connection, set_id, "登录成功" if success else "登录失败", slot)
                if not success:
                    return self._touched(connection, set_id)
                _update(connection, "credential_slot", {"last_success_at": now_text()}, "set_id = ? AND slot = ? AND state = 'active'", set_id, slot)
                return self._touched(connection, set_id, active_slot=slot)

    def rotate(self, set_id: str, body: Row) -> Row:
        """The new password goes into the other slot; the old one stays until the new one is known to work."""
        slot, note, known = clean_slot(body.get("target_slot")), clean_text(body.get("note"), 200, "备注"), self._known(body)
        new, switch = body.get("new_password"), body.get("confirm_switch", False)
        if type(switch) is not bool or new is None and not switch:
            raise invalid("请填写新密码，或确认切换。")
        if new is not None:
            clean_password(new, "新密码")
        with self._lock:
            self._require_key()
            with self._write() as connection:
                owner = self._set(connection, set_id)
                if new is not None:
                    if owner["active_slot"] == slot:
                        raise HostApiError(409, "SLOT_IN_USE", f"槽位 {slot} 是当前有效密码，新密码应写入另一个槽位。")
                    self._put(connection, owner, slot, new, known, "轮换写入备用槽", note)
                elif self._slot(connection, set_id, slot) is None:
                    raise slot_empty(slot)
                elif known:
                    _update(connection, "credential_slot", known, "set_id = ? AND slot = ? AND state = 'active'", set_id, slot)
                if not switch:
                    return self._touched(connection, set_id)
                self._note(connection, set_id, "轮换确认切换", slot, f"有效槽位由 {owner['active_slot'].replace('unknown', '未知')} 切换为 {slot}", note)
                return self._touched(connection, set_id, active_slot=slot)

    def history(self, set_id: str) -> list[Row]:
        with self._lock:
            self._require_key()
            with self.db.read() as connection:
                self._set(connection, set_id)
                rows = connection.execute("SELECT id, action, slot, at, detail, note FROM credential_history WHERE set_id = ? ORDER BY id DESC LIMIT ?",
                                          (set_id, MAX_HISTORY)).fetchall()
        return [{**dict(row), "id": str(row["id"])} for row in rows]

    def delete_set(self, set_id: str) -> None:
        with self._lock:
            self._require_key()
            with self._write() as connection:
                self._set(connection, set_id)
                connection.execute("DELETE FROM credential_set WHERE set_id = ?", (set_id,))

    def expiring(self) -> list[Row]:
        """Only what has a date that somebody set. A rule ("90 days") alone says nothing about the day."""
        with self._lock:
            self._require_key(used=False)  # the overview asks by itself
            with self.db.read() as connection:
                rows = connection.execute(
                    """SELECT s.set_id, s.asset_id, s.username, s.label, c.slot, c.expires_at, c.expiry_policy FROM credential_slot c
                    JOIN credential_set s USING (set_id) WHERE c.state = 'active' AND s.state = 'active' AND c.expires_at IS NOT NULL""").fetchall()
        today, found = date.today(), []
        for row in rows:
            left = (day_of(row["expires_at"]) - today).days
            if left <= EXPIRING_DAYS:
                found.append({**{name: row[name] for name in ("set_id", "asset_id", "username", "slot", "expires_at", "expiry_policy")}, "asset_name": row["label"],
                              "days_left": left, "status": "expired" if left < 0 else "expiring"})
        names = self._asset_names({row["asset_id"] for row in found})
        for item in found:
            item["asset_name"] = names.get(item["asset_id"]) or item["asset_name"] or "（台账中没有此资产）"
        return sorted(found, key=lambda item: (item["days_left"], item["asset_name"], item["slot"]))

    def _asset_names(self, wanted: set[str]) -> dict[str, str]:
        """From the ledger, which is only read here; without it there are no names."""
        path = self.data_dir / "ledger.db"
        if not wanted or not path.is_file():
            return {}
        try:
            with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=1.0)) as connection:
                return {asset_id: name for asset_id, name in connection.execute("SELECT asset_id, name FROM asset") if asset_id in wanted}
        except sqlite3.Error:
            return {}

    # ------------------------------------------------------------------ an import, step by step
    def op_state(self, op_id: str) -> str:
        with self._lock:
            if not self._there():
                return "unknown"
            with self.db.read() as connection:
                return self._op(connection, op_id)

    @staticmethod
    def _op(connection: sqlite3.Connection, op_id: str) -> str:
        row = connection.execute("SELECT state FROM host_op WHERE op_id = ?", (op_id,)).fetchone()
        return row[0] if row is not None else "unknown"

    @staticmethod
    def _set_op(connection: sqlite3.Connection, op_id: str, state: str, import_id: str | None = None) -> None:
        connection.execute(
            """INSERT INTO host_op (op_id, state, import_id, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT (op_id) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at""", (op_id, state, import_id or "", now_text()))

    def stage(self, op_id: str, import_id: str, credentials: list[Row]) -> str:
        """``credentials``: ``asset_id``, ``username`` and ``passwords`` by slot."""
        with self._lock:
            self._require_key()
            with self._write() as connection:
                if (state := self._op(connection, op_id)) in ("active", "discarded"):
                    raise HostApiError(409, "OPERATION_FINISHED", "这次导入已经结束，请重新预检。")
                if state == "staged":  # sent again: from the start
                    self._drop_pending(connection, op_id)
                connection.execute("DELETE FROM host_op WHERE state <> 'staged' AND updated_at < ?",
                                   ((datetime.now() - timedelta(days=KEEP_OPS_DAYS)).isoformat(timespec="seconds"),))
                for item in credentials:
                    if item["passwords"]:
                        self._stage_one(connection, op_id, item)
                self._set_op(connection, op_id, "staged", import_id)
        return "staged"

    def _stage_one(self, connection: sqlite3.Connection, op_id: str, item: Row) -> None:
        asset_id, username = item["asset_id"], item["username"]
        own = connection.execute("SELECT * FROM credential_set WHERE asset_id = ? AND state = 'active' ORDER BY created_at, rowid", (asset_id,)).fetchall()
        same = [row for row in own if row["username"] == username] if username else own if len(own) == 1 else []
        if same:
            owner = same[0]
        else:
            set_id = f"set-{asset_id}"  # as the page names the first one of an asset
            if connection.execute("SELECT 1 FROM credential_set WHERE set_id = ?", (set_id,)).fetchone():
                set_id = uuid.uuid4().hex
            _insert(connection, "credential_set", {"set_id": set_id, "asset_id": asset_id, "username": username, "state": "pending", "op_id": op_id,
                                                   "created_at": now_text(), "updated_at": now_text()})
            owner = connection.execute("SELECT * FROM credential_set WHERE set_id = ?", (set_id,)).fetchone()
        for slot, password in item["passwords"].items():
            present = self._slot(connection, owner["set_id"], slot)
            if present is not None and self._readable(connection, owner, present) == password:
                continue  # known already: nothing changes, nor does the time of the change
            _insert(connection, "credential_slot", {**self._sealed(connection, owner["set_id"], asset_id, slot, password), "state": "pending", "op_id": op_id,
                                                    "changed_at": now_text()})

    def activate(self, op_id: str) -> tuple[str, str]:
        """The state, and the import that is done with now. Without the key, and as often as it is asked for."""
        with self._lock:
            if not self._there():
                raise HostApiError(404, "OPERATION_NOT_FOUND", "没有找到这次导入的凭据。")
            with self._write() as connection:
                state = self._op(connection, op_id)
                if state == "unknown":
                    raise HostApiError(404, "OPERATION_NOT_FOUND", "没有找到这次导入的凭据。")
                if state == "discarded":
                    raise HostApiError(409, "OPERATION_FINISHED", "这次导入已撤销。")
                if state == "staged":
                    _update(connection, "credential_set", {"state": "active", "op_id": ""}, "op_id = ?", op_id)
                    for row in connection.execute("SELECT * FROM credential_slot WHERE op_id = ? AND state = 'pending'", (op_id,)).fetchall():
                        self._use(connection, row)
                    self._set_op(connection, op_id, "active")
                return "active", connection.execute("SELECT import_id FROM host_op WHERE op_id = ?", (op_id,)).fetchone()[0]

    def _use(self, connection: sqlite3.Connection, pending: sqlite3.Row) -> None:
        set_id, slot = pending["set_id"], pending["slot"]
        present = self._slot(connection, set_id, slot)
        key = (set_id, slot, pending["op_id"])
        if present is not None and present["version"] > pending["version"]:  # typed by the user since
            connection.execute("DELETE FROM credential_slot WHERE set_id = ? AND slot = ? AND op_id = ? AND state = 'pending'", key)
            self._note(connection, set_id, "表格导入", slot, "已跳过：导入期间密码被手动修改过")
            return
        connection.execute("DELETE FROM credential_slot WHERE set_id = ? AND slot = ? AND state = 'active'", (set_id, slot))
        connection.execute("UPDATE credential_slot SET state = 'active', op_id = '' WHERE set_id = ? AND slot = ? AND op_id = ? AND state = 'pending'", key)
        _update(connection, "credential_set", {"state": "active", "op_id": "", "updated_at": now_text()}, "set_id = ?", set_id)
        self._note(connection, set_id, "表格导入", slot, "密码已更换" if present is not None else "首次保存")

    @staticmethod
    def _drop_pending(connection: sqlite3.Connection, op_id: str) -> None:
        connection.execute("DELETE FROM credential_slot WHERE op_id = ? AND state = 'pending'", (op_id,))
        connection.execute("DELETE FROM credential_set WHERE state = 'pending' AND set_id NOT IN (SELECT set_id FROM credential_slot)")

    def discard(self, op_id: str) -> str:
        """Also for an operation that is not known: if its ``stage`` still comes, it comes too late."""
        with self._lock:
            if not self._there():
                return "discarded"  # nothing can be staged without a vault either
            with self._write() as connection:
                if self._op(connection, op_id) == "active":
                    return "active"
                self._drop_pending(connection, op_id)
                self._set_op(connection, op_id, "discarded")
        return "discarded"

    # ------------------------------------------------------------------ backup and restore
    def export(self, password: Any, master_password: Any = None) -> bytes:
        """All passwords at once, so not for whoever finds the vault open. ``password``: of the backup."""
        # The page sends this password in a header when it restores: whatever a header cannot carry would never open again.
        if not isinstance(password, str) or not re.fullmatch(r"[\x21-\x7e](?:[\x20-\x7e]{0,254}[\x21-\x7e])?", password) or len(password) < MIN_BACKUP:
            raise invalid(f"备份口令至少 {MIN_BACKUP} 位，只能使用英文字母、数字和半角符号，且首尾不能是空格。")
        with self._lock:
            self._confirm(master_password)
            with self.db.read() as connection:
                sets = [self._exported(connection, owner)
                        for owner in connection.execute("SELECT * FROM credential_set WHERE state = 'active' ORDER BY rowid").fetchall()]
        raw = backup_file.pack({"created_at": now_text(), "sets": sets}, password, self._kdf, APP_VERSION)
        with self._write() as connection:
            _update(connection, "vault", {"backup_exported": 1}, "id = 1")
        return raw

    def _exported(self, connection: sqlite3.Connection, owner: sqlite3.Row) -> Row:
        slots = {}
        for slot in SLOTS:
            if (row := self._slot(connection, owner["set_id"], slot)) is not None:
                slots[slot] = {"password": self._password(connection, owner, row),
                               **{name: row[name] for name in ("changed_at", "expires_at", "expiry_policy", "last_success_at")}}
        history = connection.execute("SELECT action, slot, at, detail, note FROM credential_history WHERE set_id = ? ORDER BY id DESC LIMIT ?",
                                     (owner["set_id"], MAX_HISTORY)).fetchall()
        return {**{name: owner[name] for name in ("set_id", "asset_id", "endpoint_id", "label", "username", "active_slot", "created_at")},
                "slots": slots, "history": [dict(row) for row in reversed(history)]}

    def inspect(self, content: Row) -> tuple[list[Row], Row]:
        """The sets of a backup, checked, and what the page shows of them. Writes nothing."""
        try:
            sets = [_checked_set(raw) for raw in content["sets"]]
            created = str(datetime.fromisoformat(content["created_at"]).isoformat())
            if len({row["set_id"] for row in sets}) != len(sets):
                raise ValueError("two sets with one id")
        except (HostApiError, KeyError, TypeError, ValueError, AttributeError):
            raise HostApiError(422, "BACKUP_INVALID", "备份文件的内容不完整，无法恢复。没有改动任何内容。") from None
        assets = {row["asset_id"] for row in sets}
        warnings = []
        if (missing := len(assets - set(self._asset_names(assets)))) and assets:
            warnings.append(f"其中 {missing} 个资产不在当前台账中，恢复后其凭据暂时没有对应的设备。")
        return sets, {"asset_count": len(assets), "set_count": len(sets), "created_at": created, "warnings": warnings,
                      "summary": f"包含 {len(assets)} 个资产的 {len(sets)} 组凭据，创建于 {created.replace('T', ' ')}。"}

    def restore(self, sets: list[Row], mode: Any) -> int:
        """All or nothing. ``merge``: the later password of each slot stays. ``replace``: only the backup stays, except
        for what an import has on its way."""
        if mode not in ("merge", "replace"):
            raise invalid("恢复方式只能是 merge 或 replace。")
        with self._lock:
            self._require_key()
            try:
                save_copy(self.db, APP_VERSION)
            except (OSError, sqlite3.Error):
                logger.error("恢复前的保险箱备份失败")
                raise HostApiError(507, "VAULT_BACKUP_FAILED", "恢复前无法备份现有保险箱，请检查磁盘空间和 data/ledger-backups 的权限。没有改动任何内容。") from None
            with self._write() as connection:
                if mode == "replace":
                    connection.execute("DELETE FROM credential_slot WHERE state = 'active'")
                    connection.execute("DELETE FROM credential_history")
                    connection.execute("DELETE FROM credential_set WHERE set_id NOT IN (SELECT set_id FROM credential_slot)")
                    connection.execute("""UPDATE credential_set SET state = 'pending', active_slot = 'unknown',
                        op_id = (SELECT MIN(op_id) FROM credential_slot WHERE credential_slot.set_id = credential_set.set_id)""")
                return sum(self._restore_set(connection, raw) for raw in sets)

    def _restore_set(self, connection: sqlite3.Connection, raw: Row) -> bool:
        """Whether anything of it was taken."""
        set_id = raw["set_id"]
        owner = connection.execute("SELECT * FROM credential_set WHERE set_id = ?", (set_id,)).fetchone()
        if owner is not None and owner["asset_id"] != raw["asset_id"]:
            raw = {**raw, "set_id": (set_id := uuid.uuid4().hex)}  # by chance the same name, for another device
            owner = None
        fields = {name: raw[name] for name in ("endpoint_id", "label", "username", "active_slot")}
        fresh = owner is None or owner["state"] == "pending"
        if owner is None:
            _insert(connection, "credential_set", {"set_id": set_id, "asset_id": raw["asset_id"], **fields, "created_at": raw["created_at"], "updated_at": now_text()})
        elif fresh:
            _update(connection, "credential_set", {**fields, "state": "active", "op_id": "", "updated_at": now_text()}, "set_id = ?", set_id)
        if fresh:
            for entry in raw["history"]:
                self._note(connection, set_id, entry["action"], entry["slot"], entry["detail"], entry["note"], entry["at"])
        taken = fresh
        for slot, saved in raw["slots"].items():
            present = self._slot(connection, set_id, slot)
            if present is not None and present["changed_at"] >= saved["changed_at"]:
                continue
            self._store(connection, set_id, raw["asset_id"], slot, **saved)
            self._note(connection, set_id, "从备份恢复", slot)
            taken = True
        if taken and not fresh:
            self._touched(connection, set_id)
        return taken


def _checked_set(raw: Row) -> Row:
    slots = {}
    for slot, saved in raw["slots"].items():
        slots[clean_slot(slot)] = {
            "password": clean_password(saved["password"]), "changed_at": datetime.fromisoformat(saved["changed_at"]).isoformat(),
            "expires_at": clean_date(saved.get("expires_at")), "expiry_policy": clean_text(saved.get("expiry_policy"), 100, "") or None,
            "last_success_at": clean_date(saved.get("last_success_at"))}
    active = raw["active_slot"] if raw["active_slot"] in slots else "unknown"
    history = [{"action": clean_text(entry["action"], 100, ""), "slot": entry["slot"] if entry.get("slot") in SLOTS else None,
                "at": datetime.fromisoformat(entry["at"]).isoformat(), "detail": clean_text(entry.get("detail"), 500, ""),
                "note": clean_text(entry.get("note"), 200, "")} for entry in raw["history"][:MAX_HISTORY]]
    return {"set_id": valid_id(raw["set_id"], ""), "asset_id": valid_id(raw["asset_id"], ""), "active_slot": active, "slots": slots, "history": history,
            "endpoint_id": clean_text(raw.get("endpoint_id"), 80, "") or None, "created_at": datetime.fromisoformat(raw["created_at"]).isoformat(),
            **{name: clean_text(raw.get(name), _SET_TEXTS[name], "") for name in ("label", "username")}}


def _insert(connection: sqlite3.Connection, table: str, row: Row) -> None:
    connection.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def _update(connection: sqlite3.Connection, table: str, row: Row, where: str, *values: Any) -> None:
    connection.execute(f"UPDATE {table} SET {', '.join(f'{name} = ?' for name in row)} WHERE {where}", [*row.values(), *values])
