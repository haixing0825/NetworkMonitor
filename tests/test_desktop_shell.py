import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


class DesktopWindowBridgeTests(unittest.TestCase):
    def setUp(self):
        from app.desktop_shell import DesktopWindowBridge

        self.window = mock.Mock()
        self.bridge = DesktopWindowBridge(self.window)

    def test_native_close_with_sessions_dispatches_off_gui_thread(self):
        sent = threading.Event()
        threads = []

        def dispatch(script):
            threads.append(threading.get_ident())
            sent.set()

        self.window.evaluate_js.side_effect = dispatch
        self.assertEqual(self.bridge.set_active_sessions(2), {"ok": True, "active_sessions": 2})
        self.assertIs(self.bridge.on_closing(), False)
        self.assertTrue(sent.wait(2))
        self.assertNotEqual(threads[0], threading.get_ident())
        self.window.evaluate_js.assert_called_once_with(
            "window.dispatchEvent(new CustomEvent('nm:request-window-close'))")
        self.window.destroy.assert_not_called()

    def test_empty_sessions_allow_native_close(self):
        self.assertTrue(self.bridge.on_closing())
        self.bridge.set_active_sessions(1)
        self.assertEqual(self.bridge.set_active_sessions(-1)["active_sessions"], 0)
        self.assertTrue(self.bridge.on_closing())
        self.window.evaluate_js.assert_not_called()

    def test_force_close_bypasses_native_guard(self):
        self.bridge.set_active_sessions(2)
        self.window.destroy.side_effect = lambda: self.assertTrue(self.bridge.on_closing())
        self.assertEqual(self.bridge.force_close(), {"ok": True, "action": "closed"})
        self.assertTrue(self.bridge.allow_close)
        self.window.destroy.assert_called_once_with()

    def test_tray_restore_and_shutdown_with_sessions(self):
        from app import desktop_shell

        self.bridge.set_active_sessions(2)
        self.assertEqual(self.bridge.minimize_to_tray(), {"ok": True, "action": "minimized_to_tray"})
        self.assertFalse(self.bridge.allow_close)
        self.window.destroy.side_effect = lambda: self.assertTrue(self.bridge.on_closing())
        with mock.patch.object(desktop_shell._NO_PROXY_OPENER, "open") as stream:
            stream.return_value.__enter__.return_value = [
                b"event: focus_window\n", b"\n", b"event: shutdown_window\n", b"\n"]
            desktop_shell.listen_for_window_events(
                {"port": 1, "wakeup_token": "test"}, self.window, threading.Event(), self.bridge)
        self.assertEqual(self.window.mock_calls, [
            mock.call.hide(), mock.call.restore(), mock.call.show(), mock.call.destroy()])
        self.assertEqual(self.bridge.active_sessions, 2)

    def test_native_failure_preserves_guard(self):
        self.window.hide.side_effect = self.window.destroy.side_effect = RuntimeError("failed")
        for action in (self.bridge.minimize_to_tray, self.bridge.force_close):
            self.assertEqual(action(), {"ok": False, "error": "failed"})
            self.assertFalse(self.bridge.allow_close)


class DesktopShellTests(unittest.TestCase):
    def test_parse_launch_args_and_runtime_discovery_wakeup(self) -> None:
        from app.desktop_shell import read_runtime_discovery, write_runtime_discovery
        from app.utils.autostart import parse_launch_args

        flags = parse_launch_args(["--autostart", "--browser", "--classic", "--ui-window"])
        self.assertEqual(flags, {"autostart": True, "browser_mode": True, "ui_window": True})

        with tempfile.TemporaryDirectory() as tmp:
            write_runtime_discovery(Path(tmp), port=19876, wakeup_token="tok-123")
            info = read_runtime_discovery(Path(tmp))
            self.assertEqual(info, {"port": 19876, "wakeup_token": "tok-123"})

    def test_supervisor_emits_focus_via_wakeup_stream_or_falls_back_to_browser_app(self) -> None:
        from app.desktop_shell import EXIT_WEBVIEW_UNAVAILABLE, WindowSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("<html></html>", encoding="utf-8")
            focused = []
            sup = WindowSupervisor(Path(tmp), lambda: boot, lambda: focused.append(True), mock.Mock())
            alive = mock.Mock()
            alive.poll.return_value = None
            sup._proc = alive
            sup.open_or_focus()
            self.assertEqual(len(focused), 1)

            exited = mock.Mock()
            exited.poll.return_value = EXIT_WEBVIEW_UNAVAILABLE
            with mock.patch("app.desktop_shell.spawn_clean", return_value=exited), \
                    mock.patch("app.desktop_shell.open_in_system_browser_app") as browser_mock:
                sup._proc = None
                sup.open_or_focus()
                sup.handle_child_exit_if_needed()
                browser_mock.assert_called_once()


