import unittest
from scripts.check_glibc_floor import parse_max_glibc_from_objdump


class GlibcFloorTests(unittest.TestCase):
    def test_parses_highest_glibc_symbol_and_detects_violation(self) -> None:
        sample = """
        0000000000000000      DF *UND*  0000000000000000  GLIBC_2.17 memcpy
        0000000000000000      DF *UND*  0000000000000000  GLIBC_2.34 __libc_start_main
        """
        self.assertEqual(parse_max_glibc_from_objdump(sample), (2, 34))


class GlibcScanTests(unittest.TestCase):
    def test_versions_compare_numerically_and_private_symbols_are_ignored(self) -> None:
        sample = "x DF *UND* 0 GLIBC_2.9 a\nx DF *UND* 0 GLIBC_2.17 b\nx DO *UND* 0 GLIBC_PRIVATE c\n"
        self.assertEqual(parse_max_glibc_from_objdump(sample), (2, 17))
        self.assertEqual(parse_max_glibc_from_objdump("no symbols"), ())

    def test_scans_only_elf_files_in_a_directory(self) -> None:
        import shutil
        import sys
        import tempfile
        from pathlib import Path

        from scripts.check_glibc_floor import max_glibc_version_in_dir, scan_dir

        if not sys.platform.startswith("linux") or not shutil.which("objdump"):
            self.skipTest("needs Linux objdump")
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy("/bin/true", Path(tmp) / "true")
            (Path(tmp) / "notes.txt").write_text("GLIBC_9.99", encoding="utf-8")
            found = max_glibc_version_in_dir(Path(tmp))
            self.assertGreaterEqual(found, (2, 2))
            self.assertLess(found, (9, 0))
            report = scan_dir(Path(tmp))
            self.assertEqual([p.name for p in report], ["true"])

    def test_cli_fails_above_the_floor_and_passes_at_or_below(self) -> None:
        from unittest import mock

        from scripts import check_glibc_floor as cg

        with mock.patch.object(cg, "scan_dir", return_value={cg.Path("a.so"): (2, 34), cg.Path("b"): (2, 17)}):
            self.assertEqual(cg.main(["dist", "--max-glibc", "2.28"]), 1)
            self.assertEqual(cg.main(["dist", "--max-glibc", "2.34"]), 0)
        with mock.patch.object(cg, "scan_dir", return_value={}):
            self.assertEqual(cg.main(["dist"]), 2)  # nothing scanned is a failure, not a pass

    def test_cli_reports_on_a_console_that_cannot_encode_chinese(self) -> None:
        # Release run 48454554839: Windows CI stdout is cp1252 and the Chinese report raised
        # UnicodeEncodeError instead of returning the exit code.
        import io
        import sys
        from unittest import mock

        from scripts import check_glibc_floor as cg

        out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            with mock.patch.object(cg, "scan_dir", return_value={cg.Path("a.so"): (2, 34)}):
                self.assertEqual(cg.main(["dist", "--max-glibc", "2.28"]), 1)
                self.assertEqual(cg.main(["dist", "--max-glibc", "2.34"]), 0)
            with mock.patch.object(cg, "scan_dir", return_value={}):
                self.assertEqual(cg.main(["dist"]), 2)
            out.flush()
            err.flush()
            self.assertIn(b"GLIBC_2.34", out.buffer.getvalue())


