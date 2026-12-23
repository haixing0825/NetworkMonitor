"""Pure state policy for local desktop sound/light alarm transitions.

The policy deliberately knows nothing about Tkinter, Windows sounds, or the
system tray.  Monitor results are delivered to it on Tk's main thread, then
the GUI performs any visible or audible action.  Keeping this part pure makes
threshold and recovery behavior safe to test without a display or speakers.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.maintenance import is_target_muted

if TYPE_CHECKING:
    from app.core.maintenance_keeper import Phase


def as_bool(value: object, default: bool = True) -> bool:
    """Accept JSON booleans and common hand-edited true/false spellings."""
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"false", "0", "no", "off", ""}:
            return False
        if normalized in {"true", "1", "yes", "on"}:
            return True
    return bool(value)


class DesktopAlertPolicy:
    """Emit one local outage alert and one recovery event per incident."""

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        self._states: dict[str, dict[str, int | bool]] = {}

    def update_settings(self, settings: dict[str, Any]) -> None:
        """Use newly saved settings without losing state for active targets."""
        self.settings = settings

    def reset(self) -> None:
        """Forget current incidents after the user disables local alerts."""
        self._states.clear()

    def sync_targets(self, targets: list[dict[str, Any]]) -> None:
        """Drop state for deleted or locally disabled targets after a config save."""
        enabled_keys = {self._key(target) for target in targets if self._is_enabled(target)}
        self._states = {key: state for key, state in self._states.items() if key in enabled_keys}
        for target in targets:  # not monitored for a while: failures from before are not in a row
            state = self._states.get(self._key(target))
            if state is not None and not target.get("enabled", True) and not state["outage_open"]:
                state["failures"] = 0

    def rename_keys(self, renames: dict[str, str]) -> None:
        """Targets got another name or address; an outage goes on."""
        states = {key: state for key, state in self._states.items() if key not in renames and key not in renames.values()}
        self._states = {**states, **{new: self._states[old] for old, new in renames.items() if old in self._states}}

    @staticmethod
    def _key(target: dict[str, Any]) -> str:
        return "|".join(
            str(target.get(field, "")) for field in ("name", "address", "check_type")
        )

    def process(self, target: dict[str, Any], result: dict[str, Any], phase: Phase | None = None) -> str | None:
        """Return ``alert`` / ``recovery`` once per incident, otherwise ``None``.

        ``phase`` is what maintenance means for the target now (``MaintenanceKeeper.phase``), the
        same answer that the webhook gets. ``cleared``: an alarm from before ended during
        maintenance; it is over, but nobody is to be disturbed.

        The existing per-target alert switch controls both the enterprise
        WeCom route and this desktop route.  A hand-edited target may also use
        ``desktop_alert_enabled: false`` to suppress only local prompts.
        """
        key = self._key(target)
        if not self._is_enabled(target):
            self._states.pop(key, None)
            return None

        status = str(result.get("status", "unknown")).lower()
        if status == "unknown":
            # R2.1: unknown neither opens nor closes an incident.
            return None
        state = self._states.setdefault(key, {"failures": 0, "outage_open": False})
        quiet = is_target_muted(target) or phase is not None and phase.name == "active"
        if status == "up":
            was_open = bool(state["outage_open"])
            state["failures"] = 0
            state["outage_open"] = False
            return ("cleared" if quiet else "recovery") if was_open else None
        if quiet or phase is not None and phase.name == "grace":
            return None
        if phase is not None:  # due: it had its time to come back
            state["outage_open"] = True
            return "alert"

        state["failures"] = int(state["failures"]) + 1
        if bool(state["outage_open"]):
            return None
        if int(state["failures"]) < self._failure_threshold():
            return None

        state["outage_open"] = True
        return "alert"

    def _is_enabled(self, target: dict[str, Any]) -> bool:
        return as_bool(self.settings.get("desktop_alert_enabled", True)) and as_bool(
            target.get("alert_enabled", True)
        ) and as_bool(target.get("desktop_alert_enabled", True))

    def _failure_threshold(self) -> int:
        try:
            return max(1, int(self.settings.get("failure_threshold", 3)))
        except (TypeError, ValueError):
            return 3
