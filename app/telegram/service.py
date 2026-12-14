"""Telegram update handling: identity binding, commands and agent turns.

An update is guarded in memory while it runs and recorded in
``telegram_processed_updates`` only after it completes. A handler that raises
is reported to the user and left unrecorded, so a Telegram redelivery can
retry it. The poller advances the Bot API offset when it dispatches, so a
process crash can still lose an update that never completed; that is the
documented at-most-once edge across restarts.

The class is assembled from mixins so each concern stays readable:
``auth`` (identity and login), ``delivery`` (agent turns and replies) and
``callbacks`` (inline citation/document buttons).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import TelegramProcessedUpdate
from app.mcp.runtime import McpRuntime
from app.telegram.auth import (
    _CHAT_NOT_ALLOWED_REPLY,
    _IDENTITY_FAILURE_REPLIES,
)
from app.telegram.auth import (
    TelegramIdentity as TelegramIdentity,
)
from app.telegram.base import AgentRunExecutor
from app.telegram.bot import TelegramApiError, TelegramSender
from app.telegram.callbacks import CallbackMixin
from app.telegram.delivery import DeliveryMixin
from app.telegram.helpers import (
    ChatRateLimiter,
    _as_int,
    _parse_command,
    _rate_limit_text,
)
from app.telegram.helpers import (
    _as_uuid as _as_uuid,
)
from app.telegram.helpers import (
    _event_from_sse as _event_from_sse,
)
from app.telegram.helpers import (
    _int_list as _int_list,
)
from app.telegram.helpers import (
    _read_storage_bytes as _read_storage_bytes,
)
from app.telegram.helpers import (
    _str_list as _str_list,
)

logger = logging.getLogger(__name__)

_ONLY_TEXT_REPLY = "Only text messages are supported right now. Please send your question as text."
_HELP_REPLY = (
    "Send a text message and I will answer it with the Retriv agent.\n"
    "/login <api-key> connects your Retriv account (private chats only).\n"
    "/logout disconnects this Telegram account.\n"
    "/new starts a fresh conversation.\n"
    "Your Telegram user id is {telegram_user_id}; this chat id is {chat_id}."
)
_NEW_SESSION_REPLY = (
    "Started a new conversation. The previous one is still available in the Retriv web UI."
)


class TelegramAgentService(CallbackMixin, DeliveryMixin):
    """Coordinate Telegram updates across the auth, callback and delivery mixins."""

    _in_flight: set[int]

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        bot: TelegramSender,
        run_manager: AgentRunExecutor,
        settings: Settings,
        runtime: McpRuntime,
    ) -> None:
        self._session_factory = session_factory
        self._bot = bot
        self._run_manager = run_manager
        self._settings = settings
        self._runtime = runtime
        self._limiter = ChatRateLimiter(
            max_messages=settings.telegram_rate_limit_messages,
            window_seconds=settings.telegram_rate_limit_window_seconds,
        )
        self._login_limiter = ChatRateLimiter(
            max_messages=settings.telegram_login_rate_limit_attempts,
            window_seconds=settings.telegram_login_rate_limit_window_seconds,
        )
        # An update is claimed in memory while it runs and recorded only after
        # the handler completes. A duplicate delivery is skipped in flight, and
        # a failed handler stays unrecorded so a Telegram redelivery can retry
        # it. The poller still advances its offset when it dispatches updates,
        # so a process crash after dispatch can lose an update that never
        # completed; that is the documented at-most-once edge.
        self._in_flight: set[int] = set()
        # A Telegram ``file_id`` lets a later tap resend the same document
        # without reading the object store or uploading the bytes again. Keyed
        # by ``(sha256, filename)`` and bounded FIFO so it cannot grow without
        # limit in a long-lived process.
        self._document_file_ids: dict[tuple[str, str], str] = {}

    async def handle_update(self, update: dict[str, Any]) -> None:
        """Handle one Telegram update, guarding duplicates and failures."""
        update_id = _as_int(update.get("update_id"))
        if update_id is None:
            return
        if update_id in self._in_flight:
            return
        self._in_flight.add(update_id)
        try:
            if await self._was_processed(update_id):
                logger.debug(
                    "Skipping already processed Telegram update",
                    extra={"update_id": update_id},
                )
                return
            callback_query = update.get("callback_query")
            if isinstance(callback_query, dict):
                await self._handle_callback_update(update_id, callback_query)
                return
            await self._handle_message_update(update_id, update)
        finally:
            self._in_flight.discard(update_id)

    async def _handle_callback_update(
        self,
        update_id: int,
        callback_query: dict[str, Any],
    ) -> None:
        completed = True
        try:
            await self._handle_callback_query(callback_query)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Telegram callback handling failed",
                extra={"update_id": update_id},
            )
            completed = False
            callback_query_id = callback_query.get("id")
            if isinstance(callback_query_id, str) and callback_query_id:
                with suppress(TelegramApiError):
                    await self._bot.answer_callback_query(
                        callback_query_id=callback_query_id,
                        text="Something went wrong. Please try again.",
                        show_alert=True,
                    )
        if completed:
            await self._mark_processed(update_id)

    async def _handle_message_update(self, update_id: int, update: dict[str, Any]) -> None:
        target = self._message_target(update)
        if target is None:
            await self._mark_processed(update_id)
            return
        message, chat_id, thread_id, telegram_user_id, chat_type = target
        completed = True
        try:
            await self._handle_message(
                message,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                chat_type=chat_type,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Telegram message handling failed",
                extra={"update_id": update_id, "chat_id": chat_id},
            )
            completed = False
            with suppress(TelegramApiError):
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=("Something went wrong while handling that message. Please try again."),
                )
        if completed:
            await self._mark_processed(update_id)

    def _message_target(
        self,
        update: dict[str, Any],
    ) -> tuple[dict[str, Any], int, int, int, str] | None:
        """Extract the message and its routing ids, or None when not handled."""
        message = update.get("message")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return None
        if sender.get("is_bot") is True:
            return None
        chat_id = _as_int(chat.get("id"))
        telegram_user_id = _as_int(sender.get("id"))
        if chat_id is None or telegram_user_id is None:
            return None
        thread_id = _as_int(message.get("message_thread_id")) or 0
        return message, chat_id, thread_id, telegram_user_id, str(chat.get("type") or "")

    async def _handle_message(
        self,
        message: dict[str, Any],
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        chat_type: str,
    ) -> None:
        if not self._chat_allowed(chat_id):
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_CHAT_NOT_ALLOWED_REPLY,
            )
            return

        command, argument = _parse_command(message.get("text"))
        async with self._session_factory() as db:
            if await self._handle_auth_command(
                db,
                command=command,
                message=message,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                chat_type=chat_type,
                argument=argument,
            ):
                return

            if not self._limiter.allow(f"{chat_id}:{telegram_user_id}"):
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=_rate_limit_text(self._settings.telegram_rate_limit_window_seconds),
                )
                return

            identity = await self._resolve_identity(
                db,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
            )
            if isinstance(identity, str):
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=_IDENTITY_FAILURE_REPLIES[identity],
                )
                return

            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=_ONLY_TEXT_REPLY,
                )
                return

            if command == "/new":
                await self._reset_session(
                    db,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    telegram_user_id=telegram_user_id,
                    identity=identity,
                )
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=_NEW_SESSION_REPLY,
                )
                return
            if command in {"/start", "/help"}:
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=_HELP_REPLY.format(
                        telegram_user_id=telegram_user_id,
                        chat_id=chat_id,
                    ),
                )
                return

            await self._run_agent_turn(
                db,
                identity=identity,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                text=text,
            )

    async def _handle_auth_command(
        self,
        db: AsyncSession,
        *,
        command: str,
        message: dict[str, Any],
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        chat_type: str,
        argument: str,
    ) -> bool:
        if command == "/login":
            await self._handle_login(
                db,
                message=message,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                chat_type=chat_type,
                argument=argument,
            )
            return True
        if command == "/logout":
            await self._handle_logout(
                db,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
            )
            return True
        return False

    async def _was_processed(self, update_id: int) -> bool:
        async with self._session_factory() as db:
            return await db.get(TelegramProcessedUpdate, update_id) is not None

    async def _mark_processed(self, update_id: int) -> None:
        async with self._session_factory() as db:
            db.add(TelegramProcessedUpdate(update_id=update_id))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()

    async def next_update_offset(self) -> int:
        async with self._session_factory() as db:
            latest = await db.scalar(select(func.max(TelegramProcessedUpdate.update_id)))
        return int(latest) + 1 if latest is not None else 0

    async def prune_processed_updates(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(days=self._settings.telegram_update_retention_days)
        async with self._session_factory() as db:
            await db.execute(
                delete(TelegramProcessedUpdate).where(TelegramProcessedUpdate.processed_at < cutoff)
            )
            await db.commit()
