"""Logins to devices by SSH, for the terminal of the page. ``ssh_ws`` carries what is typed and shown.

* A password goes only to the address that the ledger has for this endpoint of this asset, whatever the request says.
* No password leaves before the key of the host is known to be the one that the user has trusted. When the user is
  asked, the connection is closed; it is made again after the answer, and the key is looked at again.
* One password, once: a login that fails ends there. Devices lock accounts, so the other slot is the user's decision.
* Nothing outlives the lock of the vault, not even what was still connecting then.
* paramiko is used as it is. What ``app.core.config_backup`` switches on for old switches is of the daemon's process.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.session_host.errors import HostApiError, invalid, vault_locked
from app.session_host.ledger_view import endpoint_changed, find_endpoint
from app.session_host.trust_store import TrustStore, host_port_of
from app.session_host.vault import SLOTS, Vault, clean_text, now_text, valid_id

Row = dict[str, Any]
KEY = "key"
CONNECT_SECONDS, HANDSHAKE_SECONDS, AUTH_SECONDS, KEEPALIVE_SECONDS = 10.0, 15.0, 20.0, 30
DECIDE_SECONDS, TICKET_SECONDS = 300, 60
MAX_SESSIONS, MAX_COLS, MAX_ROWS, CHUNK = 16, 1000, 1000, 32768
CONNECTING, UNTRUSTED, CHANGED, FAILED, READY = "connecting", "host_key_untrusted", "host_key_changed", "auth_failed", "ready"
LOCKED, CLOSED = "vault locked", "closed"  # why a session was ended by us
PATH = "/api/host/ssh/ws/"
KEY_FILES = ("id_ed25519", "id_ecdsa", "id_rsa")
LOG_CHANNEL = "network_monitor.session_host.ssh"
logging.getLogger(LOG_CHANNEL).setLevel(logging.CRITICAL + 1)  # paramiko writes tracebacks for each device that hangs up


def fingerprint_of(key: Any) -> str:
    """As ``ssh-keygen -l`` shows it."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


def clean_size(value: Any, most: int) -> int:
    if type(value) is not int or not 1 <= value <= most:
        raise invalid("终端的行数或列数不正确。")
    return value


def session_not_found() -> HostApiError:
    return HostApiError(404, "SSH_SESSION_NOT_FOUND", "SSH 会话不存在或已结束，请重新连接。")


@contextmanager
def own_key() -> Iterator[Any]:
    """The key of this Windows or Linux user: the first of the agent, else the first file. One, because each that a
    device refuses counts there as a failed login."""
    import paramiko

    agent = paramiko.Agent()
    try:
        if keys := agent.get_keys():
            yield keys[0]
            return
        path = next((path for name in KEY_FILES if (path := Path.home() / ".ssh" / name).is_file()), None)
        if path is None:
            raise HostApiError(409, "SSH_KEY_UNAVAILABLE", "没有找到可用的 SSH 私钥（ssh-agent 或用户目录下的 .ssh）。")
        try:
            key = paramiko.PKey.from_path(path)
        except (paramiko.SSHException, OSError, ValueError, TypeError):
            raise HostApiError(409, "SSH_KEY_UNAVAILABLE", "SSH 私钥无法读取；如果它有口令，请先加入 ssh-agent。") from None
        yield key
    finally:
        agent.close()


@dataclass(eq=False)
class SshSession:
    session_id: str
    origin: str
    asset_id: str
    endpoint_id: str
    host: str
    port: int
    username: str
    set_id: str
    slot: str
    cols: int
    rows: int
    status: str = CONNECTING
    started_at: str = field(default_factory=now_text)
    last_activity_at: str = field(default_factory=now_text)
    until: float = 0.0  # for a decision of the user, or for the ticket
    ticket: str = field(default="", repr=False)
    attached: bool = False
    key_type: str = ""
    fingerprint: str = ""
    closed: str = ""
    transport: Any = None
    channel: Any = None
    on_end: Callable[[], None] | None = None

    def shut(self) -> None:
        # Not ``channel.close()``: it sends something, and would wait for a device that has stopped to read.
        if self.transport is not None:
            self.transport.close()
        if self.on_end is not None:
            self.on_end()

    def read(self) -> bytes:
        """Waits. Empty at the end."""
        try:
            data = self.channel.recv(CHUNK)
        except (OSError, EOFError):
            return b""
        self.last_activity_at = now_text()
        return data

    def shown(self) -> Row:
        return {"ssh_session_id": self.session_id, "asset_id": self.asset_id, "endpoint_id": self.endpoint_id, "host": self.host, "port": self.port,
                "username": self.username, "status": self.status, "auth_slot_used": self.slot, "started_at": self.started_at, "last_activity_at": self.last_activity_at}