class OneFileTests(unittest.TestCase):
    """The portable edition is one ELF file with all libraries packed behind it (V4.4)."""

    def setUp(self) -> None:
        import shutil
        import sys
        import tempfile
        from pathlib import Path

        try:
            from PyInstaller.archive.writers import CArchiveWriter
        except ImportError:
            self.skipTest("needs PyInstaller")
        if not sys.platform.startswith("linux") or not shutil.which("objdump"):
            self.skipTest("needs Linux objdump")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.portable = Path(tmp.name) / "NetworkMonitor-portable"
        library = next(path for path in map(Path, ("/bin/true", "/usr/bin/true")) if path.exists())
        text = Path(tmp.name) / "readme"
        text.write_text("GLIBC_9.99", encoding="utf-8")
        package = Path(tmp.name) / "package.pkg"
        CArchiveWriter(str(package), [("lib/true.so", str(library), True, "b"), ("readme.txt", str(text), True, "x")], "libpython3.12.so")
        self.portable.write_bytes(library.read_bytes() + package.read_bytes())

    def test_libraries_inside_are_looked_at(self) -> None:
        from scripts.check_glibc_floor import main, scan_onefile

        report = scan_onefile(self.portable)
        self.assertEqual(sorted(path.name for path in report), ["NetworkMonitor-portable", "true.so"])
        self.assertEqual(main([str(self.portable), "--max-glibc", "99.0"]), 0)
        self.assertEqual(main([str(self.portable), "--max-glibc", "2.0"]), 1)

    def test_what_cannot_be_looked_at_does_not_pass(self) -> None:
        import sys
        from unittest import mock

        from scripts.check_glibc_floor import main

        with mock.patch.dict(sys.modules, {"PyInstaller.archive.readers": None}):
            self.assertEqual(main([str(self.portable), "--max-glibc", "99.0"]), 2)

    def test_the_build_checks_both_editions(self) -> None:
        from pathlib import Path

        script = (Path(__file__).resolve().parents[1] / "scripts" / "build_kylin.sh").read_text(encoding="utf-8")
        for product in ("dist/NetworkMonitor", "dist/NetworkMonitor-portable"):
            self.assertIn(f"python scripts/check_glibc_floor.py --max-glibc 2.28 {product}\n", script)


class WindowGateServerTests(unittest.TestCase):
    def test_gate_passes_when_a_client_does_the_full_cookie_flow(self) -> None:
        import re as _re
        import threading
        from unittest import mock

        import httpx

        from app import window_gate

        result: dict = {}

        def fake_open(supervisor_self) -> None:
            boot = supervisor_self._issue_bootstrap()
            html = boot.read_text(encoding="utf-8")
            action = _re.search(r'action="([^"]+)"', html).group(1)
            code = _re.search(r'name="code" value="([^"]+)"', html).group(1)
            base = action.rsplit("/api/", 1)[0]

            def client_flow() -> None:
                with httpx.Client(base_url=base, timeout=5) as c:
                    from tests._local_session import page_token

                    token = page_token(c.post("/api/auth/bootstrap", data={"code": code}).text)
                    page = c.get("/").text
                    result["page_has_gate_script"] = "nm_gate_reloaded" in page
                    result["page_sends_token"] = 'sessionStorage.getItem("nm_session")' in page
                    hdrs = {"X-NM-Requested-With": "1", "Origin": base, "X-NM-Session": token}
                    for stage in ("first_load", "after_reload"):
                        c.post("/api/local/gate/result", json={"stage": stage, "ok": True, "detail": ""}, headers=hdrs)

            threading.Thread(target=client_flow, daemon=True).start()

        with mock.patch("app.window_gate.WindowSupervisor.open_or_focus", fake_open):
            code = window_gate.run_window_gate(timeout=20)
        self.assertEqual(code, 0)
        self.assertTrue(result["page_has_gate_script"])
        self.assertTrue(result["page_sends_token"])

    def test_gate_fails_on_timeout_or_reported_error(self) -> None:
        from unittest import mock

        from app import window_gate

        with mock.patch("app.window_gate.WindowSupervisor.open_or_focus"):
            self.assertEqual(window_gate.run_window_gate(timeout=0.5), 1)


class EntryPointTests(unittest.TestCase):
    def test_ui_window_dispatch_happens_before_tk_or_monitor_imports(self) -> None:
        import subprocess
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run([sys.executable, "-X", "importtime", "-m", "app.main", "--ui-window"],
                              capture_output=True, text=True, cwd=str(root), timeout=60)
        self.assertEqual(proc.returncode, 2)  # no --runtime-dir given
        imported = proc.stderr
        for heavy in ("tkinter", "app.core.monitor", "fastapi", "pysnmp"):
            self.assertNotIn(f" {heavy}\n", imported.replace("|", " "), heavy)
