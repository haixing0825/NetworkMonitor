import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class EntrypointAndCiConfigTests(unittest.TestCase):
    def test_ui_window_flag_short_circuits_before_single_instance_guard(self) -> None:
        import app.main as main_mod

        with mock.patch("app.main.run_ui_window_subprocess", return_value=0) as ui_mock, \
                mock.patch("app.main.SingleInstanceGuard") as guard_mock:
            main_mod.run(["--ui-window", "--boot", "x"])
            ui_mock.assert_called_once()
            guard_mock.assert_not_called()

    def test_release_workflow_and_kylin_script_enforce_glibc_floor_and_recommends(self) -> None:
        root = Path(__file__).resolve().parents[1]
        wf = (root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        kylin_sh = (root / "scripts" / "build_kylin.sh").read_text(encoding="utf-8")
        self.assertIn("manylinux_2_28", wf)
        self.assertIn("check_glibc_floor.py", wf)
        self.assertIn("Recommends:", wf)
        self.assertIn("Recommends:", kylin_sh)


class EntrypointDispatchTests(unittest.TestCase):
    def test_importing_the_entrypoint_loads_no_tk_and_no_monitor_core(self) -> None:
        code = "import sys, app.main; print(sorted(m for m in ('tkinter', 'app.gui.main_window', 'app.core.monitor', 'fastapi') if m in sys.modules))"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60, check=True)
        self.assertEqual(out.stdout.strip(), "[]")

    def test_every_launch_runs_the_web_desktop_and_classic_is_gone(self) -> None:
        import app.main as main_mod

        guard = mock.Mock(acquire=mock.Mock(return_value=True))
        with mock.patch("app.main.SingleInstanceGuard", return_value=guard), \
                mock.patch("app.main._run_web_desktop") as web:
            main_mod.run([])
            main_mod.run(["--browser", "--autostart"])
            main_mod.run(["--classic"])  # old shortcuts keep working: same new UI
        self.assertEqual([c.args[0] for c in web.call_args_list],
                         [{"autostart": False, "ui_window": False, "browser_mode": False},
                          {"autostart": True, "ui_window": False, "browser_mode": True},
                          {"autostart": False, "ui_window": False, "browser_mode": False}])
        self.assertFalse(hasattr(main_mod, "_run_classic"))
        self.assertEqual(list((ROOT / "app" / "gui").glob("*.py")), [])
        self.assertFalse((ROOT / "app" / "classic_app.py").exists())
        self.assertEqual(guard.release.call_count, 3)

    def test_second_launch_wakes_the_running_instance_instead_of_starting(self) -> None:
        import app.main as main_mod

        guard = mock.Mock(acquire=mock.Mock(return_value=False))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("app.main.SingleInstanceGuard", return_value=guard), \
                mock.patch("app.main.default_runtime_dir", return_value=Path(tmp)), \
                mock.patch("app.main.notify_existing_instance_to_show", return_value=True) as wake, \
                mock.patch("app.main._run_web_desktop") as web:
            self.assertEqual(main_mod.run([]), 0)
        wake.assert_called_once_with(Path(tmp))
        web.assert_not_called()

    def test_runtime_dir_is_private_and_per_user(self) -> None:
        from app.desktop_shell import default_runtime_dir

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}):
                path = default_runtime_dir()
            self.assertEqual(path, Path(tmp) / "network-monitor")
            self.assertTrue(path.is_dir())
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)


