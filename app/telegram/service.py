from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model_settings import AgentModelConfig, load_agent_model_config
from app.agents.sessions import create_agent_session
from app.core.config import Settings
from app.core.errors import AppError
from app.db.models import (
    AgentMessage,
    AgentRun,
    AgentSession,
    TelegramChatSession,
    TelegramProcessedUpdate,
    User,
)
from app.mcp.runtime import McpRuntime
from app.telegram.bot import TelegramApiError, TelegramSender
from app.telegram.text import split_message

logger = logging.getLogger(__name__)

_ONLY_TEXT_REPLY = "Only text messages are supported right now. Please send your question as text."
_AUTHORIZATION_REPLY = (
    "This Telegram account is not authorized to use Retriv.\n"
    "This bot is configured for a single owner account. Your Telegram user id "
    "is {telegram_user_id} (chat id {chat_id}); an operator can set "
    "RETRIV_TELEGRAM_OWNER_TELEGRAM_ID to it if this is the intended account."
)
_HELP_REPLY = (
    "Send a text message and I will answer it with the Retriv agent.\n"
    "/new starts a fresh conversation.\n"
    "Your Telegram user id is {telegram_user_id}; this chat id is {chat_id}."
)
_NEW_SESSION_REPLY = (
    "Started a new conversation. The previous one is still available in the Retriv web UI."
)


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


def authorize_telegram_identity(
    settings: Settings,
    *,
    telegram_user_id: int,
    chat_id: int,
) -> UUID | None:
    """Return the owner's retriv user id, or ``None`` when the update is excluded.

    The bot serves exactly one Telegram account. That account's retriv user
    owns the sessions and supplies the workspace scope, so no other Telegram
    user is accepted. A missing owner pair (bot disabled) rejects everyone.
    ``telegram_allowed_chat_ids`` is an optional second gate; when it is empty
    every chat is accepted for the owner.
    """
    if settings.telegram_owner_telegram_id is None or settings.telegram_owner_user_id is None:
        return None
    if telegram_user_id != settings.telegram_owner_telegram_id:
        return None
    if settings.telegram_allowed_chat_ids and chat_id not in settings.telegram_allowed_chat_ids:
        return None
    return settings.telegram_owner_user_id