class SshManager:
    def __init__(self, vault: Vault, trust: TrustStore, clock: Callable[[], float]) -> None:
        self._vault, self._trust, self._clock = vault, trust, clock
        self._lock = threading.Lock()  # never held while something is waited for
        self._sessions: dict[str, SshSession] = {}
        self.usable = True  # False: this installation has no WebSockets

    # ---- what the page asks for
    def open(self, body: Row, origin: str) -> Row:
        if not self.usable:
            raise HostApiError(501, "SSH_TERMINAL_UNAVAILABLE", "此安装缺少 WebSocket 组件（wsproto），内置终端不可用；请使用外部终端。")
        since = self._vault.lock_generation
        self._vault.require_unlocked()
        asset_id, endpoint_id = valid_id(body.get("asset_id"), "资产编号"), valid_id(body.get("endpoint_id"), "入口编号")
        asked = host_port_of(body.get("host"), body.get("port", 22))
        cols, rows = clean_size(body.get("cols", 120), MAX_COLS), clean_size(body.get("rows", 36), MAX_ROWS)
        username, slot = clean_text(body.get("username"), 128, "登录账号"), body.get("auth_slot") or None
        if slot not in (None, KEY, *SLOTS):
            raise invalid("认证方式只能是 A、B 或 key。")
        row = find_endpoint(self._vault.data_dir, asset_id, endpoint_id)
        if row["scheme"] != "ssh":
            raise invalid("该入口不是 SSH 登录方式。")
        host, port = row["host"], row["port"] or 22
        if host_port_of(host, port) != asked:  # the page shows another device than the one that would get the password
            raise endpoint_changed()
        set_id = ""
        if slot != KEY:
            set_id, slot, username = self._vault.find_login(asset_id, endpoint_id, username, slot)
        else:
            with own_key():  # is there one at all?
                pass
        if not username:
            raise invalid("请填写 SSH 登录账号。")
        session = SshSession(secrets.token_urlsafe(18), origin, asset_id, endpoint_id, str(host), port, username, set_id, str(slot), cols, rows)
        with self._lock:
            if since != self._vault.lock_generation:  # ``close_all`` of that locking has gone by already
                raise vault_locked()
            if len(self._sessions) >= MAX_SESSIONS:
                raise HostApiError(409, "SSH_SESSION_LIMIT", f"最多同时打开 {MAX_SESSIONS} 个 SSH 会话，请先关闭不用的会话。")
            self._sessions[session.session_id] = session
        with self._working(session):
            return self._connect(session)

    def trust_host_key(self, session_id: str, body: Row) -> Row:
        fingerprint, accept_change = body.get("fingerprint"), body.get("accept_change", False)
        if not isinstance(fingerprint, str) or type(accept_change) is not bool:
            raise invalid("请求格式不正确。")
        self._vault.require_unlocked()
        with self._lock:
            session = self._get(session_id)
            if session.status not in (UNTRUSTED, CHANGED):
                raise HostApiError(409, "SSH_SESSION_STATE", "该 SSH 会话不在等待核对主机密钥的状态。")
            if not hmac.compare_digest(fingerprint.encode(), session.fingerprint.encode()):
                raise HostApiError(409, "HOST_KEY_MISMATCH", "确认的指纹与设备给出的不一致，未登录。")
        place = host_port_of(session.host, session.port)
        known = self._trust.host_key(place)
        if known is not None and known["sha256_fingerprint"] != fingerprint and not accept_change:
            raise HostApiError(409, "HOST_KEY_CHANGED", "SSH 主机密钥已变化，需要明确确认接受新密钥后才能继续。")
        with self._lock:
            if session.closed or session.status == CONNECTING:  # answered twice, or ended meanwhile
                raise session_not_found()
            session.status = CONNECTING
        with self._working(session):
            self._trust.keep_host_key(place, session.key_type, fingerprint, session.started_at)
            return self._connect(session)

    def list(self) -> Row:
        with self._lock:
            items = [session.shown() for session in self._sessions.values() if session.status != CONNECTING]
        return {"items": items, "active_count": sum(item["status"] == READY for item in items)}

    def close(self, session_id: str) -> Row:
        with self._lock:
            session = self._get(session_id)
        self.end(session)
        return {"closed": True}

    # ---- the ends
    def end(self, session: SshSession, reason: str = CLOSED) -> None:
        with self._lock:
            session.closed = session.closed or reason
            self._sessions.pop(session.session_id, None)
        session.shut()

    def close_all(self, reason: str = LOCKED) -> None:
        with self._lock:
            ended = list(self._sessions.values())
        for session in ended:
            self.end(session, reason)

    def tick(self) -> None:
        """What waits for nobody any more."""
        now = self._clock()
        with self._lock:
            ended = [session for session in self._sessions.values() if session.status != CONNECTING and not session.attached and session.until <= now]
        for session in ended:
            self.end(session)

    def _get(self, session_id: str) -> SshSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise session_not_found()
        return session

    # ---- connecting
    @contextmanager
    def _working(self, session: SshSession) -> Iterator[None]:
        """Whatever goes wrong, nothing stays open."""
        import paramiko

        try:
            yield
            if session.closed:
                raise vault_locked() if session.closed == LOCKED else session_not_found()
        except BaseException as error:
            ended = session.closed
            self.end(session)
            if ended:  # the fault is only what our own closing looks like
                raise (vault_locked() if ended == LOCKED else session_not_found()) from None
            if isinstance(error, paramiko.ssh_exception.IncompatiblePeer):
                raise HostApiError(502, "SSH_ALGORITHM_UNSUPPORTED", "设备只支持过时的 SSH 加密算法，内置终端无法连接；请升级设备或使用外部终端。") from None
            if isinstance(error, (OSError, EOFError, paramiko.SSHException)):
                raise HostApiError(502, "SSH_CONNECT_FAILED", "无法建立 SSH 连接，请检查地址、端口和设备的 SSH 服务。") from None
            raise

    def _connect(self, session: SshSession) -> Row:
        import paramiko

        place = host_port_of(session.host, session.port)
        known = self._trust.host_key(place)
        connection = socket.create_connection((session.host, session.port), timeout=CONNECT_SECONDS)
        try:
            transport = paramiko.Transport(connection)
        except BaseException:
            connection.close()
            raise
        transport.set_log_channel(LOG_CHANNEL)
        transport.banner_timeout = transport.handshake_timeout = HANDSHAKE_SECONDS
        transport.auth_timeout = AUTH_SECONDS
        with self._lock:
            session.transport = transport
            if session.closed:
                transport.close()
                connection.close()
                raise EOFError
        if known is not None:
            _ask_for(transport, known["key_type"])
        transport.start_client(timeout=HANDSHAKE_SECONDS)
        key = transport.get_remote_server_key()
        session.key_type, session.fingerprint = key.get_name(), fingerprint_of(key)
        if known is None or not hmac.compare_digest(known["sha256_fingerprint"].encode(), session.fingerprint.encode()):
            return self._ask(session, known)
        if not self._login(session):
            answer = {"ssh_session_id": session.session_id, "status": FAILED, "auth_slot_used": session.slot, "host_key_fingerprint": session.fingerprint,
                      "message": "SSH 登录失败，已停止，未尝试其他密码。请核对账号和密码后再手动重试，以免账号被锁定。"}
            self.end(session)
            session.closed = ""  # an answer, not a fault
            return answer
        channel = transport.open_session(timeout=HANDSHAKE_SECONDS)
        channel.settimeout(HANDSHAKE_SECONDS)
        channel.set_combine_stderr(True)
        channel.get_pty(term="xterm-256color", width=session.cols, height=session.rows)
        channel.invoke_shell()
        channel.settimeout(None)
        transport.set_keepalive(KEEPALIVE_SECONDS)
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            session.channel, session.ticket, session.until, session.status = channel, ticket, self._clock() + TICKET_SECONDS, READY
        return {"ssh_session_id": session.session_id, "status": READY, "ws_path": PATH + session.session_id, "ws_ticket": ticket,
                "auth_slot_used": session.slot, "host_key_fingerprint": session.fingerprint}

    def _ask(self, session: SshSession, known: Row | None) -> Row:
        session.transport.close()
        with self._lock:
            session.transport, session.until = None, self._clock() + DECIDE_SECONDS
            session.status = UNTRUSTED if known is None else CHANGED
        shown = {"ssh_session_id": session.session_id, "status": session.status, "host_key_type": session.key_type, "host_key_fingerprint": session.fingerprint}
        if known is None:
            return {**shown, "message": "首次连接该 SSH 设备，请核对主机密钥指纹"}
        return {**shown, "expected_fingerprint": known["sha256_fingerprint"], "message": "高危警告：SSH 主机密钥指纹已变化，已阻断登录！"}

    def _login(self, session: SshSession) -> bool:
        """Once."""
        import paramiko

        transport = session.transport
        try:
            if session.slot == KEY:
                with own_key() as key:
                    more = transport.auth_publickey(session.username, key)
            else:
                password = self._vault.password(session.set_id, session.slot)
                if session.closed:  # locked, and opened again since
                    raise EOFError
                more = transport.auth_password(session.username, password)
        except paramiko.AuthenticationException:
            if session.closed:
                raise
            return False
        return not more and transport.is_authenticated()  # ``more``: the device wants a second factor, which we do not have

    # ---- the terminal (``ssh_ws``)
    def attach(self, session_id: str, ticket: str, origin: str) -> SshSession | None:
        """For the page that has opened it, once."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.status != READY or not session.ticket or session.origin != origin or session.until <= self._clock():
                return None
            if not hmac.compare_digest(session.ticket.encode(), ticket.encode("utf-8", "replace")):
                return None
            session.ticket, session.attached = "", True
            return session

    def write(self, session: SshSession, data: bytes) -> None:
        """Waits while the device does not read. Somebody types: the vault is in use."""
        self._vault.touch()
        session.last_activity_at = now_text()
        session.channel.sendall(data)

    @staticmethod
    def resize(session: SshSession, cols: int, rows: int) -> None:
        session.channel.resize_pty(width=cols, height=rows)


def _ask_for(transport: Any, key_type: str) -> None:
    """The kind of key that is known first, else a device that has got a second one would seem to be another."""
    options = transport.get_security_options()
    same = [name for name in options.key_types if name == key_type or key_type == "ssh-rsa" and name.startswith("rsa-")]
    options.key_types = [*same, *(name for name in options.key_types if name not in same)]
