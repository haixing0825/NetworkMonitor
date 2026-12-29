"""HTTP(S) checks with optional expected-text matching and TLS certificate expiry detection."""
from __future__ import annotations

import re
import socket
import ssl
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import requests

from app.core.result_kinds import DNS_FAIL, INTERNAL, OK, REFUSED, TIMEOUT, make_result
from app.utils.address import has_login
from app.utils.redaction import redact_text


DEFAULT_TIMEOUT_SECONDS = 5.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 60.0
USER_AGENT = "NetworkMonitor/1.0"
# Only this much of the page is downloaded for keyword matching, so a huge or
# endless response cannot exhaust memory.
HTTP_BODY_LIMIT_BYTES = 2 * 1024 * 1024
# Certificate expiry only needs day resolution, so the extra TLS handshake
# that reads it is done at most once per host:port per TLS_PROBE_CACHE_SECONDS
# instead of on every check (every 60s by default).
TLS_PROBE_CACHE_SECONDS = 6 * 3600
_TLS_CACHE_LOCK = threading.Lock()
_TLS_DAYS_CACHE: dict[tuple[str, int], tuple[float, int]] = {}


def _timeout_seconds(value: Any) -> float:
    """Return a bounded per-target HTTP timeout without raising on bad JSON."""
    try:
        return min(MAX_TIMEOUT_SECONDS, max(MIN_TIMEOUT_SECONDS, float(value)))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS


def _as_bool(value: Any, default: bool = True) -> bool:
    """Accept native JSON booleans and common hand-edited configuration values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off"}
    if value is None:
        return default
    return bool(value)


def parse_tls_not_after_days(not_after: str, now: datetime | None = None) -> int | None:
    """Parse an OpenSSL 'notAfter' timestamp string into whole days remaining."""
    if not not_after:
        return None
    try:
        expiry_ts = ssl.cert_time_to_seconds(not_after)
        expiry_dt = datetime.fromtimestamp(expiry_ts, tz=timezone.utc)
        current = now if now is not None else datetime.now(tz=timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return int((expiry_dt - current).total_seconds() // 86400)
    except (ValueError, OSError):
        return None


def probe_tls_days_left(url: str, timeout: float = 3.0) -> int | None:
    """Best-effort TLS certificate expiry probe for HTTPS URLs. Never raises."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    host = parsed.hostname
    try:
        port = parsed.port or 443
    except ValueError:
        return None
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=min(timeout, 3.0)) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
                cert = tls_sock.getpeercert()
        if not cert:
            return None
        return parse_tls_not_after_days(str(cert.get("notAfter") or ""))
    except Exception:
        return None


def cached_tls_days_left(url: str, timeout: float = 3.0, *, now: float | None = None) -> int | None:
    """probe_tls_days_left with a per-host:port cache; failed probes are not cached."""
    parsed = urlparse(url)
    try:
        key = (str(parsed.hostname or "").lower(), int(parsed.port or 443))
    except ValueError:
        return None
    current = time.monotonic() if now is None else now
    with _TLS_CACHE_LOCK:
        cached = _TLS_DAYS_CACHE.get(key)
    if cached is not None:
        probed_at, days = cached
        age = current - probed_at
        if 0 <= age < TLS_PROBE_CACHE_SECONDS:
            return days - int(age // 86400)
    days_left = probe_tls_days_left(url, timeout=timeout)
    if days_left is not None:
        with _TLS_CACHE_LOCK:
            _TLS_DAYS_CACHE[key] = (current, days_left)
    return days_left


def _read_capped(response: requests.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        chunks.append(chunk[: limit - size])
        size += len(chunks[-1])
        if size >= limit:
            break
    return b"".join(chunks)


def _decode_body(response: requests.Response, body: bytes) -> str:
    """Decode with the declared charset, else UTF-8.

    Without a charset in Content-Type, requests assumes ISO-8859-1 for text/*,
    which garbles UTF-8 Chinese pages so a Chinese keyword never matches.
    """
    content_type = str(response.headers.get("Content-Type", "")).lower()
    encoding = response.encoding if "charset=" in content_type and response.encoding else "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


_DNS_TEXT_PATTERN = re.compile(r"NameResolutionError|Failed to resolve|getaddrinfo failed", re.IGNORECASE)


def _is_dns_failure(error: BaseException) -> bool:
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, socket.gaierror) or _DNS_TEXT_PATTERN.search(f"{type(current).__name__} {current}"):
            return True
        pending.extend((current.__cause__, current.__context__))
    return False


def check(
    address: str,
    *,
    timeout_seconds: float | int | str = DEFAULT_TIMEOUT_SECONDS,
    expected_text: str = "",
    verify_tls: bool | str = True,
) -> dict[str, object]:
    """Check a web or device-login page without using or storing credentials."""
    url = address if address.startswith(("http://", "https://")) else f"http://{address}"
    timeout = _timeout_seconds(timeout_seconds)
    marker = expected_text.strip()
    try:
        requests.Request("GET", url).prepare()
    except (requests.exceptions.RequestException, ValueError) as error:
        return make_result(INTERNAL, error_msg="网址格式无效，无法解析主机或端口" if has_login(address) else str(error))
    check_tls = _as_bool(verify_tls)
    try:
        start = time.perf_counter()
        with requests.get(
            url,
            timeout=timeout,
            allow_redirects=True,
            verify=check_tls,
            headers={"User-Agent": USER_AGENT},
            stream=True,
        ) as response:
            body = _read_capped(response, HTTP_BODY_LIMIT_BYTES)
            latency = round((time.perf_counter() - start) * 1000, 2)
        if not 200 <= response.status_code < 400:
            return make_result(REFUSED, latency=latency, error_msg=f"HTTP 状态码 {response.status_code}")
        if marker and marker.casefold() not in _decode_body(response, body).casefold():
            return make_result(
                REFUSED, latency=latency,
                error_msg="预期文本未找到，请检查是否跳转到异常页面或登录页已变更",
            )
        detail = f"HTTP {response.status_code}"
        if marker:
            detail += "；页面标识已匹配"
        days_left: int | None = None
        if not check_tls:
            detail += "；已忽略 HTTPS 证书校验"
        elif url.lower().startswith("https://"):
            days_left = cached_tls_days_left(url, timeout=timeout)
            if days_left is not None:
                detail += f"；证书剩 {days_left} 天"
        result: dict[str, object] = make_result(OK, latency=latency, detail=detail)
        if days_left is not None:
            result["tls_days_left"] = days_left
        return result
    except (requests.RequestException, ValueError) as error:
        # ValueError covers urllib3 LocationParseError from a server's broken redirect.
        message = str(redact_text(str(error), address))
        if _is_dns_failure(error):
            return make_result(DNS_FAIL, error_msg=message)
        if isinstance(error, requests.Timeout):
            return make_result(TIMEOUT, error_msg=message)
        return make_result(REFUSED, error_msg=message)
