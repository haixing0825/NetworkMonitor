import errno
import socket
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from urllib3.exceptions import LocationParseError
from pysnmp.error import PySnmpError

from app.core import http_check, ping_check, snmp_check, tcp_check
from app.core.monitor import MonitorEngine
from app.core.result_gate import ResultGate
from app.core.result_kinds import ensure_kind, make_result, status_for_kind


def rc(code, text):
    return SimpleNamespace(returncode=code, stdout=text, stderr="")


PING_CASES = [
    (FileNotFoundError, "tool_missing"), (PermissionError, "permission"),
    (subprocess.TimeoutExpired(["ping"], 5), "internal"),
    (rc(2, "ping: unknown host foo"), "dns_fail"),
    (rc(2, "ping: foo: Name or service not known"), "dns_fail"),
    (rc(1, "Ping 请求找不到主机 foo。请检查该名称，然后重试。"), "dns_fail"),
    (rc(2, "ping: socket: Operation not permitted"), "permission"),
    (rc(1, "1 packets transmitted, 0 received, 100% packet loss"), "timeout"),
]
TCP_CASES = [
    (socket.gaierror(-2, "x"), "dns_fail"), (ConnectionRefusedError(), "refused"),
    (TimeoutError(), "timeout"), (PermissionError(errno.EPERM, "denied"), "permission"),
    (PermissionError(errno.EACCES, "admin prohibited"), "refused"),
    (OSError(113, "No route to host"), "refused"), (ValueError("bad port"), "internal"),
]


def _dns_error():
    error = requests.ConnectionError("max retries")
    error.__cause__ = socket.gaierror(-2, "Name or service not known")
    return error


HTTP_CASES = [
    (_dns_error(), "dns_fail"),
    (requests.ConnectionError("NameResolutionError: Failed to resolve 'x'"), "dns_fail"),
    (requests.ConnectTimeout(), "timeout"), (requests.exceptions.SSLError(), "refused"),
    (requests.ConnectionError("refused"), "refused"), (requests.exceptions.InvalidURL("bad redirect"), "refused"),
    (requests.exceptions.InvalidSchema("ftp redirect"), "refused"),
    (LocationParseError("a..b"), "refused"),
]


def _run_ping(effect):
    kwargs = {"side_effect": effect} if isinstance(effect, type) or isinstance(effect, BaseException) else {"return_value": effect}
    with patch.object(ping_check.subprocess, "run", **kwargs):
        return ping_check.check("foo")


def _run_tcp(effect):
    with patch.object(tcp_check.socket, "create_connection", side_effect=effect):
        return tcp_check.check("foo:80")


def _run_http(effect):
    with patch.object(http_check.requests, "get", side_effect=effect):
        return http_check.check("http://foo")


def _http_response(code):
    response = MagicMock()
    response.status_code = code
    response.__enter__.return_value = response
    response.headers = {}
    return response


def _run_snmp_indication(text):
    async def fake_get(*_a, **_k):
        return text, 0, 0, []
    with patch.object(snmp_check, "getCmd", fake_get):
        return snmp_check.check("10.0.0.1")


def _run_snmp_transport():
    with patch.object(snmp_check, "UdpTransportTarget", side_effect=PySnmpError("Bad IPv4/UDP transport address foo")):
        return snmp_check.check("foo")


class ResultKindTests(unittest.TestCase):
    def _all_cases(self):
        for effect, kind in PING_CASES:
            yield f"ping {kind}", lambda e=effect: _run_ping(e), kind
        for effect, kind in TCP_CASES:
            yield f"tcp {kind}", lambda e=effect: _run_tcp(e), kind
        for effect, kind in HTTP_CASES:
            yield f"http {kind}", lambda e=effect: _run_http(e), kind
        yield "snmp timeout", lambda: _run_snmp_indication("No SNMP response received before timeout"), "timeout"
        yield "snmp wrongDigest", lambda: _run_snmp_indication("wrongDigest"), "refused"
        yield "snmp transport", _run_snmp_transport, "dns_fail"

    def test_kinds(self) -> None:
        for name, run, kind in self._all_cases():
            with self.subTest(name):
                self.assertEqual(run()["error_kind"], kind)

    def test_every_result_has_status_consistent_with_kind(self) -> None:
        for name, run, kind in self._all_cases():
            with self.subTest(name):
                result = run()
                self.assertEqual(result["status"], status_for_kind(kind))

    def test_http_status_and_keyword_are_refused(self) -> None:
        with patch.object(http_check.requests, "get", return_value=_http_response(500)), \
                patch.object(http_check, "_read_capped", return_value=b"x"):
            result = http_check.check("http://foo")
        self.assertEqual((result["status"], result["error_kind"]), ("down", "refused"))
        with patch.object(http_check.requests, "get", return_value=_http_response(200)), \
                patch.object(http_check, "_read_capped", return_value=b"hello"), \
                patch.object(http_check, "cached_tls_days_left", return_value=None):
            mismatch = http_check.check("http://foo", expected_text="absent")
            ok = http_check.check("http://foo", expected_text="hello")
        self.assertEqual((mismatch["status"], mismatch["error_kind"]), ("down", "refused"))
        self.assertEqual((ok["status"], ok["error_kind"]), ("up", "ok"))

    def test_ensure_kind_fills_without_overwriting(self) -> None:
        self.assertEqual(ensure_kind({"status": "up"})["error_kind"], "ok")
        self.assertEqual(ensure_kind({"status": "down"})["error_kind"], "refused")
        self.assertEqual(ensure_kind({"status": "unknown"})["error_kind"], "internal")
        original = make_result("timeout")
        self.assertEqual(ensure_kind(original)["error_kind"], "timeout")
        source = {"status": "up"}
        self.assertIsNot(ensure_kind(source), source)
        self.assertNotIn("error_kind", source)