@unittest.skipUnless(sys.platform.startswith("linux"), "real daemon run uses XDG_RUNTIME_DIR isolation")
class WebDesktopDaemonTests(unittest.TestCase):
    def test_autostart_daemon_publishes_runtime_serves_locally_and_exits_cleanly_on_sigterm(self) -> None:
        work = Path(tempfile.mkdtemp(prefix="nm-daemon-"))
        proc = None
        try:
            shutil.copytree(ROOT / "app", work / "app", ignore=shutil.ignore_patterns("__pycache__", "web_static"))
            (work / "config").mkdir()
            (work / "config" / "settings.json").write_text(json.dumps({
                "config_version": 3, "daily_report_enabled": False, "config_backup_enabled": False,
                "desktop_alert_sound_enabled": False, "startup_view": "wall",
            }), encoding="utf-8")
            (work / "config" / "targets.json").write_text("[]", encoding="utf-8")
            run_dir = work / "xdg"
            run_dir.mkdir(mode=0o700)
            env = {**os.environ, "XDG_RUNTIME_DIR": str(run_dir), "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.Popen([sys.executable, "-m", "app.main", "--autostart"], cwd=work, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            runtime_json = run_dir / "network-monitor" / "runtime.json"
            deadline = time.monotonic() + 40
            while not runtime_json.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.2)
            self.assertTrue(runtime_json.exists(), proc.stdout.read().decode() if proc.poll() is not None else "no runtime.json")
            info = json.loads(runtime_json.read_text(encoding="utf-8"))
            with urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/api/health", timeout=5) as resp:
                self.assertEqual(json.loads(resp.read())["status"], "ok")
            request = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/local/window-events",
                                             headers={"X-NM-Wakeup-Token": info["wakeup_token"]})
            with urllib.request.urlopen(request, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.headers["content-type"])
            # A second launch must not start a second daemon: it wakes this one and exits 0.
            second = subprocess.run([sys.executable, "-m", "app.main", "--autostart"], cwd=work, env=env,
                                    capture_output=True, timeout=30)
            self.assertEqual(second.returncode, 0)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=20), 0)
            self.assertFalse(runtime_json.exists())
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            if proc is not None and proc.stdout is not None:
                proc.stdout.close()
            shutil.rmtree(work, ignore_errors=True)


class DaemonExitTests(unittest.TestCase):
    def test_exit_cancels_queued_checks_not_just_scheduling(self) -> None:
        # Deferred minor #1: monitor.stop() leaves queued checks running, so the process
        # lingers after the single-instance lock is released; shutdown() cancels them.
        from app import desktop_app

        core = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(desktop_app, "build_monitor_core", return_value=core), \
                mock.patch.object(desktop_app, "DualWebServerManager") as manager_cls, \
                mock.patch.object(desktop_app, "TrayIcon"), \
                mock.patch.object(desktop_app, "remove_runtime_discovery"):
            manager_cls.return_value.start_local.side_effect = RuntimeError("port in use")
            with self.assertRaises(RuntimeError):
                desktop_app.run_web_desktop({}, runtime_dir=Path(tmp))
        core.monitor.shutdown.assert_called_once_with()


class DaemonBrowserWindowTests(unittest.TestCase):
    def test_superseding_browser_windows_broadcasts_to_them(self) -> None:
        from app import desktop_app

        core = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(desktop_app, "build_monitor_core", return_value=core), \
                mock.patch.object(desktop_app, "DualWebServerManager"), \
                mock.patch.object(desktop_app, "TrayIcon"), \
                mock.patch.object(desktop_app, "WindowSupervisor") as supervisor_cls, \
                mock.patch.object(desktop_app, "write_runtime_discovery", side_effect=RuntimeError("stop here")), \
                mock.patch.object(desktop_app, "remove_runtime_discovery"):
            with self.assertRaises(RuntimeError):
                desktop_app.run_web_desktop({"browser_mode": True}, runtime_dir=Path(tmp))
        supersede = supervisor_cls.call_args.kwargs["supersede_browser_windows"]
        core.runtime.broadcast.reset_mock()
        supersede()
        core.runtime.broadcast.assert_called_once_with({"type": "window_superseded"})


class StartupViewTests(unittest.TestCase):
    def test_local_index_tells_the_spa_which_view_to_open(self) -> None:
        from app.web.local_app import inject_startup_view

        page = inject_startup_view("<html><head></head><body></body></html>", "wall", "n0nce")
        self.assertIn('<script nonce="n0nce">window.__NM_STARTUP__="noc";</script></head>', page)
        self.assertIn('window.__NM_STARTUP__="targets"', inject_startup_view("<head></head>", "workbench", "n"))
        self.assertIn('window.__NM_STARTUP__="targets"', inject_startup_view("<head></head>", "</script><x>", "n"))


