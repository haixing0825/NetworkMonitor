"""Backward-compatible import path; the tray lives in app.core.tray."""
from app.core.tray import TrayIcon, _build_tray_image  # noqa: F401