class DesktopShellDetailTests(unittest.TestCase):
    def test_runtime_discovery_is_private_and_tolerates_missing_or_corrupt_files(self) -> None:
        import os
        import sys

        from app.desktop_shell import read_runtime_discovery, remove_runtime_discovery, write_runtime_discovery

        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(read_runtime_discovery(Path(tmp)))
            path = write_runtime_discovery(Path(tmp), port=1, wakeup_token="t")
            if sys.platform != "win32":
                self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(read_runtime_discovery(Path(tmp)))
            path.write_text('{"port": "x", "wakeup_token": "t"}', encoding="utf-8")
            self.assertIsNone(read_runtime_discovery(Path(tmp)))
            remove_runtime_discovery(Path(tmp))
            self.assertFalse(path.exists())

    def test_notify_existing_instance_posts_the_wakeup_token(self) -> None:
        import http.server
        import threading

        from app.desktop_shell import notify_existing_instance_to_show, write_runtime_discovery

        seen: list[tuple[str, str]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                seen.append((self.path, self.headers.get("X-NM-Wakeup-Token", "")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(notify_existing_instance_to_show(Path(tmp)))
            write_runtime_discovery(Path(tmp), port=server.server_address[1], wakeup_token="tok-9")
            self.assertTrue(notify_existing_instance_to_show(Path(tmp)))
            self.assertEqual(seen, [("/api/local/show-window", "tok-9")])
            server.shutdown()
            server.server_close()
            self.assertFalse(notify_existing_instance_to_show(Path(tmp), timeout=0.5))

    def test_supervisor_spawns_window_without_secrets_on_the_command_line(self) -> None:
        from app.desktop_shell import WindowSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("<html>secret-code</html>", encoding="utf-8")
            sup = WindowSupervisor(Path(tmp), lambda: boot, mock.Mock(), mock.Mock())
            child = mock.Mock()
            child.poll.return_value = None
            with mock.patch("app.desktop_shell.spawn_clean", return_value=child) as spawn:
                sup.open_or_focus()
            argv = spawn.call_args.args[0]
            self.assertIn("--ui-window", argv)
            self.assertIn(str(Path(tmp)), argv)
            self.assertNotIn("secret-code", " ".join(argv))
            self.assertTrue(sup.is_window_alive())

    def test_browser_mode_and_clean_exit(self) -> None:
        from app.desktop_shell import WindowSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("x", encoding="utf-8")
            with mock.patch("app.desktop_shell.open_in_system_browser_app", return_value=True) as browser, \
                    mock.patch("app.desktop_shell.spawn_clean") as spawn:
                WindowSupervisor(Path(tmp), lambda: boot, mock.Mock(), mock.Mock(), browser_mode=True).open_or_focus()
                spawn.assert_not_called()
                browser.assert_called_once_with(boot)
                sup = WindowSupervisor(Path(tmp), lambda: boot, mock.Mock(), mock.Mock())
                done = mock.Mock()
                done.poll.return_value = 0
                sup._proc = done
                sup.handle_child_exit_if_needed()
                sup.handle_child_exit_if_needed()
                browser.assert_called_once()
                self.assertFalse(sup.is_window_alive())

    def test_browser_windows_are_superseded_and_the_ui_process_is_not_respawned(self) -> None:
        # Deferred minor #2: on Linux / --browser every 显示窗口 or second launch opened yet
        # another --app= window, and each first spawned the exe again only to get exit 42.
        from app.desktop_shell import EXIT_WEBVIEW_UNAVAILABLE, WindowSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("x", encoding="utf-8")
            order: list[str] = []
            supersede = mock.Mock(side_effect=lambda: order.append("supersede"))
            no_webview = mock.Mock()
            no_webview.poll.return_value = EXIT_WEBVIEW_UNAVAILABLE
            with mock.patch("app.desktop_shell.open_in_system_browser_app",
                            side_effect=lambda _boot: order.append("open")) as browser, \
                    mock.patch("app.desktop_shell.spawn_clean", return_value=no_webview) as spawn, \
                    mock.patch("threading.Thread"):
                sup = WindowSupervisor(Path(tmp), lambda: boot, mock.Mock(), mock.Mock(),
                                       supersede_browser_windows=supersede)
                sup.open_or_focus()  # tries the WebView window first...
                sup.handle_child_exit_if_needed()  # ...which reports exit 42 → first browser window
                sup.open_or_focus()
                sup.open_or_focus()
            spawn.assert_called_once()  # the window process is not started again
            self.assertEqual(browser.call_count, 3)
            # Every later open first tells the open browser window(s) to step aside.
            self.assertEqual(order, ["open", "supersede", "open", "supersede", "open"])

    def test_browser_app_prefers_a_chromium_app_window_then_the_default_opener(self) -> None:
        from app import desktop_shell

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("x", encoding="utf-8")
            with mock.patch.object(desktop_shell, "find_app_mode_browser", return_value="/usr/bin/chromium"), \
                    mock.patch.object(desktop_shell, "spawn_clean") as spawn:
                self.assertTrue(desktop_shell.open_in_system_browser_app(boot))
            self.assertEqual(spawn.call_args.args[0], ["/usr/bin/chromium", f"--app={boot.resolve().as_uri()}"])
            with mock.patch.object(desktop_shell, "find_app_mode_browser", return_value=None), \
                    mock.patch.object(desktop_shell, "open_with_default_handler", return_value=True) as fallback:
                self.assertTrue(desktop_shell.open_in_system_browser_app(boot))
            fallback.assert_called_once_with(boot.resolve().as_uri())

    def test_sse_parser_yields_event_names(self) -> None:
        from app.desktop_shell import iter_sse_events

        lines = [b": heartbeat\n", b"\n", b"event: focus_window\n", b"data: {}\n", b"\n", b"event: shutdown_window\n", b"\n"]
        self.assertEqual(list(iter_sse_events(iter(lines))), ["focus_window", "shutdown_window"])

    def test_window_subprocess_reports_missing_webview_and_drives_a_window(self) -> None:
        import sys
        import types

        from app import desktop_shell

        with tempfile.TemporaryDirectory() as tmp:
            desktop_shell.write_runtime_discovery(Path(tmp), port=1, wakeup_token="t")
            (Path(tmp) / "bootstrap.html").write_text("x", encoding="utf-8")
            argv = ["--ui-window", "--runtime-dir", tmp]
            with mock.patch.dict(sys.modules, {"webview": None}):
                self.assertEqual(desktop_shell.run_ui_window_subprocess(argv), desktop_shell.EXIT_WEBVIEW_UNAVAILABLE)

            window = mock.MagicMock()
            closing = window.events.closing
            fake = types.SimpleNamespace(create_window=mock.Mock(return_value=window), start=mock.Mock())

            def fake_listen(info, win, stop, bridge):
                self.assertIs(bridge, fake.create_window.call_args.kwargs["js_api"])
                self.assertIs(bridge._window, window)
                closing.__iadd__.assert_called_once_with(bridge.on_closing)
                win.restore()
                win.show()

            with mock.patch.dict(sys.modules, {"webview": fake}), \
                    mock.patch.object(desktop_shell, "listen_for_window_events", side_effect=fake_listen):
                self.assertEqual(desktop_shell.run_ui_window_subprocess(argv), 0)
                start_cb = fake.start.call_args.args[0]
                start_cb(window)
            url = fake.create_window.call_args.kwargs["url"]
            self.assertTrue(url.startswith("file:") and url.endswith("bootstrap.html"))
            window.restore.assert_called_once()

            fake.start.side_effect = RuntimeError("no GUI backend")
            with mock.patch.dict(sys.modules, {"webview": fake}):
                self.assertEqual(desktop_shell.run_ui_window_subprocess(argv), desktop_shell.EXIT_WEBVIEW_UNAVAILABLE)
            self.assertEqual(desktop_shell.run_ui_window_subprocess(["--ui-window"]), 2)

    def test_window_allows_downloads_for_csv_zip_and_report_exports(self) -> None:
        # pywebview refuses <a download> by default; the 数据与报告 page exports via plain links.
        import sys
        import types

        from app import desktop_shell

        with tempfile.TemporaryDirectory() as tmp:
            desktop_shell.write_runtime_discovery(Path(tmp), port=1, wakeup_token="t")
            (Path(tmp) / "bootstrap.html").write_text("x", encoding="utf-8")
            fake = types.SimpleNamespace(create_window=mock.MagicMock(), start=mock.Mock(), settings={"ALLOW_DOWNLOADS": False})
            with mock.patch.dict(sys.modules, {"webview": fake}):
                self.assertEqual(desktop_shell.run_ui_window_subprocess(["--ui-window", "--runtime-dir", tmp]), 0)
            self.assertIs(fake.settings["ALLOW_DOWNLOADS"], True)

    def test_window_module_imports_no_monitor_core_web_or_tk(self) -> None:
        import subprocess
        import sys

        code = ("import sys, app.desktop_shell; bad=[m for m in ('app.core.monitor','app.core.runtime','fastapi',"
                "'tkinter','app.web.local_app','pysnmp') if m in sys.modules]; print(bad)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(Path(__file__).parents[1]), check=True)
        self.assertEqual(out.stdout.strip(), "[]")
