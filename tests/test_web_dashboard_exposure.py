"""The web dashboard refuses to serve the LAN without a password (C1)."""
from __future__ import annotations

import gc
import logging
import tkinter as tk
import unittest
from unittest import mock

from app.core.web_server import ReadOnlyWebDashboardServer, is_loopback_host
from app.utils.config import DEFAULT_SETTINGS


def _server() -> ReadOnlyWebDashboardServer:
    return ReadOnlyWebDashboardServer(get_state=lambda: {}, logger=logging.getLogger("network_monitor"))


class LoopbackDetectionTests(unittest.TestCase):
    def test_only_loopback_addresses_count_as_local(self) -> None:
        for host in ("127.0.0.1", "127.8.9.10", "::1", "[::1]", "localhost", "LOCALHOST"):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("0.0.0.0", "::", "192.168.1.20", "10.0.0.5", "monitor.lan", ""):
            self.assertFalse(is_loopback_host(host), host)


class ServerStartTests(unittest.TestCase):
    def test_all_interfaces_without_password_is_refused(self) -> None:
        # Regression: 0.0.0.0 with no password exposed every device's
        # address, topology and outages to the whole LAN.
        server = _server()
        with self.assertLogs("network_monitor", level="WARNING"):
            ok, message = server.start("0.0.0.0", 0, "")
        self.assertFalse(ok)
        self.assertIn("密码", message)
        self.assertFalse(server.is_running)

    def test_exposed_with_password_and_local_without_password_still_start(self) -> None:
        for host, password in (("0.0.0.0", "8642"), ("127.0.0.1", "")):
            with self.subTest(host=host):
                server = _server()
                ok, _message = server.start(host, 0, password)
                self.addCleanup(server.stop)
                self.assertTrue(ok)
                self.assertTrue(server.is_running)


class SettingsDialogValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(gc.collect)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def _try_save(self, host: str, password: str) -> tuple[list, mock.Mock]:
        from app.gui.config_dialog import SettingsDialog

        saved: list = []
        dialog = SettingsDialog(self.root, dict(DEFAULT_SETTINGS), saved.append)
        dialog.web_enabled_var.set(True)
        dialog.web_host_var.set(host)
        dialog.web_pass_var.set(password)
        with mock.patch("app.gui.config_dialog.messagebox.showerror") as error, \
                mock.patch("app.gui.config_dialog.messagebox.showinfo"), \
                mock.patch("app.gui.config_dialog.messagebox.askyesno", return_value=True):
            dialog._save()
        try:
            dialog.destroy()
        except tk.TclError:
            pass
        return saved, error

    def test_exposed_host_without_password_cannot_be_saved(self) -> None:
        saved, error = self._try_save("0.0.0.0", "")
        self.assertEqual(saved, [])
        self.assertTrue(error.called)
        self.assertIn("密码", error.call_args.args[1])

    def test_exposed_host_with_password_is_saved(self) -> None:
        saved, error = self._try_save("0.0.0.0", "8642")
        self.assertFalse(error.called)
        self.assertEqual(saved[0]["web_dashboard_host"], "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
