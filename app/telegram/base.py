"""Shared dependencies and reply plumbing for the Telegram service mixins."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model_settings import AgentModelConfig
from app.core.config import Settings
from app.db.models import AgentMessage, AgentRun, User
from app.mcp.runtime import McpRuntime
from app.telegram.bot import TelegramApiError, TelegramSender
from app.telegram.helpers import ChatRateLimiter
from app.telegram.text import render_telegram_html, split_message

logger = logging.getLogger(__name__)


class AgentRunExecutor(Protocol):
    """The slice of ``AgentRunManager`` the Telegram front end needs."""

    async def start_run(
        self,
        db: AsyncSession,
        *,
        session_id: UUID,
        current_user: User,
        message: str,
        runtime: McpRuntime,
        settings: Settings,
        config: AgentModelConfig,
    ) -> tuple[AgentMessage, AgentRun]: ...

    def stream_events(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        after_seq: int = 0,
    ) -> AsyncIterator[bytes]: ...

    async def cancel_run(
        self,
        db: AsyncSession,
        *,
        run_id: UUID,
        user_id: UUID,
    ) -> AgentRun: ...


class TelegramServiceBase:
    """Dependencies every mixin may use, plus the Bot API reply path."""

    _session_factory: async_sessionmaker[AsyncSession]
    _bot: TelegramSender
    _run_manager: AgentRunExecutor
    _settings: Settings
    _runtime: McpRuntime
    _limiter: ChatRateLimiter
    _login_limiter: ChatRateLimiter

    async def _reply(
        self,
        *,
        chat_id: int,
        thread_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        content = text if text.strip() else "The agent returned an empty response."
        parts = split_message(content)
        last_index = len(parts) - 1
        for index, part in enumerate(parts):
            # Keep the inline buttons attached to the end of a split answer,
            # and quote the original message once, on the first part.
            part_markup = reply_markup if index == last_index else None
            part_reply_to = reply_to_message_id if index == 0 else None
            try:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=render_telegram_html(part),
                    message_thread_id=thread_id or None,
                    parse_mode="html",
                    reply_markup=part_markup,
                    reply_to_message_id=part_reply_to,
                )
            except TelegramApiError:
                # The Bot API rejects malformed entities with a 400. The
                # answer is still worth delivering, so resend it verbatim.
                logger.warning(
                    "Telegram rejected the HTML reply; resending as plain text",
                    extra={"chat_id": chat_id},
                )
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=part,
                    message_thread_id=thread_id or None,
                    reply_markup=part_markup,
                )