class TelegramAgentService:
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

    async def handle_update(self, update: dict[str, Any]) -> None:
        """Process one Telegram update exactly once."""
        update_id = _as_int(update.get("update_id"))
        if update_id is None:
            return
        if not await self._claim_update(update_id):
            logger.debug(
                "Skipping already processed Telegram update",
                extra={"update_id": update_id},
            )
            return

        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return
        if sender.get("is_bot") is True:
            return
        chat_id = _as_int(chat.get("id"))
        telegram_user_id = _as_int(sender.get("id"))
        if chat_id is None or telegram_user_id is None:
            return
        thread_id = _as_int(message.get("message_thread_id")) or 0

        try:
            await self._handle_message(
                message,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Telegram message handling failed",
                extra={"update_id": update_id, "chat_id": chat_id},
            )
            with suppress(TelegramApiError):
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text="Something went wrong while handling that message. Please try again.",
                )

    async def _handle_message(
        self,
        message: dict[str, Any],
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
    ) -> None:
        if not self._limiter.allow(f"{chat_id}:{telegram_user_id}"):
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=(
                    "Too many messages. Please wait "
                    f"{self._settings.telegram_rate_limit_window_seconds} seconds "
                    "and try again."
                ),
            )
            return

        user_id = authorize_telegram_identity(
            self._settings,
            telegram_user_id=telegram_user_id,
            chat_id=chat_id,
        )
        if user_id is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_AUTHORIZATION_REPLY.format(
                    telegram_user_id=telegram_user_id, chat_id=chat_id
                ),
            )
            return

        async with self._session_factory() as db:
            user = await db.get(User, user_id)
            if user is None or not user.is_active:
                await self._reply(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=_AUTHORIZATION_REPLY.format(
                        telegram_user_id=telegram_user_id, chat_id=chat_id
                    ),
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

            command = text.strip().split(maxsplit=1)[0].lower().split("@", 1)[0]
            if command == "/new":
                await self._reset_session(
                    db,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    user_id=user.id,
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
                user=user,
                chat_id=chat_id,
                thread_id=thread_id,
                text=text,
            )

    async def _run_agent_turn(
        self,
        db: AsyncSession,
        *,
        user: User,
        chat_id: int,
        thread_id: int,
        text: str,
    ) -> None:
        config = await load_agent_model_config(db)
        if config is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=(
                    "The Retriv agent is not configured yet. "
                    "Ask an administrator to set a chat model."
                ),
            )
            return

        try:
            agent_session = await self._session_for(
                db,
                chat_id=chat_id,
                thread_id=thread_id,
                user_id=user.id,
            )
            _, run = await self._run_manager.start_run(
                db,
                session_id=agent_session.id,
                current_user=user,
                message=text,
                runtime=self._runtime,
                settings=self._settings,
                config=config,
            )
        except AppError as exc:
            await self._reply(chat_id=chat_id, thread_id=thread_id, text=exc.detail)
            return

        logger.info(
            "Telegram agent run started",
            extra={
                "run_id": str(run.id),
                "session_id": str(agent_session.id),
                "chat_id": chat_id,
                "user_id": str(user.id),
            },
        )

        typing_task = asyncio.create_task(
            self._typing_loop(chat_id=chat_id, thread_id=thread_id),
            name=f"telegram-typing-{run.id}",
        )
        content: str | None = None
        error_message: str | None = None
        cancelled = False
        timed_out = False
        try:
            async with asyncio.timeout(self._settings.telegram_run_timeout_seconds):
                async for chunk in self._run_manager.stream_events(
                    run_id=run.id,
                    user_id=user.id,
                ):
                    event = _event_from_sse(chunk)
                    if event is None:
                        continue
                    event_type = event.get("type")
                    if event_type == "final":
                        content = str(event.get("content") or "")
                    elif event_type == "error":
                        error_message = str(event.get("message") or "The agent run failed.")
                    elif event_type == "cancelled":
                        cancelled = True
        except TimeoutError:
            timed_out = True
        finally:
            typing_task.cancel()
            with suppress(asyncio.CancelledError):
                await typing_task

        if timed_out:
            with suppress(Exception):
                async with self._session_factory() as cancel_db:
                    await self._run_manager.cancel_run(
                        cancel_db,
                        run_id=run.id,
                        user_id=user.id,
                    )
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The agent run took too long and was cancelled. Please try again.",
            )
            return
        if error_message is not None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=f"The agent run failed: {error_message}",
            )
            return
        if cancelled:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The agent run was cancelled.",
            )
            return
        if content is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The agent run ended without a final response.",
            )
            return
        await self._reply(chat_id=chat_id, thread_id=thread_id, text=content)

    async def _typing_loop(self, *, chat_id: int, thread_id: int) -> None:
        while True:
            with suppress(TelegramApiError):
                await self._bot.send_chat_action(
                    chat_id=chat_id,
                    action="typing",
                    message_thread_id=thread_id or None,
                )
            await asyncio.sleep(self._settings.telegram_typing_interval_seconds)

    async def _reply(self, *, chat_id: int, thread_id: int, text: str) -> None:
        content = text if text.strip() else "The agent returned an empty response."
        for part in split_message(content):
            await self._bot.send_message(
                chat_id=chat_id,
                text=part,
                message_thread_id=thread_id or None,
            )

    async def _claim_update(self, update_id: int) -> bool:
        async with self._session_factory() as db:
            if await db.get(TelegramProcessedUpdate, update_id) is not None:
                return False
            db.add(TelegramProcessedUpdate(update_id=update_id))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return False
            return True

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

    async def _session_for(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        user_id: UUID,
    ) -> AgentSession:
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
            )
        )
        if mapping is not None and mapping.user_id == user_id:
            existing = await db.get(AgentSession, mapping.agent_session_id)
            if existing is not None:
                return existing

        agent_session = await create_agent_session(db, user_id=user_id, commit=False)
        if mapping is None:
            db.add(
                TelegramChatSession(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    user_id=user_id,
                    agent_session_id=agent_session.id,
                )
            )
        else:
            mapping.user_id = user_id
            mapping.agent_session_id = agent_session.id
            mapping.updated_at = datetime.now(UTC)
        await db.commit()
        return agent_session

    async def _reset_session(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        user_id: UUID,
    ) -> AgentSession:
        agent_session = await create_agent_session(db, user_id=user_id, commit=False)
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
            )
        )
        if mapping is None:
            db.add(
                TelegramChatSession(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    user_id=user_id,
                    agent_session_id=agent_session.id,
                )
            )
        else:
            mapping.user_id = user_id
            mapping.agent_session_id = agent_session.id
            mapping.updated_at = datetime.now(UTC)
        await db.commit()
        return agent_session


def _as_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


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
