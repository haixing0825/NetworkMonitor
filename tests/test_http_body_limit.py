"""HTTP keyword checks read a bounded body and decode UTF-8 correctly (B7)."""
from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.core import http_check

_PAGES: dict[str, tuple[str, bytes]] = {}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        content_type, body = _PAGES[self.path]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the checker stops reading at its limit

    def log_message(self, *_args: object) -> None:
        pass


class HttpBodyLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_marker_beyond_the_download_cap_is_not_read(self) -> None:
        # The old check loaded the whole (here 8 MB) body into memory.
        filler = b"x" * (8 * 1024 * 1024)
        _PAGES["/huge"] = ("text/html; charset=utf-8", filler + b"LOGIN-MARKER")
        _PAGES["/early"] = ("text/html; charset=utf-8", b"LOGIN-MARKER" + filler)

        late = http_check.check(f"{self.base}/huge", expected_text="LOGIN-MARKER", timeout_seconds=10)
        early = http_check.check(f"{self.base}/early", expected_text="LOGIN-MARKER", timeout_seconds=10)

        self.assertEqual(late["status"], "down")
        self.assertIn("预期文本未找到", late["error_msg"])
        self.assertEqual(early["status"], "up")

    def test_utf8_page_without_declared_charset_matches_chinese_marker(self) -> None:
        # requests assumes ISO-8859-1 for text/* without a charset, so the
        # old check never matched a Chinese keyword on such pages.
        _PAGES["/nocharset"] = ("text/html", "<title>防火墙管理登录</title>".encode("utf-8"))
        result = http_check.check(f"{self.base}/nocharset", expected_text="管理登录")
        self.assertEqual(result["status"], "up", result)

    def test_declared_charset_is_respected(self) -> None:
        _PAGES["/gbk"] = ("text/html; charset=gbk", "<title>交换机登录</title>".encode("gbk"))
        result = http_check.check(f"{self.base}/gbk", expected_text="交换机登录")
        self.assertEqual(result["status"], "up", result)


if __name__ == "__main__":
    unittest.main()
