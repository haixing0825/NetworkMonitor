"""Upgrade safety guard: blocks startup when an existing install cannot be upgraded safely."""
from __future__ import annotations


class UpgradeBlocked(RuntimeError):
    """Startup must stop; ``reason`` says why and ``hint`` tells the user what to do."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__(reason, hint)
        self.reason = reason
        self.hint = hint

    def __str__(self) -> str:
        return self.reason
