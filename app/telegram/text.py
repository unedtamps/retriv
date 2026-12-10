from __future__ import annotations

TELEGRAM_MAX_MESSAGE_CHARS = 4096
_CODE_FENCE = "```"


def utf16_units(value: str) -> int:
    """Count what Telegram counts: UTF-16 code units, not Python characters."""
    return sum(2 if ord(character) > 0xFFFF else 1 for character in value)


def _max_prefix_index(value: str, limit: int) -> int:
    units = 0
    for index, character in enumerate(value):
        width = 2 if ord(character) > 0xFFFF else 1
        if units + width > limit:
            return index
        units += width
    return len(value)


def split_message(text: str, limit: int = TELEGRAM_MAX_MESSAGE_CHARS) -> list[str]:
    """Split one answer into Telegram-sized messages without dropping text.

    Telegram caps a message at 4096 UTF-16 code units, so an answer full of
    emoji can exceed the limit sooner than ``len`` suggests. Splits prefer
    paragraph breaks, then newlines, then spaces. A split that would land
    inside a Markdown code fence closes the fence at the end of one part and
    reopens it at the start of the next, so both parts render as code.
    """
    if limit < 16:
        raise ValueError("limit must be at least 16 UTF-16 code units")
    if not text:
        return [""]
    if utf16_units(text) <= limit:
        return [text]

    parts: list[str] = []
    remaining = text
    while utf16_units(remaining) > limit:
        window_end = _max_prefix_index(remaining, limit)
        window = remaining[:window_end]
        split = _preferred_split(window)
        prefix = remaining[:split]
        if prefix.count(_CODE_FENCE) % 2 == 1:
            opening = prefix.rfind(_CODE_FENCE)
            if opening >= window_end // 2:
                split = opening
            else:
                close = "\n" + _CODE_FENCE
                budget = limit - utf16_units(close)
                if utf16_units(prefix) > budget:
                    budget_end = _max_prefix_index(remaining, budget)
                    split = _preferred_split(remaining[:budget_end])
                chunk = remaining[:split].rstrip("\n") + close
                parts.append(chunk)
                remaining = _CODE_FENCE + "\n" + remaining[split:].lstrip("\n")
                continue
        parts.append(remaining[:split])
        remaining = remaining[split:]
    parts.append(remaining)
    return parts


def _preferred_split(window: str) -> int:
    for separator in ("\n\n", "\n", " "):
        index = window.rfind(separator)
        if index >= len(window) // 2:
            return index + len(separator)
    return len(window)
