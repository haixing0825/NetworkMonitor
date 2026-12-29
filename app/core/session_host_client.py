"""The daemon's side of the session host: is it there, tickets for the page, and the internal calls."""
from __future__ import annotations

import http.client
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.session_host_protocol import (
    ACTIONS,
    CONTRACT_VERSION,
    DISCOVERY_FILE,
    INTERNAL_PREFIX,
    MIN_SECRET_LENGTH,
    issue_ticket,
    sign_request,
)
from app.utils.lock_order import require_none_held

MAX_ANSWER_BYTES = 32 * 1024 * 1024
_SECRET_NAMES = re.compile(r"pass|pwd|secret|private_?key|token|密码|口令", re.IGNORECASE)


LOCKED = "VAULT_LOCKED"
# A refusal that is about the moment, or about who asks, and not about what was asked for.
_FOR_NOW = (401, 403, 408, 423, 425, 429, 503)


class HostError(Exception):
    """``status``: what the host answered with, 0 without an answer that is one of the host's: another program may
    have its port by now."""

    def __init__(self, code: str, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    @property
    def later(self) -> bool:
        """The host is not there or cannot do anything now: other requests would fare no better."""
        return self.status == 0 or self.status in _FOR_NOW

    @property
    def final(self) -> bool:
        """The same request will never be accepted."""
        return 400 <= self.status < 500 and not self.later

    @property
    def http_status(self) -> int:
        """For the page that asked the daemon."""
        return 423 if self.code == LOCKED else 503 if self.code == "HOST_NOT_RUNNING" else 502


def host_not_running() -> HostError:
    return HostError("HOST_NOT_RUNNING", "登录会话组件未启动，保险箱和 Excel 导入暂不可用；监控不受影响。")


@dataclass(frozen=True)
class HostInfo:
    port: int
    secret: str

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _names_a_secret(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_SECRET_NAMES.search(str(name)) or _names_a_secret(item) for name, item in value.items())
    return isinstance(value, list) and any(map(_names_a_secret, value))


class SessionHostClient:
    def __init__(self, runtime_dir: Callable[[], Path] | None = None, timeout: float = 10.0) -> None:
        self._runtime_dir = runtime_dir
        self.timeout = timeout

    def _directory(self) -> Path:
        if self._runtime_dir is not None:
            return self._runtime_dir()
        from app.desktop_shell import default_runtime_dir

        return default_runtime_dir()

    def discover(self) -> HostInfo | None:
        """What the host has written about itself; it may be gone since."""
        try:
            info = json.loads((self._directory() / DISCOVERY_FILE).read_text(encoding="utf-8"))
            port, secret = info["port"], info["secret"]
            if (info["contract_version"] != CONTRACT_VERSION or type(port) is not int or not 1 <= port <= 65535
                    or not isinstance(secret, str) or len(secret) < MIN_SECRET_LENGTH):
                return None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return HostInfo(port, secret)

    def call(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        """Raises ``HostError``. Never while a lock is held."""
        if action not in ACTIONS:
            raise ValueError(action)
        require_none_held(f"session host {action}")
        if (info := self.discover()) is None:
            raise host_not_running()
        data = json.dumps(body, ensure_ascii=False).encode()
        # Straight to 127.0.0.1: no proxy settings, no redirects.
        connection = http.client.HTTPConnection("127.0.0.1", info.port, timeout=self.timeout)
        try:
            connection.request("POST", INTERNAL_PREFIX + action, data,
                               {"Content-Type": "application/json", **sign_request(info.secret, action, data)})
            response = connection.getresponse()
            raw = response.read(MAX_ANSWER_BYTES + 1)
        except (ConnectionRefusedError, ConnectionResetError, http.client.RemoteDisconnected):
            raise host_not_running() from None
        except (OSError, http.client.HTTPException):
            raise HostError("HOST_NO_ANSWER", "登录会话组件没有响应，请稍后重试；监控不受影响。") from None
        finally:
            connection.close()
        try:
            answer = json.loads(raw) if len(raw) <= MAX_ANSWER_BYTES else None
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise HostError("HOST_CONTRACT_VIOLATION", "登录会话组件的回复格式不正确，请确认各组件版本一致。")
        if response.status >= 400:
            code = str(answer.get("code") or "")
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,40}", code):
                raise HostError("HOST_ERROR", "登录会话组件拒绝了这个请求。")
            raise HostError(code, "保险箱已锁定，请先解锁后再提交含密码的导入。" if code == LOCKED else "登录会话组件拒绝了这个请求。", response.status)
        if _names_a_secret(answer):
            raise HostError("HOST_CONTRACT_VIOLATION", "登录会话组件的回复中有不应出现的字段，已丢弃。", response.status)
        return answer

    def ticket(self, origin: str) -> dict[str, Any]:
        """For the page at ``origin``. Asks the host first whether it is really there."""
        self.call("status", {})
        if (info := self.discover()) is None:
            raise host_not_running()
        ticket, seconds = issue_ticket(info.secret, origin)
        return {"ticket": ticket, "expires_in": seconds, "host_url": info.url, "contract_version": CONTRACT_VERSION}
