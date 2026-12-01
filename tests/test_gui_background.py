"""Dialog background work always ends its "in progress" state (B6)."""
from __future__ import annotations

import gc
import queue
import time
import tkinter as tk
import unittest
from unittest import mock

from app.core import snmp_check
from app.gui.background import run_in_background


def _pump(root: tk.Tk, until, timeout: float = 5.0) -> None:
    """Run the real mainloop (worker-thread after() calls require it) until done."""
    deadline = time.monotonic() + timeout

    def check() -> None:
        if until() or time.monotonic() > deadline:
            root.quit()
            return
        root.after(20, check)

    root.after(0, check)
    root.mainloop()


class RunInBackgroundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(gc.collect)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def test_result_goes_to_on_done(self) -> None:
        got: list = []
        run_in_background(self.root, lambda: 42, got.append, on_error=lambda e: got.append(("err", e)), name="t")
        _pump(self.root, lambda: got)
        self.assertEqual(got, [42])

    def test_exception_goes_to_on_error_on_the_tk_thread(self) -> None:
        import threading

        got: list = []

        def boom() -> None:
            raise RuntimeError("device unreachable")

        def on_error(error: Exception) -> None:
            got.append((str(error), threading.current_thread() is threading.main_thread()))

        with self.assertLogs("network_monitor", level="ERROR"):
            run_in_background(self.root, boom, lambda r: got.append(r), on_error=on_error, name="t")
            _pump(self.root, lambda: got)
        self.assertEqual(got, [("device unreachable", True)])

    def test_failing_locator_scan_restores_the_button(self) -> None:
        # Regression: an exception in the worker left the dialog stuck in
        # "定位中..." with a disabled button for good.
        from app.gui.locator_dialog import EndpointLocatorDialog

        dialog = EndpointLocatorDialog(self.root, [])
        dialog.query_var.set("10.0.0.8")
        with mock.patch("app.gui.locator_dialog.locate_endpoint", side_effect=RuntimeError("SNMP 崩溃")), \
                self.assertLogs("network_monitor", level="ERROR"):
            dialog._run_locate()
            _pump(self.root, lambda: str(dialog.scan_btn.cget("state")) == "normal")
        self.assertEqual(str(dialog.scan_btn.cget("state")), "normal")
        self.assertIn("SNMP 崩溃", dialog.summary_var.get())
        self.assertFalse(dialog._scanning)
        dialog.destroy()


class DiscoveryDoneSignalTests(unittest.TestCase):
    def test_probe_exception_still_signals_done(self) -> None:
        results: queue.Queue = queue.Queue()
        with mock.patch.object(snmp_check, "_probe_discovery_host", side_effect=RuntimeError("bad")):
            with self.assertRaises(RuntimeError):
                snmp_check.discover_snmp_devices(["10.0.0.1"], result_queue=results)
        items = []
        while not results.empty():
            items.append(results.get())
        self.assertIn({"done": True}, items)


if __name__ == "__main__":
    unittest.main()
