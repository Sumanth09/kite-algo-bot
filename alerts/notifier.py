"""Alerting: Telegram + email + console, behind one interface.

Alerts are best-effort — a failed notification must never crash the trading
loop, so every send is wrapped and logged. Configure via environment variables
(see .env.example). If nothing is configured, alerts fall back to logging only.
"""
from __future__ import annotations

import os
import smtplib
from email.mime.text import MIMEText
from typing import List, Optional

from utils.logger import get_logger

logger = get_logger("alerts")


class Notifier:
    def __init__(
        self,
        telegram_token: str = "",
        telegram_chat_id: str = "",
        enabled: bool = True,
    ):
        self.telegram_token = telegram_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.telegram_chat_id = telegram_chat_id or os.getenv("TELEGRAM_CHAT_ID", "")
        self.enabled = enabled
        self._channels: List[str] = []
        if self.telegram_token and self.telegram_chat_id:
            self._channels.append("telegram")
        if os.getenv("SMTP_HOST") and os.getenv("ALERT_EMAIL_TO"):
            self._channels.append("email")

    def send(self, message: str, level: str = "INFO") -> None:
        """Fan out a message to all configured channels; never raises."""
        text = f"[{level}] {message}"
        logger.info("ALERT %s", text)
        if not self.enabled:
            return
        if "telegram" in self._channels:
            self._telegram(text)
        if "email" in self._channels and level in ("WARNING", "ERROR", "CRITICAL"):
            self._email(subject=f"[AlgoBot] {level}", body=message)

    # ------------------------------------------------------------------
    def _telegram(self, text: str) -> None:
        try:
            import requests  # local import keeps requests optional
            url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
            requests.post(
                url,
                json={"chat_id": self.telegram_chat_id, "text": text},
                timeout=5,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Telegram alert failed: %s", exc)

    def _email(self, subject: str, body: str) -> None:
        try:
            host = os.getenv("SMTP_HOST", "")
            port = int(os.getenv("SMTP_PORT", "587"))
            user = os.getenv("SMTP_USER", "")
            password = os.getenv("SMTP_PASSWORD", "")
            to_addr = os.getenv("ALERT_EMAIL_TO", "")
            msg = MIMEText(body)
            msg["Subject"] = subject
            msg["From"] = user or "algobot@localhost"
            msg["To"] = to_addr
            with smtplib.SMTP(host, port, timeout=10) as server:
                server.starttls()
                if user:
                    server.login(user, password)
                server.send_message(msg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Email alert failed: %s", exc)


class NullNotifier(Notifier):
    """No-op notifier for backtests."""

    def __init__(self) -> None:
        super().__init__(enabled=False)

    def send(self, message: str, level: str = "INFO") -> None:  # noqa: D401
        logger.debug("ALERT(suppressed) [%s] %s", level, message)
