"""WeCom (Enterprise WeChat) group robot client."""
from __future__ import annotations

import logging
from dataclasses import replace

import requests

from app.integrations import delivery
from app.integrations.delivery import DeliveryOutcome


class WeChatNotifier:
    """Sends Markdown notifications to a configured WeCom group robot."""

    LIMIT_CODES = frozenset({45009})

    def __init__(self, webhook_url: str, logger: logging.Logger) -> None:
        self.webhook_url = webhook_url.strip()
        self.logger = logger

    def send_markdown(self, content: str) -> bool:
        """Return True only when WeCom accepts the notification."""
        return self.send_markdown_detailed(content).state == "sent"

    def send_markdown_detailed(self, content: str) -> DeliveryOutcome:
        if not self.webhook_url:
            self.logger.warning("未配置企业微信 Webhook，跳过告警发送")
            return DeliveryOutcome("failed", False, "未配置企业微信 Webhook")
        secrets = delivery.url_secrets(self.webhook_url)
        try:
            response = requests.post(
                self.webhook_url,
                json={"msgtype": "markdown", "markdown": {"content": content}},
                timeout=delivery.TIMEOUT_SECONDS,
                allow_redirects=False,
            )
            outcome = delivery.classify_response(response, code_fields=("errcode",), limit_codes=self.LIMIT_CODES, secrets=secrets)
        except Exception as error:
            outcome = delivery.classify_exception(error, secrets)
        if outcome.state != "sent":
            # Deliberately not logger.exception(): requests embeds the full request URL (including the
            # secret webhook key) in exception text, and a traceback dump would repeat that same text.
            self.logger.error("企业微信告警发送失败：%s", outcome.error)
        return replace(outcome, webhook_hash=delivery.webhook_hash(self.webhook_url))
