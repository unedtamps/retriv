"""Small, dependency-free helpers shared by the Telegram front end."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from time import monotonic
from typing import Any
from uuid import UUID

from app.infrastructure.storage import ObjectStorage

# Telegram's Bot API caps photos at 10 MB; both visual replies and rendered
# PDF page previews are checked against it before upload.
_MAX_PHOTO_BYTES = 10 * 1024 * 1024


class ChatRateLimiter:
    """In-memory sliding-window limiter keyed per chat and Telegram user.

    This is deliberately process-local: a restart clears it, and several API
    replicas each enforce their own share. That bounds accidental floods and
    is documented as such; it is not a security boundary.
    """

    def __init__(
        self,
        *,
        max_messages: int,
        window_seconds: int,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._max_messages = max_messages
        self._window_seconds = window_seconds
        self._clock = clock
        self._events: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = self._clock()
        cutoff = now - self._window_seconds
        events = self._events.get(key)
        if events is None:
            events = deque()
            self._events[key] = events
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= self._max_messages:
            return False
        events.append(now)
        if len(self._events) > 10_000:
            self._prune_all(cutoff)
        return True

    def _prune_all(self, cutoff: float) -> None:
        for key in list(self._events):
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if not events:
                del self._events[key]


def _rate_limit_text(window_seconds: int) -> str:
    return f"Too many messages. Please wait {window_seconds} seconds and try again."


def _parse_command(text: object) -> tuple[str, str]:
    if not isinstance(text, str) or not text.strip():
        return "", ""
    parts = text.strip().split(maxsplit=1)
    command = parts[0].lower().split("@", 1)[0]
    argument = parts[1].strip() if len(parts) > 1 else ""
    return command, argument


def _as_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


def _int_list(value: Any) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, int) and not isinstance(item, bool)]


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, str)]


def _read_storage_bytes(
    storage: ObjectStorage,
    bucket: str,
    key: str,
    max_bytes: int,
) -> bytes:
    """Read at most ``max_bytes`` from one stored object, closing the stream."""
    stream = storage.open_object(bucket=bucket, key=key)
    try:
        data = stream.read(max_bytes + 1)
    finally:
        stream.close()
    if len(data) > max_bytes:
        raise ValueError("stored object exceeds the size limit")
    return data


def _event_from_sse(chunk: bytes) -> dict[str, Any] | None:
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        if not line.startswith("data: "):
            continue
        try:
            parsed = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None
