from __future__ import annotations

import asyncio
import io
import logging
from datetime import timedelta

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import RetryAfter

from src.config.settings import settings

logger = logging.getLogger(__name__)


class TelegramSender:
    def __init__(self, token: str | None = None, channel_id: str | None = None, retries: int = 3):
        self.token = token or settings.telegram_token
        self.channel_id = channel_id or settings.channel_id
        self.retries = retries
        self.bot = Bot(token=self.token) if self.token else None

    async def send_photo(self, image: io.BytesIO, caption: str):
        if not self.bot or not self.channel_id:
            raise RuntimeError("Telegram sender is not configured")
        for attempt in range(1, self.retries + 1):
            try:
                image.seek(0)
                return await self.bot.send_photo(
                    chat_id=self.channel_id,
                    photo=image,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
            except RetryAfter as exc:
                # Only a confirmed refusal is safe to retry. A timeout may mean delivery.
                wait = exc.retry_after
                delay = int(wait.total_seconds() if isinstance(wait, timedelta) else wait) + 1
                if attempt >= self.retries or delay > 30:
                    raise
                logger.warning("Telegram flood control. Retry %s/%s in %ss.", attempt, self.retries, delay)
                await asyncio.sleep(delay)

        raise RuntimeError("Telegram send failed after retries.")
