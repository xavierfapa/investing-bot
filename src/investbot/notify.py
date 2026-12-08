"""Telegram notifications for risk limits, bot stops and repeated errors.

Trades are deliberately not notified (they are on the dashboard). A failing
notification is logged and never interrupts the bot.
"""

from __future__ import annotations

import logging

import httpx

from investbot.config import TelegramConfig

log = logging.getLogger(__name__)

CATEGORIES = ("risk_limit", "bot_stopped", "error")


class Notifier:
    def send(self, category: str, text: str) -> bool:
        return False


class TelegramNotifier(Notifier):
    def __init__(
        self,
        token: str,
        chat_id: str,
        categories: list[str],
        *,
        transport: httpx.BaseTransport | None = None,
        prefix: str = "investbot (paper)",
    ):
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id
        self.categories = set(categories)
        self.prefix = prefix
        self._http = httpx.Client(timeout=10, transport=transport)

    def send(self, category: str, text: str) -> bool:
        if category not in self.categories:
            return False
        try:
            r = self._http.post(self._url, json={"chat_id": self.chat_id, "text": f"[{self.prefix}] {text}"})
            r.raise_for_status()
            return True
        except Exception as exc:  # never let a notification break the bot
            # Don't log the URL: it contains the bot token.
            log.warning("Telegram notification failed: %s", type(exc).__name__)
            return False


def build_notifier(cfg: TelegramConfig) -> Notifier:
    if not cfg.enabled:
        return Notifier()
    if not cfg.token or not cfg.chat_id:
        log.warning("Telegram enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set; notifications off")
        return Notifier()
    return TelegramNotifier(cfg.token, cfg.chat_id, list(cfg.notify_on))
