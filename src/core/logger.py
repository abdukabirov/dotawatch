from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from urllib.parse import quote, quote_plus

from config import OPENDOTA_API_KEY, STEAM_API_KEY, STRATZ_TOKEN, TELEGRAM_TOKEN


class RedactingFormatter(logging.Formatter):
    """Sanitize the rendered message, including traceback and urllib3 retry diagnostics."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in (STEAM_API_KEY, OPENDOTA_API_KEY, STRATZ_TOKEN, TELEGRAM_TOKEN):
            if secret:
                for value in (secret, quote(secret, safe=""), quote_plus(secret)):
                    text = text.replace(value, "[redacted]")
        text = re.sub(r"(?i)([?&](?:api_?key|key|token|access_token|password)=)[^\s&#]+", r"\1[redacted]", text)
        text = re.sub(r"(?i)(bearer\s+)[^\s,]+", r"\1[redacted]", text)
        return re.sub(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}", "[redacted]", text)


def setup_logging(level: str = "INFO") -> None:
    formatter = RedactingFormatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers = [
        RotatingFileHandler("bot.log", maxBytes=2 * 1024 * 1024, backupCount=2,
                            encoding="utf-8", delay=True),
        logging.StreamHandler(),
    ]
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=handlers, force=True)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
