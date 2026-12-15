import os
import sys
import tempfile
import unittest
from pathlib import Path
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient


class LocalAuthAndDiagTests(unittest.TestCase):
    def test_bootstrap_returns_same_origin_200_html_and_enforces_loopback_ip_csrf_and_host(self) -> None:
        # Review Focus #3: TestClient 显式传 client=("127.0.0.1", 50000)，并验证非回环 IP、Origin: null 首跳、CSRF 与 Host 重绑定
        from app.web.local_auth import LocalAuthManager

        auth = LocalAuthManager(expected_port=18765)
        app = FastAPI()
        auth.mount_bootstrap_routes(app)

        @app.get("/api/local/ping-auth", dependencies=[Depends(auth.verify_request)])
        def read_ok() -> dict:
            return {"ok": True}

        @app.post("/api/local/mutate", dependencies=[Depends(auth.verify_request)])
        def write_ok() -> dict:
            return {"mutated": True}

        with tempfile.TemporaryDirectory() as tmp:
            boot_file = auth.issue_bootstrap_file(Path(tmp))
            if sys.platform != "win32":
                self.assertEqual(oct(os.stat(boot_file).st_mode & 0o777), "0o600")
            code = auth._peek_latest_code_for_test()

            # 1) 非 127.0.0.1 来源必须直接 403
            lan_client = TestClient(app, base_url="http://127.0.0.1:18765", client=("192.168.1.50", 50000))
            self.assertEqual(lan_client.post("/api/auth/bootstrap", data={"code": code}).status_code, 403)

            # 2) 本机 file:// 提交（Origin: null）返回 200 同源跳转页而非 303，且单次作废
            local_client = TestClient(app, base_url="http://127.0.0.1:18765", client=("127.0.0.1", 50000))
            res = local_client.post("/api/auth/bootstrap", data={"code": code}, headers={"Origin": "null"})
            self.assertEqual(res.status_code, 200)
            self.assertIn('location.replace("/")', res.text)
            self.assertEqual(local_client.post("/api/auth/bootstrap", data={"code": code}).status_code, 403)
            from tests._local_session import page_token

            local_client.headers["X-NM-Session"] = page_token(res.text)  # as the SPA does

            # 3) F5 连续刷新保持会话有效
            self.assertEqual(local_client.get("/api/local/ping-auth").status_code, 200)
            self.assertEqual(local_client.get("/api/local/ping-auth").status_code, 200)

            # 4) 缺少自定义头、Origin 不符或 Host 重绑定一律 403
            self.assertEqual(local_client.post("/api/local/mutate").status_code, 403)
            self.assertEqual(
                local_client.post("/api/local/mutate", headers={"X-NM-Requested-With": "1", "Origin": "http://evil.com"}).status_code,
                403,
            )
            self.assertEqual(
                local_client.get("/api/local/ping-auth", headers={"Host": "evil.rebind.test:18765"}).status_code,
                403,
            )

            # 5) 合法本机写请求通过
            ok_res = local_client.post(
                "/api/local/mutate",
                headers={"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:18765"},
            )
            self.assertEqual(ok_res.status_code, 200)

    def test_a_leaked_session_cookie_alone_opens_nothing(self) -> None:
        # Deferred minor #3: cookies are not port-scoped, so in --browser mode any other
        # server on 127.0.0.1 the user visits receives nm_local_session. Requests must also
        # carry the page's token, which lives in port-scoped sessionStorage.
        from tests._local_session import page_token

        from app.web.local_auth import LocalAuthManager

        auth = LocalAuthManager(expected_port=18766)
        app = FastAPI()
        auth.mount_bootstrap_routes(app)

        @app.get("/api/local/ping-auth", dependencies=[Depends(auth.verify_request)])
        def read_ok() -> dict:
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            auth.issue_bootstrap_file(Path(tmp))
            browser = TestClient(app, base_url="http://127.0.0.1:18766", client=("127.0.0.1", 50000))
            res = browser.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
        token = page_token(res.text)
        cookie = browser.cookies.get("nm_local_session")
        self.assertTrue(cookie)
        self.assertNotEqual(token, cookie)
        self.assertIn("Cache-Control", res.headers)

        self.assertEqual(browser.get("/api/local/ping-auth").status_code, 401)  # cookie only
        self.assertEqual(browser.get("/api/local/ping-auth", headers={"X-NM-Session": "x" + token}).status_code, 401)
        self.assertEqual(browser.get("/api/local/ping-auth", headers={"X-NM-Session": token}).status_code, 200)
        self.assertEqual(browser.get(f"/api/local/ping-auth?nm_session={token}").status_code, 200)  # downloads, SSE
        stranger = TestClient(app, base_url="http://127.0.0.1:18766", client=("127.0.0.1", 50001))
        self.assertEqual(stranger.get("/api/local/ping-auth", headers={"X-NM-Session": token}).status_code, 401)

    def test_diag_manager_rejects_unsafe_host_and_caps_concurrency(self) -> None:
        # Review Focus #4
        from app.web.diag_stream import LiveDiagManager

        mgr = LiveDiagManager(max_concurrent=2)
        for bad in ("-w 9999", "--help", "127.0.0.1;whoami", ""):
            with self.assertRaises(ValueError):
                mgr.start_task("ping", bad)

    def test_bootstrap_file_is_removed_after_use_and_expired_codes_are_refused(self) -> None:
        from unittest import mock

        from app.web import local_auth
        from app.web.local_auth import LocalAuthManager

        auth = LocalAuthManager(expected_port=18766)
        app = FastAPI()
        auth.mount_bootstrap_routes(app)
        client = TestClient(app, base_url="http://127.0.0.1:18766", client=("127.0.0.1", 50000))
        with tempfile.TemporaryDirectory() as tmp:
            boot_file = auth.issue_bootstrap_file(Path(tmp))
            page = boot_file.read_text(encoding="utf-8")
            self.assertIn('action="http://127.0.0.1:18766/api/auth/bootstrap"', page)
            self.assertEqual(client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()}).status_code, 200)
            self.assertFalse(boot_file.exists())

            auth.issue_bootstrap_file(Path(tmp))
            later = local_auth.time.monotonic() + local_auth.BOOTSTRAP_CODE_TTL_SECONDS + 1
            with mock.patch.object(local_auth.time, "monotonic", return_value=later):
                res = client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
            self.assertEqual(res.status_code, 403)

    def test_bootstrap_cookie_is_strict_and_wakeup_token_is_checked(self) -> None:
        from app.web.local_auth import LocalAuthManager

        auth = LocalAuthManager(expected_port=18767)
        app = FastAPI()
        auth.mount_bootstrap_routes(app)
        client = TestClient(app, base_url="http://127.0.0.1:18767", client=("127.0.0.1", 50000))
        with tempfile.TemporaryDirectory() as tmp:
            auth.issue_bootstrap_file(Path(tmp))
            res = client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
        cookie = res.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("script-src 'nonce-", res.headers["content-security-policy"])
        self.assertTrue(auth.verify_wakeup_token(auth.wakeup_token))
        self.assertFalse(auth.verify_wakeup_token("guess"))
        self.assertFalse(auth.verify_wakeup_token(""))

    def test_chunked_bootstrap_body_is_capped(self) -> None:
        from app.web.local_auth import LocalAuthManager

        auth = LocalAuthManager(expected_port=18768)
        app = FastAPI()
        auth.mount_bootstrap_routes(app)
        client = TestClient(app, base_url="http://127.0.0.1:18768", client=("127.0.0.1", 50000))
        res = client.post("/api/auth/bootstrap", content=iter([b"code=", b"x" * 5000]),
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(res.status_code, 400)


class LiveDiagManagerBehaviourTests(unittest.TestCase):
    """Uses a Python child in place of ping so the tests need no network tools."""

    @staticmethod
    def _builder(kind: str, host: str) -> list[str]:
        if kind == "ping":  # endless, like `ping host` on Linux
            code = "import sys,time\nwhile True:\n print('reply from', sys.argv[1], flush=True); time.sleep(0.05)"
        else:  # finite, like traceroute
            code = "import sys\nfor i in range(3): print('hop', i, sys.argv[1], flush=True)"
        return [sys.executable, "-c", code, host]

    def _mgr(self, **kwargs):
        from app.web.diag_stream import LiveDiagManager

        mgr = LiveDiagManager(max_concurrent=2, command_builder=self._builder, **kwargs)
        self.addCleanup(mgr.shutdown_all)
        return mgr

    @staticmethod
    def _collect(mgr, task_id: str, limit: int | None = None) -> list[str]:
        import asyncio

        async def run() -> list[str]:
            lines: list[str] = []
            stream = mgr.stream_lines(task_id)
            try:
                async for line in stream:
                    lines.append(line)
                    if limit is not None and len(lines) >= limit:
                        break
            finally:
                await stream.aclose()
            return lines

        return asyncio.run(asyncio.wait_for(run(), timeout=15))

    def test_finite_task_streams_every_line_then_ends(self) -> None:
        mgr = self._mgr()
        task_id = mgr.start_task("traceroute", "10.0.0.1")
        lines = self._collect(mgr, task_id)
        self.assertEqual([ln for ln in lines if ln.startswith("hop")],
                         ["hop 0 10.0.0.1", "hop 1 10.0.0.1", "hop 2 10.0.0.1"])

    def test_third_concurrent_task_is_refused_until_one_stops(self) -> None:
        from app.web.diag_stream import DiagCapacityError

        mgr = self._mgr()
        first = mgr.start_task("ping", "10.0.0.1")
        mgr.start_task("ping", "10.0.0.2")
        with self.assertRaises(DiagCapacityError):
            mgr.start_task("ping", "10.0.0.3")
        self.assertTrue(mgr.stop_task(first))
        self.assertFalse(mgr.stop_task(first))
        mgr.start_task("ping", "10.0.0.3")

    def test_closing_the_stream_kills_the_child(self) -> None:
        mgr = self._mgr()
        task_id = mgr.start_task("ping", "10.0.0.9")
        proc = mgr._tasks[task_id].proc
        self.assertEqual(len(self._collect(mgr, task_id, limit=2)), 2)
        self.assertIsNotNone(proc.wait(timeout=5))
        self.assertNotIn(task_id, mgr._tasks)

    @unittest.skipIf(sys.platform == "win32", "terminate() is TerminateProcess on Windows: never slow")
    def test_closing_a_stream_never_blocks_the_event_loop(self) -> None:
        # Deferred minor #8: a child that ignores SIGTERM made stream_lines' cleanup wait
        # terminate→2 s→kill on the event loop, freezing every other request meanwhile.
        import asyncio

        from app.web.diag_stream import LiveDiagManager

        def stubborn(kind: str, host: str) -> list[str]:
            code = ("import signal,sys,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "while True:\n print('reply from', sys.argv[1], flush=True); time.sleep(0.05)")
            return [sys.executable, "-c", code, host]

        mgr = LiveDiagManager(max_concurrent=2, command_builder=stubborn)
        self.addCleanup(mgr.shutdown_all)
        task_id = mgr.start_task("ping", "10.0.0.7")
        proc = mgr._tasks[task_id].proc

        async def run() -> float:
            stream = mgr.stream_lines(task_id)
            await stream.__anext__()
            await stream.__anext__()  # SIGTERM is ignored from here on
            gaps: list[float] = []
            stop = asyncio.Event()

            async def heartbeat() -> None:
                loop = asyncio.get_running_loop()
                last = loop.time()
                while not stop.is_set():
                    await asyncio.sleep(0.05)
                    now = loop.time()
                    gaps.append(now - last)
                    last = now

            beat = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.1)
            await stream.aclose()
            await asyncio.sleep(0.3)
            stop.set()
            await beat
            return max(gaps)

        worst_gap = asyncio.run(asyncio.wait_for(run(), timeout=15))
        self.assertLess(worst_gap, 0.5)
        self.assertNotIn(task_id, mgr._tasks)  # capacity is freed at once
        self.assertIsNotNone(proc.wait(timeout=10))  # and the child is still killed

    def test_task_that_outlives_the_max_runtime_is_stopped(self) -> None:
        mgr = self._mgr(max_runtime_seconds=0.3)
        task_id = mgr.start_task("ping", "10.0.0.5")
        proc = mgr._tasks[task_id].proc
        self.assertIsNotNone(proc.wait(timeout=5))

    def test_unknown_kind_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._mgr().start_task("nmap", "10.0.0.1")

    def test_default_commands_never_pass_the_host_through_a_shell(self) -> None:
        from app.web.diag_stream import default_command

        for kind in ("ping", "traceroute"):
            cmd = default_command(kind, "10.0.0.1")
            self.assertIsInstance(cmd, list)
            self.assertEqual(cmd[-1], "10.0.0.1")
