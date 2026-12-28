"""What became of a message that was sent to a webhook.

A message whose fate is not known must not be sent again by itself: the group would get it twice. So
everything counts as ``unknown`` except an answer that says yes or no, and a connection of which it is
certain that the message never went out.
"""
from __future__ import annotations

import hashlib
import re
import ssl
import time
import urllib.parse
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import requests
from urllib3 import exceptions as urllib3_errors

TIMEOUT_SECONDS = 5
DEFAULT_BACKOFF_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 3600.0
_BUSY = -1  # "the system is busy": says nothing about the message

_SECRET_QUERY_RE = re.compile(r"((?:key|access_token|sign|token)=)[^&\s\"']+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# Raised before the message is sent, because of what is in the settings.
_MISCONFIGURED = (
    requests.exceptions.MissingSchema, requests.exceptions.InvalidSchema, requests.exceptions.InvalidURL,
    requests.exceptions.InvalidHeader, requests.exceptions.InvalidJSONError,
)
_NOT_CONNECTED = (urllib3_errors.NewConnectionError, urllib3_errors.ConnectTimeoutError)  # also NameResolutionError
_MAY_HAVE_ARRIVED = (urllib3_errors.ProtocolError, urllib3_errors.ReadTimeoutError)
# TLS errors look alike before and after the message; these only happen while the connection is made.
_HANDSHAKE_REASONS = frozenset({
    "CERTIFICATE_VERIFY_FAILED", "WRONG_VERSION_NUMBER", "UNSUPPORTED_PROTOCOL", "NO_PROTOCOLS_AVAILABLE", "NO_SHARED_CIPHER",
    "HTTP_REQUEST", "DH_KEY_TOO_SMALL", "UNSAFE_LEGACY_RENEGOTIATION_DISABLED", "SSLV3_ALERT_HANDSHAKE_FAILURE",
    "TLSV1_ALERT_PROTOCOL_VERSION", "TLSV1_UNRECOGNIZED_NAME",
})


@dataclass(frozen=True)
class DeliveryOutcome:
    """``sent``; ``failed``: certainly not delivered; ``unknown``: perhaps delivered, so never sent again by
    itself. ``retryable``: a failure that may be gone the next time, after ``retry_after_seconds`` if given.
    ``error`` holds no secrets and no addresses."""

    state: Literal["sent", "failed", "unknown"]
    retryable: bool
    error: str = ""
    retry_after_seconds: float | None = None
    webhook_hash: str = ""


def redact_secrets(message: str, secrets: Iterable[str] = ()) -> str:
    """Scrub secret URLs, tokens, headers, and query credentials from log/error text."""
    text = str(message or "")
    for secret in secrets:
        value = str(secret or "").strip()
        if len(value) >= 4:
            text = text.replace(value, "<凭据已隐藏>")
    return _SECRET_QUERY_RE.sub(r"\1<已隐藏>", text)


def scrub_error(message: Any, secrets: Iterable[str] = ()) -> str:
    """Short error text safe to store and show: secrets and URLs removed, at most 200 characters."""
    return _URL_RE.sub("[地址已隐藏]", redact_secrets(str(message), secrets))[:200]


def url_secrets(url: str) -> list[str]:
    """The address, and its part after the host: errors of a connection name them separately, and the
    token of some robots is in the path."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return [url]
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    last = parts.path.rsplit("/", 1)[-1]
    return [url, path, parts.path, last if len(last) >= 12 else ""]  # "send" is no secret


def webhook_hash(url: str) -> str:
    """Tells whether the address is still the same, without telling the address; empty if there is none."""
    return hashlib.sha256(url.strip().encode("utf-8", "surrogatepass")).hexdigest() if url.strip() else ""


def _causes(error: BaseException) -> Iterator[BaseException]:
    """The error and what it was made of. Not ``__context__``: that may be any error someone was just
    dealing with, also one of another message."""
    waiting, seen = [error], set()
    while waiting:
        current = waiting.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        inner = (*current.args, getattr(current, "reason", None), getattr(current, "original_error", None), current.__cause__)
        waiting.extend(item for item in inner if isinstance(item, BaseException))


def _is_provably_unsent(error: BaseException) -> bool:
    causes = list(_causes(error))
    if any(isinstance(cause, _MAY_HAVE_ARRIVED) for cause in causes):
        return False
    return any(
        isinstance(cause, (requests.ConnectTimeout, ssl.SSLCertVerificationError, *_NOT_CONNECTED))
        or (isinstance(cause, ssl.SSLError) and cause.reason in _HANDSHAKE_REASONS)
        for cause in causes)


def classify_exception(error: BaseException, secrets: Iterable[str] = ()) -> DeliveryOutcome:
    text = f"（{type(error).__name__}）：{redact_secrets(str(error), secrets)}"
    if isinstance(error, _MISCONFIGURED):
        return DeliveryOutcome("failed", False, scrub_error(f"通知渠道配置无效{text}", secrets))
    if _is_provably_unsent(error):
        return DeliveryOutcome("failed", True, scrub_error(f"无法建立连接，消息未发出{text}", secrets))
    return DeliveryOutcome("unknown", False, scrub_error(f"送达状态未知{text}", secrets))


def _code(data: Any, fields: tuple[str, ...]) -> int | None:
    """The platform's own result code; None if the answer has none."""
    if not isinstance(data, dict):
        return None
    for field in fields:
        value = data.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,9}", value.strip()):
            return int(value)
    return None


def _retry_after(response: Any, default: float) -> float:
    raw = str(response.headers.get("Retry-After") or "").strip()
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw):
        seconds = float(raw)
    else:
        try:
            when = parsedate_to_datetime(raw)
            if when.tzinfo is None:  # HTTP dates are UTC; without this it would be taken as local time
                when = when.replace(tzinfo=timezone.utc)
            seconds = when.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return default
    return min(MAX_BACKOFF_SECONDS, max(1.0, seconds))


def classify_response(
    response: Any, *, code_fields: tuple[str, ...] = (), limit_codes: frozenset[int] = frozenset(),
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS, secrets: Iterable[str] = (),
) -> DeliveryOutcome:
    """``code_fields``: where the platform puts its result code; without any the HTTP status decides."""
    status = int(response.status_code)
    data = None
    if code_fields:
        try:
            data = response.json()
        except (ValueError, RecursionError):
            pass
    code = _code(data, code_fields)
    if code in limit_codes or status == 429:
        return DeliveryOutcome("failed", True, f"平台限流（{f'错误码 {code}' if code in limit_codes else 'HTTP 429'}）",
                               _retry_after(response, backoff_seconds))
    if 300 <= status < 500:
        return DeliveryOutcome("failed", False, f"平台拒绝了请求（HTTP {status}{'，不跟随重定向' if status < 400 else ''}）")
    if code is not None and code not in (0, _BUSY):
        said = next((data[name] for name in ("errmsg", "msg", "StatusMessage") if data.get(name)), "未知错误")
        return DeliveryOutcome("failed", False, scrub_error(f"平台拒绝了消息（错误码 {code}）：{said}", secrets))
    if 200 <= status < 300:
        if not code_fields or code == 0:
            return DeliveryOutcome("sent", False)
        return DeliveryOutcome("unknown", False, "送达状态未知：平台繁忙" if code == _BUSY else "送达状态未知：平台的响应中没有结果码")
    return DeliveryOutcome("unknown", False, f"送达状态未知（HTTP {status}）")
