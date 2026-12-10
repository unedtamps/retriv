from __future__ import annotations

import re

_TELEGRAM_BOT_PATH = re.compile(r"/bot[^/\s]+/")


def redact_telegram_bot_url(value: str) -> str:
    """Remove the bot token from a Bot API URL.

    Telegram puts the token in the path (``/bot<token>/sendMessage``), so the
    URL itself is a secret. Use this before a URL reaches a log or a trace.
    """
    return _TELEGRAM_BOT_PATH.sub("/bot<redacted>/", value)
