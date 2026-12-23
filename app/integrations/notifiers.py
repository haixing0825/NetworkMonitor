"""Multi-channel webhook notification adapters (WeCom, DingTalk, Feishu, Custom JSON)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
import threading
import urllib.parse
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Iterable, Protocol

import requests

from app.core.desktop_alert import as_bool
from app.integrations.wechat import WeChatNotifier

_FONT_TAG_RE = re.compile(r"</?font(?:\s+[^>]*)?>", re.IGNORECASE)
_SECRET_QUERY_RE = re.compile(r"((?:key|access_token|sign|token)=)[^&\s\"']+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_TARGET_LINE_RE = re.compile(r"(?:故障对象|恢复对象|对象)\*\*[:：]\s*([^\n]+)")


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


def strip_wecom_tags(markdown_text: str) -> str:
    """Remove WeCom-specific <font color=...> wrappers for DingTalk/Feishu/plain channels."""
    return _FONT_TAG_RE.sub("", str(markdown_text or "")).strip()


def extract_message_meta(markdown_content: str) -> dict[str, str]:
    """Extract clean title, level, target, and plain markdown content from an alert body."""
    cleaned = strip_wecom_tags(markdown_content)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    title = lines[0].lstrip("#").strip() if lines else "网哨通知"

    if any(word in title for word in ("恢复", "全部正常", "测试")):
        level = "recovery" if "恢复" in title else "info"
    elif any(word in title for word in ("预警", "有异常")):
        level = "warning"
    elif "告警" in title:
        level = "critical"
    else:
        level = "info"

    target = ""
    match = _TARGET_LINE_RE.search(cleaned)
    if match:
        target = match.group(1).strip()

    return {
        "title": title,
        "level": level,
        "target": target,
        "content": cleaned,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }


def parse_custom_headers(raw: str) -> dict[str, str]:
    """Parse custom HTTP headers from either a JSON object string or 'Key: Value' lines."""
    text = str(raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("自定义 Headers JSON 必须是键值对对象。")
        return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip()}
    headers: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise ValueError(f"自定义 Header 格式错误（缺少冒号）：{stripped}")
        key, val = stripped.split(":", 1)
        if key.strip():
            headers[key.strip()] = val.strip()
    return headers


def render_custom_payload(template_raw: str, meta: dict[str, str]) -> dict[str, Any]:
    """Build a JSON payload dict from a user template or a clean default schema."""
    text = str(template_raw or "").strip()
    if not text:
        return {
            "source": "NetworkMonitor",
            "title": meta["title"],
            "level": meta["level"],
            "target": meta["target"],
            "content": meta["content"],
            "timestamp": meta["timestamp"],
        }

    rendered = text
    for key in ("title", "content", "level", "target", "timestamp"):
        # JSON-escape inner string value (without surrounding quotes) so quotes/newlines never break JSON.
        escaped = json.dumps(meta.get(key, ""), ensure_ascii=False)[1:-1]
        rendered = rendered.replace("{{" + key + "}}", escaped)
    parsed = json.loads(rendered)
    if not isinstance(parsed, dict):
        raise ValueError("自定义 Webhook 模板必须是有效的 JSON 对象。")
    return parsed


def build_dingtalk_signed_url(webhook_url: str, secret: str, *, timestamp_ms: int | None = None) -> str:
    """Append DingTalk HMAC-SHA256 timestamp and sign parameters when secret is configured."""
    url = webhook_url.strip()
    sec = secret.strip()
    if not sec:
        return url
    ts = str(timestamp_ms if timestamp_ms is not None else int(round(time.time() * 1000)))
    string_to_sign = f"{ts}\n{sec}".encode("utf-8")
    hmac_code = hmac.new(sec.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts}&sign={sign}"


def build_feishu_signature(secret: str, *, timestamp_sec: int | None = None) -> tuple[str, str]:
    """Compute Feishu custom bot v2 (timestamp, sign) pair."""
    ts = str(timestamp_sec if timestamp_sec is not None else int(time.time()))
    string_to_sign = f"{ts}\n{secret.strip()}".encode("utf-8")
    hmac_code = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
    return ts, base64.b64encode(hmac_code).decode("utf-8")


class DingTalkNotifier:
    """Sends Markdown notifications to a DingTalk custom group robot."""

    def __init__(self, webhook_url: str, logger: logging.Logger, *, secret: str = "") -> None:
        self.webhook_url = webhook_url.strip()
        self.secret = secret.strip()
        self.logger = logger

    def send_markdown(self, content: str) -> bool:
        if not self.webhook_url:
            return False
        meta = extract_message_meta(content)
        target_url = build_dingtalk_signed_url(self.webhook_url, self.secret)
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": meta["title"], "text": meta["content"]},
        }
        try:
            response = requests.post(target_url, json=payload, timeout=5)
            response.raise_for_status()
            data = response.json()
            if int(data.get("errcode", 0)) != 0:
                self.logger.error("钉钉机器人拒绝消息: %s", data.get("errmsg", "未知错误"))
                return False
            return True
        except (requests.RequestException, ValueError) as error:
            self.logger.error(
                "钉钉告警发送失败（%s）：%s",
                type(error).__name__,
                redact_secrets(str(error), (self.webhook_url, target_url, self.secret)),
            )
            return False


class FeishuNotifier:
    """Sends interactive card notifications to a Feishu / Lark custom group robot."""

    _HEADER_COLORS = {
        "critical": "red",
        "warning": "orange",
        "recovery": "green",
        "info": "blue",
    }

    def __init__(self, webhook_url: str, logger: logging.Logger, *, secret: str = "") -> None:
        self.webhook_url = webhook_url.strip()
        self.secret = secret.strip()
        self.logger = logger

    def send_markdown(self, content: str) -> bool:
        if not self.webhook_url:
            return False
        meta = extract_message_meta(content)
        body_lines = meta["content"].splitlines()
        body_md = "\n".join(body_lines[1:]).strip() if len(body_lines) > 1 else meta["content"]
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "template": self._HEADER_COLORS.get(meta["level"], "blue"),
                    "title": {"tag": "plain_text", "content": meta["title"]},
                },
                "elements": [{"tag": "markdown", "content": body_md}],
            },
        }
        if self.secret:
            ts, sign = build_feishu_signature(self.secret)
            payload["timestamp"] = ts
            payload["sign"] = sign
        try:
            response = requests.post(self.webhook_url, json=payload, timeout=5)
            response.raise_for_status()
            data = response.json()
            code = data.get("code", data.get("StatusCode", 0))
            if int(code or 0) != 0:
                self.logger.error("飞书机器人拒绝消息: %s", data.get("msg") or data.get("StatusMessage") or "未知错误")
                return False
            return True
        except (requests.RequestException, ValueError) as error:
            self.logger.error(
                "飞书告警发送失败（%s）：%s",
                type(error).__name__,
                redact_secrets(str(error), (self.webhook_url, self.secret)),
            )
            return False


class CustomWebhookNotifier:
    """Sends customizable JSON HTTP POST payloads to an internal alerting platform."""

    def __init__(
        self,
        webhook_url: str,
        logger: logging.Logger,
        *,
        headers_raw: str = "",
        template_raw: str = "",
    ) -> None:
        self.webhook_url = webhook_url.strip()
        self.headers_raw = headers_raw
        self.template_raw = template_raw
        self.logger = logger

    def send_markdown(self, content: str) -> bool:
        if not self.webhook_url:
            return False
        meta = extract_message_meta(content)
        secret_values: list[str] = [self.webhook_url]
        try:
            headers = parse_custom_headers(self.headers_raw)
            secret_values.extend(headers.values())
            payload = render_custom_payload(self.template_raw, meta)
        except ValueError as error:
            self.logger.error("自定义 Webhook 配置解析失败：%s", redact_secrets(str(error), secret_values))
            return False
        req_headers = {"Content-Type": "application/json; charset=utf-8"}
        req_headers.update(headers)
        try:
            response = requests.post(self.webhook_url, json=payload, headers=req_headers, timeout=5)
            response.raise_for_status()
            return True
        except requests.RequestException as error:
            self.logger.error(
                "自定义 Webhook 发送失败（%s）：%s",
                type(error).__name__,
                redact_secrets(str(error), secret_values),
            )
            return False


MESSAGE_KINDS = {
    "alert": "故障告警", "recovery": "恢复通知", "follow_up": "维护后补报", "correlation": "关联告警", "warning": "性能预警",
    "platform_open": "平台事件", "platform_close": "平台恢复", "report": "报告", "other": "其他",
}


def describe_message(content: str) -> tuple[str, str]:
    """What kind of message this is (a key of MESSAGE_KINDS), and what it is about."""
    meta = extract_message_meta(content)
    title = meta["title"]
    for prefix, kind in (("【平台事件】", "platform_open"), ("【平台恢复】", "platform_close")):
        if title.startswith(prefix):
            return kind, title.removeprefix(prefix)[:200]
    kind = "other"
    for word, found in (("报告", "report"), ("关联告警", "correlation"), ("预警", "warning"), ("恢复", "recovery"), ("告警", "alert")):
        if word in title:
            kind = found
            break
    if kind == "alert" and "维护已结束" in content:
        kind = "follow_up"
    return kind, (meta["target"] or title)[:200]


class NotificationLog(Protocol):
    """Where deliveries are recorded: the database."""
    def add_notifications(self, rows: list[dict[str, Any]]) -> None: ...
    def notification_failures(self) -> tuple[int, dict[str, Any] | None]: ...
    def notification_channels(self) -> list[dict[str, Any]]: ...


class MultiChannelNotifier:
    """Dispatches notifications across all enabled webhook channels with uniform API."""

    def __init__(self, settings: dict[str, Any], logger: logging.Logger, *, log: NotificationLog | None = None) -> None:
        self.logger = logger
        self._settings: dict[str, Any] = {}
        self._log = log
        self._unlogged: deque[dict[str, Any]] = deque(maxlen=200)  # not in the log (yet)
        self._log_lock = threading.Lock()
        self.update_settings(settings)

    @property
    def webhook_url(self) -> str:
        """Backward-compatible property reflecting the legacy WeCom webhook URL."""
        return str(self._settings.get("wechat_webhook", "")).strip()

    @webhook_url.setter
    def webhook_url(self, value: str) -> None:
        self._settings["wechat_webhook"] = str(value or "").strip()

    def update_settings(self, settings: dict[str, Any]) -> None:
        self._settings = dict(settings)

    def _active_adapters(self) -> list[tuple[str, Any]]:
        cfg = self._settings
        adapters: list[tuple[str, Any]] = []
        if as_bool(cfg.get("wechat_enabled", True)) and str(cfg.get("wechat_webhook", "")).strip():
            adapters.append(("企业微信", WeChatNotifier(str(cfg["wechat_webhook"]), self.logger)))
        if as_bool(cfg.get("dingtalk_enabled", False)) and str(cfg.get("dingtalk_webhook", "")).strip():
            adapters.append((
                "钉钉",
                DingTalkNotifier(
                    str(cfg["dingtalk_webhook"]),
                    self.logger,
                    secret=str(cfg.get("dingtalk_secret", "")),
                ),
            ))
        if as_bool(cfg.get("feishu_enabled", False)) and str(cfg.get("feishu_webhook", "")).strip():
            adapters.append((
                "飞书",
                FeishuNotifier(
                    str(cfg["feishu_webhook"]),
                    self.logger,
                    secret=str(cfg.get("feishu_secret", "")),
                ),
            ))
        if as_bool(cfg.get("custom_webhook_enabled", False)) and str(cfg.get("custom_webhook_url", "")).strip():
            adapters.append((
                "自定义Webhook",
                CustomWebhookNotifier(
                    str(cfg["custom_webhook_url"]),
                    self.logger,
                    headers_raw=str(cfg.get("custom_webhook_headers", "")),
                    template_raw=str(cfg.get("custom_webhook_template", "")),
                ),
            ))
        return adapters

    def send_markdown(self, content: str) -> bool:
        """Send to every enabled channel; return True if at least one channel succeeded."""
        adapters = self._active_adapters()
        if not adapters:
            self.logger.warning("未配置任何已启用的 Webhook 通知渠道，跳过发送")
            return False
        any_ok = False
        kind, subject = describe_message(content)
        rows: list[dict[str, Any]] = []
        for name, adapter in adapters:
            try:
                ok = bool(adapter.send_markdown(content))
                error = "发送失败"
            except Exception as exc:
                ok, error = False, str(exc) or type(exc).__name__
            any_ok = any_ok or ok
            # Shown on the health page: never keep a URL (webhook tokens live in it).
            rows.append({"sent_at": datetime.now().isoformat(timespec="seconds"), "kind": kind, "subject": subject,
                         "channel": name, "ok": ok, "error": "" if ok else scrub_error(error, self._secret_values())})
        self._record(rows)
        return any_ok

    def _secret_values(self) -> list[str]:
        cfg = self._settings
        values = [str(cfg.get(k, "")) for k in (
            "wechat_webhook", "dingtalk_webhook", "dingtalk_secret", "feishu_webhook", "feishu_secret", "custom_webhook_url",
        )]
        for line in str(cfg.get("custom_webhook_headers", "")).splitlines():
            if ":" in line:
                values.append(line.split(":", 1)[1].strip())
        return [v for v in values if v.strip()]

    def _record(self, rows: list[dict[str, Any]]) -> None:
        with self._log_lock:
            self._unlogged.extend(rows)
            if self._log is None:
                return
            try:
                self._log.add_notifications(list(self._unlogged))
                self._unlogged.clear()
            except Exception:
                self.logger.exception("保存通知投递记录失败，下次发送时重试")

    def failure_summary(self) -> dict[str, Any]:
        """Failures in the last 24 hours, the most recent one of them, and how each channel does."""
        count, last, channels = 0, None, {}
        with self._log_lock:
            waiting = list(self._unlogged)
        if self._log is not None:
            try:
                count, last = self._log.notification_failures()
                channels = {row["channel"]: row for row in self._log.notification_channels()}
            except Exception:
                self.logger.exception("读取通知投递记录失败")
                count, last, channels = 0, None, {}
        cutoff = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
        for row in waiting:
            channel = channels.setdefault(row["channel"], {"channel": row["channel"], "last_ok": None, "last_failed": None})
            channel["failing"] = not row["ok"]
            channel["last_ok" if row["ok"] else "last_failed"] = row["sent_at"]
            if not row["ok"] and row["sent_at"] >= cutoff:
                count, last = count + 1, row
        return {
            "count_24h": count,
            "last": {"time": last["sent_at"], "channel": last["channel"], "error": last["error"]} if last else None,
            "channels": list(channels.values()),
        }


def test_single_channel(channel: str, settings: dict[str, Any], logger: logging.Logger) -> tuple[bool, str]:
    """Send a test notification to one specific channel ('wechat'|'dingtalk'|'feishu'|'custom')."""
    sample = "# <font color=\"info\">网哨测试通知</font>\n> 告警通知渠道连接测试成功。"
    if channel == "wechat":
        url = str(settings.get("wechat_webhook", "")).strip()
        if not url:
            return False, "请先填写企业微信 Webhook 地址。"
        ok = WeChatNotifier(url, logger).send_markdown(sample)
        return ok, "测试消息已发送到企业微信群。" if ok else "发送失败，请检查企业微信 Webhook 地址与网络连通性。"
    if channel == "dingtalk":
        url = str(settings.get("dingtalk_webhook", "")).strip()
        if not url:
            return False, "请先填写钉钉机器人 Webhook 地址。"
        ok = DingTalkNotifier(url, logger, secret=str(settings.get("dingtalk_secret", ""))).send_markdown(sample)
        return ok, "测试消息已发送到钉钉群。" if ok else "发送失败，请检查钉钉 Webhook、加签 Secret 或关键词设置。"
    if channel == "feishu":
        url = str(settings.get("feishu_webhook", "")).strip()
        if not url:
            return False, "请先填写飞书机器人 Webhook 地址。"
        ok = FeishuNotifier(url, logger, secret=str(settings.get("feishu_secret", ""))).send_markdown(sample)
        return ok, "测试消息已发送到飞书群。" if ok else "发送失败，请检查飞书 Webhook 与签名校验 Secret。"
    if channel == "custom":
        url = str(settings.get("custom_webhook_url", "")).strip()
        if not url:
            return False, "请先填写自定义 Webhook 地址。"
        try:
            parse_custom_headers(str(settings.get("custom_webhook_headers", "")))
            render_custom_payload(str(settings.get("custom_webhook_template", "")), extract_message_meta(sample))
        except ValueError as error:
            return False, str(error)
        ok = CustomWebhookNotifier(
            url,
            logger,
            headers_raw=str(settings.get("custom_webhook_headers", "")),
            template_raw=str(settings.get("custom_webhook_template", "")),
        ).send_markdown(sample)
        return ok, "自定义 Webhook 测试推送成功。" if ok else "发送失败，请检查目标接口地址、Headers 与连通性。"
    return False, f"未知通知渠道：{channel}"
