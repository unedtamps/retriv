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
    """Long-poll the Bot API and hand each update to the agent service."""

    def __init__(
        self,
        *,
        service: TelegramAgentService,
        bot: TelegramUpdates,
        poll_timeout_seconds: int = 30,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        self._service = service
        self._bot = bot
        self._poll_timeout_seconds = poll_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds

    async def run(self) -> None:
        offset = await self._service.next_update_offset()
        with suppress(Exception):
            await self._service.prune_processed_updates()
        logger.info("Telegram poller started", extra={"offset": offset})

        backoff = 1.0
        last_pruned = monotonic()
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
                try:
                    await self._service.handle_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Telegram update failed",
                        extra={"update_id": update_id},
                    )


def _as_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None
