"""The HTTPS certificate-expiry probe is cached per host:port."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from app.core import http_check


class TlsProbeCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        with http_check._TLS_CACHE_LOCK:
            http_check._TLS_DAYS_CACHE.clear()

    def test_repeated_checks_probe_once_per_host_and_port(self) -> None:
        with patch.object(http_check, "probe_tls_days_left", return_value=42) as probe:
            for _ in range(5):
                self.assertEqual(http_check.cached_tls_days_left("https://portal.example.test/a", now=1000.0), 42)
            self.assertEqual(http_check.cached_tls_days_left("https://PORTAL.example.test/b", now=1001.0), 42)
            http_check.cached_tls_days_left("https://portal.example.test:8443/", now=1002.0)
        self.assertEqual(probe.call_count, 2)

    def test_cache_expires_and_failures_are_not_cached(self) -> None:
        with patch.object(http_check, "probe_tls_days_left", side_effect=[None, 30, 29]) as probe:
            self.assertIsNone(http_check.cached_tls_days_left("https://a.test", now=0.0))
            self.assertEqual(http_check.cached_tls_days_left("https://a.test", now=1.0), 30)
            self.assertEqual(http_check.cached_tls_days_left("https://a.test", now=2.0), 30)
            later = 2.0 + http_check.TLS_PROBE_CACHE_SECONDS
            self.assertEqual(http_check.cached_tls_days_left("https://a.test", now=later), 29)
        self.assertEqual(probe.call_count, 3)

    def test_invalid_port_does_not_raise(self) -> None:
        self.assertIsNone(http_check.cached_tls_days_left("https://a.test:99999/"))
        self.assertIsNone(http_check.probe_tls_days_left("https://a.test:notaport/"))


if __name__ == "__main__":
    unittest.main()
