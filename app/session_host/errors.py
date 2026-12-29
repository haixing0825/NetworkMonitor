"""What the host answers when it refuses something. No message repeats an input: it may be a password."""
from __future__ import annotations

from typing import Any


class HostApiError(Exception):
    """``message`` can be shown; ``extra`` goes with it."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(code)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def body(self) -> dict[str, Any]:
        """The same form as the daemon's answers."""
        return {"code": self.code, "detail": {"code": self.code, "message": self.message, **self.extra}}


def invalid(message: str) -> HostApiError:
    return HostApiError(400, "INVALID_INPUT", message)


def vault_locked() -> HostApiError:
    return HostApiError(423, "VAULT_LOCKED", "保险箱已锁定，请先解锁。")


def import_not_found() -> HostApiError:
    return HostApiError(404, "IMPORT_NOT_FOUND", "导入文件已过期，请重新选择文件。")