class OutageNotUnknownTests(unittest.TestCase):
    def test_ping_process_timeout_covers_one_second_packet_gap(self) -> None:
        with patch.object(ping_check.subprocess, "run", return_value=rc(0, "64 bytes from x: ttl=64 time=1 ms")) as run:
            ping_check.check("10.0.0.1", count=10, timeout_ms=100)
        self.assertGreaterEqual(run.call_args.kwargs["timeout"], 13)

    def test_ping_exit_zero_reply_handling(self) -> None:
        cases = [
            ("Reply from 10.0.0.9: Destination host unreachable.\nPackets: Sent = 1, Received = 1, Lost = 0 (0% loss)", "refused"),
            ("来自 10.0.0.9 的回复: 无法访问目标主机。", "refused"),
            ("来自 10.0.0.9 的回复: 无法访问目标网。", "refused"),
            ("Reply from 10.0.0.9: TTL expired in transit.", "refused"),
            ("来自 10.0.0.9 的回复: TTL 传输中过期。", "refused"),
            ("Reply from 10.0.0.1: bytes=32 time=1ms TTL=64\n    Minimum = 1ms, Maximum = 1ms, Average = 1ms", "ok"),
            ("来自 10.0.0.1 的回复: 字节=32 时间=1ms TTL=64\n平均 = 1ms", "ok"),
            ("Reply from ::1: time<1ms\n    Minimum = 0ms, Maximum = 0ms, Average = 0ms", "ok"),
            ("来自 ::1 的回复: 时间<1ms\n平均 = 0ms", "ok"),
            ("64 bytes from 10.0.0.1: icmp_seq=1 ttl=64 time=0.5 ms", "ok"),
        ]
        for text, kind in cases:
            with self.subTest(text[:30]):
                result = _run_ping(rc(0, text))
                self.assertEqual(result["error_kind"], kind)
                self.assertEqual(result["status"], status_for_kind(kind))

    def test_bad_configured_http_url_is_internal(self) -> None:
        with patch.object(http_check.requests, "get") as get:
            result = http_check.check("http://bad host:99999/")
        get.assert_not_called()
        self.assertEqual((result["status"], result["error_kind"]), ("unknown", "internal"))

    def test_snmp_generic_exception_is_internal(self) -> None:
        async def boom(*_a, **_k):
            raise RuntimeError("boom")
        with patch.object(snmp_check, "getCmd", boom):
            result = snmp_check.check("10.0.0.1")
        self.assertEqual((result["status"], result["error_kind"]), ("unknown", "internal"))


class MonitorKindTests(unittest.TestCase):
    def _engine(self):
        engine = MonitorEngine.__new__(MonitorEngine)
        engine.logger = MagicMock()
        engine.database = MagicMock()
        engine.alert_engine = MagicMock()
        engine.event_queue = MagicMock()
        engine.alert_engine.settings = {}
        return engine

    def _run(self, target):
        engine = self._engine()
        engine.gate = ResultGate()
        engine._check_target(target, None)
        return engine.event_queue.put.call_args_list[0].args[0]["result"]

    def test_monitor_checker_exception_is_internal_unknown(self) -> None:
        with patch("app.core.monitor.ping_check.check", side_effect=RuntimeError("boom")):
            result = self._run({"name": "a", "address": "1.1.1.1", "check_type": "ping"})
        self.assertEqual((result["status"], result["error_kind"]), ("unknown", "internal"))

    def test_unsupported_check_type_is_internal(self) -> None:
        result = self._run({"name": "a", "address": "1.1.1.1", "check_type": "nope"})
        self.assertEqual((result["status"], result["error_kind"]), ("unknown", "internal"))


if __name__ == "__main__":
    unittest.main()
