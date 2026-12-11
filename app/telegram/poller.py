from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from time import monotonic
from typing import Any

from app.telegram.bot import TelegramApiError, TelegramUpdates
from app.telegram.service import TelegramAgentService

logger = logging.getLogger(__name__)

_MAX_BACKOFF_SECONDS = 60.0
_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60.0


class TelegramPoller:
    """Long-poll the Bot API and dispatch updates without blocking polling.

    ``getUpdates`` stays responsive: each update runs in its own task, guarded
    by a per-chat lock (so one chat keeps delivery order and never starts two
    runs at once) and a process-wide semaphore (so a burst cannot create
    unbounded concurrent agent runs). Shutdown cancels every in-flight task.
    """

    def __init__(
        self,
        *,
        service: TelegramAgentService,
        bot: TelegramUpdates,
        poll_timeout_seconds: int = 30,
        poll_interval_seconds: float = 1.0,
        max_concurrent_updates: int = 4,
    ) -> None:
        self._service = service
        self._bot = bot
        self._poll_timeout_seconds = poll_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._max_concurrent_updates = max_concurrent_updates
        self._semaphore: asyncio.Semaphore | None = None
        self._locks: dict[int, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def run(self) -> None:
        self._semaphore = asyncio.Semaphore(self._max_concurrent_updates)
        offset = await self._service.next_update_offset()
        with suppress(Exception):
            await self._service.prune_processed_updates()
        logger.info("Telegram poller started", extra={"offset": offset})

        backoff = 1.0
        last_pruned = monotonic()
        try:
            while True:
                if monotonic() - last_pruned >= _PRUNE_INTERVAL_SECONDS:
                    with suppress(Exception):
                        await self._service.prune_processed_updates()
                    last_pruned = monotonic()
                try:
                    updates = await self._bot.get_updates(
                        offset=offset,
                        poll_timeout=self._poll_timeout_seconds,
                    )
                except asyncio.CancelledError:
                    raise
                except TelegramApiError as exc:
                    logger.warning("Telegram getUpdates failed: %s", exc)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)
                    continue

                backoff = 1.0
                if not updates:
                    await asyncio.sleep(self._poll_interval_seconds)
                    continue

                for update in updates:
                    update_id = _as_int(update.get("update_id"))
                    if update_id is not None:
                        offset = max(offset, update_id + 1)
                    self._dispatch(update)
        finally:
            await self._cancel_handlers()

    def _dispatch(self, update: dict[str, Any]) -> None:
        update_id = _as_int(update.get("update_id"))
        chat_key = _chat_key(update)
        task = asyncio.create_task(
            self._handle_update(update, chat_key),
            name=f"telegram-update-{update_id if update_id is not None else 'unknown'}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle_update(self, update: dict[str, Any], chat_key: int) -> None:
        lock = self._locks.setdefault(chat_key, asyncio.Lock())
        async with lock:
            semaphore = self._semaphore
            if semaphore is None:
                semaphore = asyncio.Semaphore(self._max_concurrent_updates)
                self._semaphore = semaphore
            async with semaphore:
                try:
                    await self._service.handle_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Telegram update failed",
                        extra={"update_id": _as_int(update.get("update_id"))},
                    )

    async def _cancel_handlers(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


def _chat_key(update: dict[str, Any]) -> int:
    message = update.get("message")
    if isinstance(message, dict):
        chat = message.get("chat")
        if isinstance(chat, dict):
            chat_id = _as_int(chat.get("id"))
            if chat_id is not None:
                return chat_id
    callback_query = update.get("callback_query")
    if isinstance(callback_query, dict):
        callback_message = callback_query.get("message")
        if isinstance(callback_message, dict):
            chat = callback_message.get("chat")
            if isinstance(chat, dict):
                chat_id = _as_int(chat.get("id"))
                if chat_id is not None:
                    return chat_id
    return 0


def _as_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None
