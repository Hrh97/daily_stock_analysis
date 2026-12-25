# -*- coding: utf-8 -*-
import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.parse
from typing import List, Optional

import requests

from src.config import Config
from src.formatters import (
    markdown_tables_to_key_value_rows,
    strip_hidden_markdown_metadata,
)
from src.notification_sender.dingtalk_card import build_dingtalk_cards
from src.notification_sender.custom_webhook_sender import sanitize_webhook_log_text

logger = logging.getLogger(__name__)

DINGTALK_MAX_WIRE_BYTES = 20000


class DingtalkSender:
    def __init__(self, config: Config):
        self.config = config
        self.webhook_url = config.dingtalk_webhook_url
        self.secret = config.dingtalk_secret

    def _card_settings(self):
        card_enabled = bool(getattr(self.config, "dingtalk_card_enabled", True))
        report_url = (getattr(self.config, "dingtalk_report_url", None) or "").strip()
        return card_enabled, report_url

    def _build_signed_url(self) -> str:
        if not self.secret:
            return self.webhook_url
        timestamp = str(round(time.time() * 1000))
        secret_enc = self.secret.encode('utf-8')
        string_to_sign = f'{timestamp}\n{self.secret}'
        string_to_sign_enc = string_to_sign.encode('utf-8')
        hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        separator = "&" if "?" in self.webhook_url else "?"
        return f"{self.webhook_url}{separator}timestamp={timestamp}&sign={sign}"

    @staticmethod
    def _payload_wire_bytes(display_title: str, text: str) -> int:
        """Measure actual requests.post(json=...) wire bytes (ASCII-escaped JSON)."""
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": display_title,
                "text": text,
            },
        }
        return len(json.dumps(payload, ensure_ascii=True).encode("utf-8"))

    @classmethod
    def _split_with_sample_title(
        cls,
        content: str,
        *,
        sample_title: str,
        first_prefix: str,
        max_bytes: int,
    ) -> List[str]:
        """Split content losslessly using ``sample_title`` as worst-case title budget."""
        chunks: List[str] = []
        remaining = content
        is_first = True

        while remaining:
            prefix = first_prefix if is_first else ""
            if cls._payload_wire_bytes(sample_title, prefix + remaining) <= max_bytes:
                chunks.append(remaining)
                break
            if cls._payload_wire_bytes(sample_title, prefix + remaining[:1]) > max_bytes:
                # Extreme edge case: title + prefix alone exceeds budget -> drop prefix
                prefix = ""
                if cls._payload_wire_bytes(sample_title, remaining[:1]) > max_bytes:
                    break
            low, high = 1, len(remaining)
            while low < high:
                mid = (low + high + 1) // 2
                if cls._payload_wire_bytes(sample_title, prefix + remaining[:mid]) <= max_bytes:
                    low = mid
                else:
                    high = mid - 1
            split_at = low
            if split_at < len(remaining):
                nl = remaining.rfind("\n", max(0, split_at // 2), split_at)
                if nl > 0:
                    split_at = nl + 1
            chunks.append(remaining[:split_at].rstrip())
            remaining = remaining[split_at:].lstrip("\n")
            is_first = False

        return [c for c in chunks if c]

    @classmethod
    def _split_chunks_by_wire_bytes(
        cls,
        content: str,
        safe_title: str,
        *,
        max_bytes: int = DINGTALK_MAX_WIRE_BYTES,
    ) -> List[str]:
        """Split content losslessly so every serialized JSON request fits ``max_bytes``."""
        base_title = safe_title or "通知 (Notification)"
        first_prefix = f"### {safe_title}\n\n" if safe_title else ""

        if cls._payload_wire_bytes(base_title, first_prefix + content) <= max_bytes:
            return [content]

        # Converge pagination suffix digit width (e.g. "(99/99)" -> "(999/999)") so
        # multi-digit chunk headers (>=100 chunks) never push any payload past max_bytes.
        digits = 2
        while True:
            sample_count = "9" * digits
            sample_title = f"{base_title} ({sample_count}/{sample_count})"
            chunks = cls._split_with_sample_title(
                content,
                sample_title=sample_title,
                first_prefix=first_prefix,
                max_bytes=max_bytes,
            )
            if not chunks:
                return []
            needed_digits = len(str(len(chunks)))
            if needed_digits <= digits:
                return chunks
            digits = needed_digits

    def _send_action_card(
        self,
        url: str,
        title: str,
        text: str,
        report_url: str,
        timeout_seconds: int,
    ) -> bool:
        card = {
            "title": title,
            "text": text,
            "btnOrientation": "0",
            "singleTitle": "打开分析工作台",
            "singleURL": report_url,
        }
        payload = {"msgtype": "actionCard", "actionCard": card}
        try:
            response = requests.post(
                url,
                json=payload,
                headers={'Content-Type': 'application/json'},
                timeout=timeout_seconds,
            )
            response.raise_for_status()
            result = response.json()
            if result.get("errcode") == 0:
                logger.info("DingTalk card sent successfully")
                return True
            logger.error(
                "DingTalk card send failed (DingTalk API error): %s",
                sanitize_webhook_log_text(url, result, response=response, max_len=300),
            )
            return False
        except Exception as e:
            logger.error(
                "Failed to send DingTalk actionCard: %s",
                sanitize_webhook_log_text(url, e, exc=e, max_len=300),
            )
            return False

    def _send_markdown_text(
        self,
        url: str,
        text: str,
        display_title: str,
        timeout_seconds: int,
    ) -> bool:
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": display_title,
                "text": text,
            },
        }
        try:
            response = requests.post(
                url,
                json=payload,
                headers={'Content-Type': 'application/json'},
                timeout=timeout_seconds,
            )
            response.raise_for_status()
            result = response.json()
            if result.get("errcode") == 0:
                logger.info("DingTalk markdown message sent successfully")
                return True
            logger.error(
                "DingTalk markdown send failed (DingTalk API error): %s",
                sanitize_webhook_log_text(url, result, response=response, max_len=300),
            )
            return False
        except Exception as e:
            logger.error(
                "Failed to send DingTalk markdown message: %s",
                sanitize_webhook_log_text(url, e, exc=e, max_len=300),
            )
            return False

    def _send_markdown_report(
        self,
        url: str,
        content: str,
        title: str,
        timeout_seconds: int,
    ) -> bool:
        # 限制标题长度，防止极端长标题吃掉过多 JSON 字节预算
        safe_title = (title[:100] + "...") if title and len(title) > 100 else title
        # 按实际 requests.post(json=...) ASCII 线缆字节严控 <= 20,000 bytes
        chunks = self._split_chunks_by_wire_bytes(
            content,
            safe_title,
            max_bytes=DINGTALK_MAX_WIRE_BYTES,
        )
        if not chunks:
            logger.error("DingTalk content could not fit within %d wire bytes", DINGTALK_MAX_WIRE_BYTES)
            return False
        all_success = True

        for index, chunk in enumerate(chunks):
            text = f"### {safe_title}\n\n{chunk}" if index == 0 and safe_title else chunk

            display_title = safe_title or "通知 (Notification)"
            if len(chunks) > 1:
                display_title = f"{display_title} ({index + 1}/{len(chunks)})"

            if not self._send_markdown_text(url, text, display_title, timeout_seconds):
                all_success = False

            if len(chunks) > 1 and index < len(chunks) - 1:
                time.sleep(0.5)

        return all_success

    def send_to_dingtalk(self, content: str, title: str = "", timeout_seconds: int = 10) -> bool:
        """发送 Markdown/卡片消息到钉钉群 (Send DingTalk message)"""
        if not self.webhook_url:
            return False
        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        if not sanitized_content:
            return False
        formatted_content = markdown_tables_to_key_value_rows(sanitized_content, bullet="•")

        # 1. 签名逻辑 (Security Signature)
        url = self._build_signed_url()

        # 2. 优先发送完整 actionCard（去表格 + 自动分条 + 完整报告按钮）
        card_enabled, report_url = self._card_settings()
        if card_enabled and report_url:
            cards = build_dingtalk_cards(sanitized_content)
            if cards:
                all_success = True
                use_card = True
                for index, card in enumerate(cards):
                    if use_card:
                        if self._send_action_card(
                            url,
                            card["title"],
                            card["text"],
                            report_url,
                            timeout_seconds,
                        ):
                            if index < len(cards) - 1:
                                time.sleep(0.5)
                            continue
                        logger.warning("DingTalk actionCard send failed, falling back to markdown chunks")
                        use_card = False
                    if not self._send_markdown_text(
                        url,
                        card["text"],
                        card["title"],
                        timeout_seconds,
                    ):
                        all_success = False
                    if index < len(cards) - 1:
                        time.sleep(0.5)
                return all_success

        # 3. 非股票报告或未启用卡片时，按线缆字节分段发送 Markdown
        return self._send_markdown_report(url, formatted_content, title, timeout_seconds)
