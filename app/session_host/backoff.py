"""Wrong passwords have to wait, each time longer. Used under the lock of the vault."""
from __future__ import annotations

import math
from collections.abc import Callable

from app.session_host.errors import HostApiError

FREE_TRIES = 5
FIRST_WAIT, LONGEST_WAIT = 30, 900


class Backoff:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._failures = 0
        self._until = 0.0

    def check(self) -> None:
        """Before a password is looked at, even a right one."""
        left = math.ceil(self._until - self._clock())
        if left > 0:
            raise HostApiError(429, "RETRY_LATER", f"密码错误次数过多，请 {left} 秒后重试。", retry_after_seconds=left)

    def failed(self) -> HostApiError:
        """The answer. Not 401: the page takes that for a lost session, and would send the password again."""
        self._failures += 1
        if self._failures >= FREE_TRIES:
            self._until = self._clock() + min(FIRST_WAIT * 2 ** min(self._failures - FREE_TRIES, 10), LONGEST_WAIT)
        return HostApiError(403, "WRONG_PASSWORD", "主密码不正确。")

    def succeeded(self) -> None:
        self._failures, self._until = 0, 0.0