class ReleaseConfigTests(unittest.TestCase):
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    kylin = (ROOT / "scripts" / "build_kylin.sh").read_text(encoding="utf-8")
    iss = (ROOT / "installer" / "NetworkMonitor.iss").read_text(encoding="utf-8")

    def test_workflow_builds_the_frontend_once_and_every_platform_uses_it(self) -> None:
        self.assertIn("build-frontend:", self.wf)
        self.assertIn("npm ci", self.wf)
        self.assertEqual(self.wf.count("name: web-static"), 3)  # uploaded once, downloaded by both builds
        self.assertIn("needs: [version, build-frontend]", self.wf)

    def test_every_ci_test_step_installs_the_test_dependencies(self) -> None:
        # fastapi.testclient needs httpx, which only requirements-dev.txt provides.
        jobs = re.split(r"\n  (?=[a-z-]+:\n)", self.wf)
        test_jobs = [job for job in jobs if "unittest discover" in job]
        self.assertEqual(len(test_jobs), 2)  # Windows and Linux
        for job in test_jobs:
            self.assertIn("-r requirements-dev.txt", job, job.splitlines()[0])

    def test_release_uploads_only_the_platform_packages(self) -> None:
        # Release run 49193732488: downloading every artifact pulled in web-static
        # (index.html + assets/), and `gh release create artifacts/*` failed on the directory.
        import fnmatch

        publish = self.wf[self.wf.index("  publish-release:"):]
        steps = publish.split("uses: actions/download-artifact")[1:]
        self.assertTrue(steps)
        patterns = []
        for step in steps:
            block = step.split("\n      - ")[0]
            match = re.search(r"pattern:\s*['\"]?([^'\"\n]+)", block)
            self.assertIsNotNone(match, f"download step without a pattern downloads everything:\n{block}")
            self.assertIn("merge-multiple: true", block)
            patterns.append(match.group(1).strip())
        produced = ["web-static", "windows-x64", "linux-amd64", "linux-arm64"]
        downloaded = {name for name in produced for p in patterns if fnmatch.fnmatchcase(name, p)}
        self.assertEqual(downloaded, {"windows-x64", "linux-amd64", "linux-arm64"})

    def test_manual_runs_are_dry_runs_unless_asked_to_publish(self) -> None:
        self.assertIn("dry_run:", self.wf)
        publish = self.wf[self.wf.index("  publish-release:"):]
        self.assertIn("if: github.event_name == 'push' || inputs.dry_run == false", publish)

    @unittest.skipUnless(sys.platform.startswith("linux"), "bash build script")
    def test_kylin_build_refuses_a_static_libpython_before_doing_anything(self) -> None:
        # manylinux CPython is built --disable-shared; PyInstaller needs libpython3.x.so.
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "python-static"
            fake.write_text("#!/bin/sh\n"
                            "case \"$*\" in *Py_ENABLE_SHARED*) echo 0 ;; *) echo unexpected >&2; exit 9 ;; esac\n")
            fake.chmod(0o755)
            proc = subprocess.run(["bash", str(ROOT / "scripts" / "build_kylin.sh"), "build"],
                                  env={**os.environ, "PYTHON": str(fake)}, cwd=tmp,
                                  capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("libpython", proc.stdout + proc.stderr)
        self.assertNotIn("unexpected", proc.stderr)

    def test_manylinux_build_uses_a_shared_libpython_interpreter(self) -> None:
        self.assertIn("uv python install", self.kylin)
        self.assertIn("--managed-python", self.kylin)

    @unittest.skipUnless(sys.platform.startswith("linux"), "bash build script")
    def test_manylinux_build_picks_uvs_python_not_the_static_bootstrap_interpreter(self) -> None:
        # Release run 48454554839: `python -m uv` exports UV_INTERNAL__PARENT_INTERPRETER, and
        # `uv python find --managed-python` then returns that (static) parent interpreter.
        # The fake uv reproduces that measured behaviour; the build must ask uv's own binary.
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            log = t / "uv-args.log"
            static, uv, managed = t / "python-static", t / "uv", t / "python-managed"
            static.write_text(
                "#!/bin/bash\n"
                'case "$*" in\n'
                '  "-m pip "*) exit 0 ;;\n'
                f'  *find_uv_bin*) echo "{uv}" ;;\n'
                f'  "-m uv "*) shift 2; UV_INTERNAL__PARENT_INTERPRETER="$0" exec "{uv}" "$@" ;;\n'
                "  *Py_ENABLE_SHARED*) echo 0 ;;\n"
                "  *) echo unexpected >&2; exit 9 ;;\n"
                "esac\n")
            uv.write_text(
                "#!/bin/bash\n"
                f'echo "$*" >> "{log}"\n'
                'case "$*" in\n'
                '  "python install"*) exit 0 ;;\n'
                '  "python find"*)\n'
                '    if [ -n "${UV_INTERNAL__PARENT_INTERPRETER:-}" ]; then echo "$UV_INTERNAL__PARENT_INTERPRETER";\n'
                f'    else echo "{managed}"; fi ;;\n'
                "esac\n")
            # Reports a static libpython too, so the build stops at the libpython gate and names
            # the interpreter it chose, before touching the frontend or creating a venv.
            managed.write_text("#!/bin/sh\necho 0\n")
            # A python3 that also stops at the gate: whatever the script falls back to, no real build runs.
            (t / "python3").write_text("#!/bin/sh\necho 0\n")
            for f in (static, uv, managed, t / "python3"):
                f.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHON", "UV_INTERNAL__PARENT_INTERPRETER")}
            proc = subprocess.run(["bash", str(ROOT / "scripts" / "build_kylin.sh"), "build"],
                                  env={**env, "SKIP_TESTS": "1", "MANYLINUX_PYTHON": str(static), "PATH": f"{tmp}{os.pathsep}{env.get('PATH', '')}"},
                                  cwd=tmp,
                                  capture_output=True, text=True, timeout=60)
            uv_calls = log.read_text() if log.exists() else ""
        self.assertIn(f"错误：{managed} ", proc.stderr)
        self.assertNotIn(str(static), proc.stderr)
        self.assertNotIn("unexpected", proc.stderr)
        find = [line for line in uv_calls.splitlines() if line.startswith("python find")]
        self.assertEqual(len(find), 1, uv_calls)
        self.assertIn("--managed-python", find[0])
        self.assertIn("--system", find[0])  # never a virtualenv found from the working directory

    def test_linux_builds_run_inside_manylinux_2_28_for_both_architectures(self) -> None:
        self.assertIn("quay.io/pypa/manylinux_2_28_x86_64", self.wf)
        self.assertIn("quay.io/pypa/manylinux_2_28_aarch64", self.wf)
        self.assertIn("/opt/python/cp313-cp313/bin/python", self.kylin)
        self.assertIn("check_glibc_floor.py --max-glibc 2.28 dist/NetworkMonitor", self.kylin)
        self.assertIn("build_portable.spec", self.kylin)

    def test_deb_declares_runtime_dependencies(self) -> None:
        self.assertIn("Depends: libc6, iputils-ping", self.kylin)
        self.assertIn("Recommends: pulseaudio-utils | alsa-utils", self.kylin)

    def test_windows_ships_onedir_installers_and_a_portable_exe(self) -> None:
        self.assertIn(r"dist\NetworkMonitor\*", self.iss)
        self.assertIn("#ifdef BundleWebView2", self.iss)
        self.assertIn("/DBundleWebView2", self.wf)
        self.assertIn("build_portable.spec", self.wf)
        self.assertTrue((ROOT / "build_portable.spec").is_file())

    def test_check_runner_has_frontend_stage_and_optional_e2e(self) -> None:
        text = (ROOT / "scripts" / "run_all_checks.py").read_text(encoding="utf-8")
        self.assertIn("def stage_frontend", text)
        self.assertIn("--with-e2e", text)
        self.assertIn('"--autostart"', text)


if __name__ == "__main__":
    unittest.main()
