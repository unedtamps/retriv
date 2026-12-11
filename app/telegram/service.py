"""Telegram update handling: identity binding, commands and agent turns.

An update is guarded in memory while it runs and recorded in
``telegram_processed_updates`` only after it completes. A handler that raises
is reported to the user and left unrecorded, so a Telegram redelivery can
retry it. The poller advances the Bot API offset when it dispatches, so a
process crash can still lose an update that never completed; that is the
documented at-most-once edge across restarts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Literal, Protocol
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
    ApiKey,
    Document,
    DocumentChunk,
    DocumentWorkspace,
    TelegramChatSession,
    TelegramProcessedUpdate,
    User,
    WorkspaceMembership,
)
from app.infrastructure.storage import ObjectStorage
from app.mcp.runtime import McpRuntime
from app.security.api_keys import hash_api_key, looks_like_api_key
from app.security.authorization import ROLE_PERMISSIONS
from app.telegram.bot import TelegramApiError, TelegramSender
from app.telegram.citations import (
    build_citation_keyboard,
    decode_citation_callback,
    extract_pdf_regions,
    format_citation_excerpt,
    format_citation_excerpt_html,
    render_highlighted_pdf_pages,
)
from app.telegram.text import (
    escape_html,
    format_sources_footer,
    render_telegram_html,
    split_message,
)
from app.visuals.renderer import render_visual_png
from app.visuals.spec import VisualSpec

logger = logging.getLogger(__name__)

_ROW_MEDIA_TYPES = frozenset(
    {
        "text/csv",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/json",
    }
)
_ONLY_TEXT_REPLY = "Only text messages are supported right now. Please send your question as text."
_CHAT_NOT_ALLOWED_REPLY = "This chat is not enabled for the Retriv bot."
_LOGIN_REQUIRED_REPLY = (
    "Use /login <api-key> in a private chat with the bot to connect your Retriv account."
)
_KEY_REVOKED_REPLY = (
    "The API key for this Telegram account is no longer valid. "
    "Use /login <api-key> in a private chat with the bot to reconnect."
)
_INACTIVE_ACCOUNT_REPLY = "That Retriv account is inactive."
_LOGIN_USAGE_REPLY = "Usage: /login <api-key> in a private chat with the bot."
_LOGIN_GROUP_REPLY = (
    "For your security, /login works only in a private chat with the bot. "
    "Please do not paste API keys into group chats."
)
_LOGIN_REFUSED_REPLY = (
    "That API key is not valid, has been revoked, or its account is inactive. "
    "Check the key and try /login again."
)
_LOGIN_RATE_LIMIT_REPLY = "Too many login attempts. Please wait a little and try again."
_LOGIN_CONFIRM_REPLY = (
    "Logged in as {username} (API key {prefix}...). "
    "Messages now use that account's workspace access."
)
_LOGOUT_REPLY = "Logged out. Use /login <api-key> in a private chat to connect again."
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

IdentityFailure = Literal["login", "revoked", "inactive"]
_MAX_PHOTO_BYTES = 10 * 1024 * 1024
_MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
_MAX_PDF_PREVIEW_BYTES = 100 * 1024 * 1024
_FILE_ID_CACHE_MAX = 512


@dataclass(frozen=True)
class TelegramIdentity:
    """The retriv user a Telegram message is allowed to act as."""

    user: User
    api_key_id: UUID | None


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
                return

            message = update.get("message")
            if not isinstance(message, dict):
                await self._mark_processed(update_id)
                return
            chat = message.get("chat")
            sender = message.get("from")
            if not isinstance(chat, dict) or not isinstance(sender, dict):
                await self._mark_processed(update_id)
                return
            if sender.get("is_bot") is True:
                await self._mark_processed(update_id)
                return
            chat_id = _as_int(chat.get("id"))
            telegram_user_id = _as_int(sender.get("id"))
            if chat_id is None or telegram_user_id is None:
                await self._mark_processed(update_id)
                return
            thread_id = _as_int(message.get("message_thread_id")) or 0

            completed = True
            try:
                await self._handle_message(
                    message,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    telegram_user_id=telegram_user_id,
                    chat_type=str(chat.get("type") or ""),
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
                        text=(
                            "Something went wrong while handling that message. Please try again."
                        ),
                    )

            if completed:
                await self._mark_processed(update_id)
        finally:
            self._in_flight.discard(update_id)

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

        raw_text = message.get("text")
        command, argument = _parse_command(raw_text)

        async with self._session_factory() as db:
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
                return
            if command == "/logout":
                await self._handle_logout(
                    db,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    telegram_user_id=telegram_user_id,
                )
                return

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

    async def _handle_callback_query(self, callback_query: dict[str, Any]) -> None:
        """Resolve and deliver one inline citation or document-download tap."""
        callback_query_id = callback_query.get("id")
        if not isinstance(callback_query_id, str) or not callback_query_id:
            return
        sender = callback_query.get("from")
        if not isinstance(sender, dict):
            await self._answer_callback(callback_query_id)
            return
        if sender.get("is_bot") is True:
            await self._answer_callback(
                callback_query_id,
                text="Anonymous or bot accounts cannot use citation buttons.",
                show_alert=True,
            )
            return
        cb_message = callback_query.get("message")
        data = callback_query.get("data")
        telegram_user_id = _as_int(sender.get("id"))
        chat = cb_message.get("chat") if isinstance(cb_message, dict) else None
        chat_id = _as_int(chat.get("id")) if isinstance(chat, dict) else None
        thread_id = (
            (_as_int(cb_message.get("message_thread_id")) or 0)
            if isinstance(cb_message, dict)
            else 0
        )
        reply_to_message_id = (
            _as_int(cb_message.get("message_id")) if isinstance(cb_message, dict) else None
        )

        if telegram_user_id is None or chat_id is None:
            await self._answer_callback(callback_query_id)
            return
        if not self._chat_allowed(chat_id):
            await self._answer_callback(
                callback_query_id,
                text=_CHAT_NOT_ALLOWED_REPLY,
                show_alert=True,
            )
            return
        if not self._limiter.allow(f"{chat_id}:{telegram_user_id}"):
            await self._answer_callback(
                callback_query_id,
                text=(
                    "Too many messages. Please wait "
                    f"{self._settings.telegram_rate_limit_window_seconds} seconds "
                    "and try again."
                ),
                show_alert=True,
            )
            return
        parsed = decode_citation_callback(data) if isinstance(data, str) else None
        if parsed is None:
            await self._answer_callback(
                callback_query_id,
                text="This citation button is no longer valid.",
                show_alert=True,
            )
            return

        bucket = ""
        object_key = ""
        media_type = ""
        size_bytes = 0
        sha256 = ""
        chunk_text = ""
        chunk_provenance: dict[str, Any] | None = None
        page_numbers: list[int] = []
        section_path: list[str] = []
        filename = "document"
        document_id: UUID | None = None

        async with self._session_factory() as db:
            identity = await self._resolve_identity(
                db,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
            )
            if isinstance(identity, str):
                await self._answer_callback(
                    callback_query_id,
                    text=_IDENTITY_FAILURE_REPLIES[identity],
                    show_alert=True,
                )
                return

            agent_message = await db.get(AgentMessage, parsed.message_id)
            source: dict[str, Any] | None = None
            if agent_message is not None:
                source = next(
                    (
                        candidate
                        for candidate in agent_message.sources or []
                        if isinstance(candidate, dict)
                        and candidate.get("index") == parsed.source_index
                    ),
                    None,
                )
            if source is None:
                await self._answer_callback(
                    callback_query_id,
                    text="That citation could not be found.",
                    show_alert=True,
                )
                return

            document_id = _as_uuid(source.get("document_id"))
            workspace_id = _as_uuid(source.get("workspace_id"))
            if document_id is None or workspace_id is None:
                await self._answer_callback(
                    callback_query_id,
                    text="That citation could not be found.",
                    show_alert=True,
                )
                return

            # Re-check the tapping user, not the message author: a group member
            # may tap a button on someone else's answer, and a role can change
            # between the answer and the tap.
            membership = await db.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.user_id == identity.user.id,
                    WorkspaceMembership.workspace_id == workspace_id,
                )
            )
            required_permission = "download" if parsed.kind == "doc" else "read"
            if membership is None or required_permission not in ROLE_PERMISSIONS.get(
                membership.role, frozenset()
            ):
                if parsed.kind == "doc":
                    denial = "Your workspace role does not allow downloading original files."
                else:
                    denial = "You do not have access to this document."
                await self._answer_callback(
                    callback_query_id,
                    text=denial,
                    show_alert=True,
                )
                return

            row = (
                await db.execute(
                    select(Document, DocumentWorkspace)
                    .join(DocumentWorkspace, DocumentWorkspace.document_id == Document.id)
                    .where(
                        Document.id == document_id,
                        DocumentWorkspace.document_id == document_id,
                        DocumentWorkspace.workspace_id == workspace_id,
                        Document.deleted_at.is_(None),
                        DocumentWorkspace.deleted_at.is_(None),
                    )
                )
            ).one_or_none()
            if row is None:
                await self._answer_callback(
                    callback_query_id,
                    text="That document is no longer available.",
                    show_alert=True,
                )
                return
            document, document_link = row
            filename = str(
                source.get("filename")
                or document_link.filename
                or document.original_filename
                or "document"
            )
            bucket = document.bucket
            object_key = document.object_key
            media_type = document.detected_media_type
            size_bytes = document.size_bytes
            sha256 = document.sha256
            page_numbers = _int_list(source.get("page_numbers"))
            section_path = _str_list(source.get("section_path"))

            chunk: DocumentChunk | None = None
            if parsed.kind == "cit":
                chunk_id = _as_uuid(source.get("chunk_id"))
                if chunk_id is not None:
                    chunk = await db.scalar(
                        select(DocumentChunk).where(
                            DocumentChunk.id == chunk_id,
                            DocumentChunk.document_id == document.id,
                        )
                    )
                if (
                    chunk is None
                    and document.active_processing_run_id is not None
                    and media_type not in _ROW_MEDIA_TYPES
                ):
                    ordinal = source.get("ordinal")
                    if isinstance(ordinal, int) and not isinstance(ordinal, bool):
                        chunk = await db.scalar(
                            select(DocumentChunk).where(
                                DocumentChunk.document_id == document.id,
                                DocumentChunk.processing_run_id
                                == document.active_processing_run_id,
                                DocumentChunk.ordinal == ordinal,
                            )
                        )
            if chunk is not None:
                chunk_text = chunk.text
                chunk_provenance = chunk.provenance
                if chunk.page_numbers:
                    page_numbers = list(chunk.page_numbers)
                if chunk.section_path:
                    section_path = list(chunk.section_path)

        if parsed.kind == "cit":
            # Clear the Telegram spinner before the slower render/upload.
            await self._answer_callback(callback_query_id)
            if (
                media_type == "application/pdf"
                and self._runtime.storage is not None
                and size_bytes <= _MAX_PDF_PREVIEW_BYTES
            ):
                pages: list[Any] = []
                try:
                    pdf_bytes = await asyncio.to_thread(
                        _read_storage_bytes,
                        self._runtime.storage,
                        bucket,
                        object_key,
                        _MAX_PDF_PREVIEW_BYTES,
                    )
                    regions_by_page = extract_pdf_regions(chunk_provenance)
                    pages = await asyncio.to_thread(
                        render_highlighted_pdf_pages,
                        pdf_bytes,
                        page_numbers=page_numbers,
                        regions_by_page=regions_by_page,
                        max_png_bytes=_MAX_PHOTO_BYTES,
                    )
                except Exception:
                    logger.warning(
                        "Could not render a cited PDF page preview",
                        extra={"chat_id": chat_id, "document_id": str(document_id)},
                        exc_info=True,
                    )
                if pages:
                    sent_any = False
                    for page in pages:
                        caption = escape_html(
                            f"[{parsed.source_index}] {filename} · p. {page.page_number}"
                        )
                        try:
                            await self._bot.send_photo(
                                chat_id=chat_id,
                                photo=page.png,
                                caption=caption,
                                message_thread_id=thread_id or None,
                                parse_mode="html",
                                reply_to_message_id=reply_to_message_id,
                            )
                            sent_any = True
                        except TelegramApiError:
                            logger.warning(
                                "Could not send a cited PDF page photo; falling back to excerpt",
                                extra={"chat_id": chat_id, "document_id": str(document_id)},
                            )
                    if sent_any:
                        return
            plain_excerpt = format_citation_excerpt(
                index=parsed.source_index,
                filename=filename,
                text=chunk_text,
                page_numbers=page_numbers,
                section_path=section_path,
            )
            html_excerpt = format_citation_excerpt_html(
                index=parsed.source_index,
                filename=filename,
                text=chunk_text,
                page_numbers=page_numbers,
                section_path=section_path,
            )
            try:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=html_excerpt,
                    message_thread_id=thread_id or None,
                    parse_mode="html",
                    reply_to_message_id=reply_to_message_id,
                )
            except TelegramApiError:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=plain_excerpt,
                    message_thread_id=thread_id or None,
                )
            return

        if size_bytes > _MAX_DOCUMENT_BYTES:
            await self._answer_callback(
                callback_query_id,
                text=(
                    "This file exceeds Telegram's 50 MB upload limit. "
                    "Download it from the Retriv web UI."
                ),
                show_alert=True,
            )
            return
        if self._runtime.storage is None:
            await self._answer_callback(
                callback_query_id,
                text="File storage is not available right now.",
                show_alert=True,
            )
            return
        await self._answer_callback(callback_query_id, text="Sending file…")

        cache_key = (sha256, filename)
        escaped_caption = escape_html(filename)
        cached_file_id = self._document_file_ids.get(cache_key)
        if cached_file_id is not None:
            try:
                await self._bot.send_document(
                    chat_id=chat_id,
                    document=cached_file_id,
                    filename=filename,
                    content_type=media_type,
                    caption=escaped_caption,
                    message_thread_id=thread_id or None,
                    parse_mode="html",
                    reply_to_message_id=reply_to_message_id,
                )
                return
            except TelegramApiError:
                # Telegram can expire or reject a reused file id; drop it and
                # fall through to a fresh byte upload.
                self._document_file_ids.pop(cache_key, None)

        try:
            file_bytes = await asyncio.to_thread(
                _read_storage_bytes,
                self._runtime.storage,
                bucket,
                object_key,
                _MAX_DOCUMENT_BYTES,
            )
        except Exception:
            logger.warning(
                "Could not read a cited document for Telegram",
                extra={"chat_id": chat_id, "document_id": str(document_id)},
                exc_info=True,
            )
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The file could not be loaded right now. Please try again later.",
                reply_to_message_id=reply_to_message_id,
            )
            return
        try:
            returned_file_id = await self._bot.send_document(
                chat_id=chat_id,
                document=file_bytes,
                filename=filename,
                content_type=media_type,
                caption=escaped_caption,
                message_thread_id=thread_id or None,
                parse_mode="html",
                reply_to_message_id=reply_to_message_id,
            )
        except TelegramApiError:
            logger.warning(
                "Could not upload a cited document to Telegram",
                extra={"chat_id": chat_id, "document_id": str(document_id)},
            )
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=(
                    "Telegram could not accept that file right now. "
                    "Download it from the Retriv web UI."
                ),
                reply_to_message_id=reply_to_message_id,
            )
            return
        if returned_file_id:
            if len(self._document_file_ids) >= _FILE_ID_CACHE_MAX:
                self._document_file_ids.pop(next(iter(self._document_file_ids)), None)
            self._document_file_ids[cache_key] = returned_file_id

    async def _answer_callback(
        self,
        callback_query_id: str,
        *,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        with suppress(TelegramApiError):
            await self._bot.answer_callback_query(
                callback_query_id=callback_query_id,
                text=text,
                show_alert=show_alert,
            )

    async def _handle_login(
        self,
        db: AsyncSession,
        *,
        message: dict[str, Any],
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        chat_type: str,
        argument: str,
    ) -> None:
        if chat_type != "private":
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_GROUP_REPLY,
            )
            return
        if not self._login_limiter.allow(str(telegram_user_id)):
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_RATE_LIMIT_REPLY,
            )
            return
        if not argument:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_USAGE_REPLY,
            )
            return

        record = await self._find_active_api_key(db, argument)
        if record is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_REFUSED_REPLY,
            )
            return
        user = await db.get(User, record.user_id)
        if user is None or not user.is_active:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_REFUSED_REPLY,
            )
            return

        # A Telegram user has one identity at a time. Replacing every mapping
        # drops old sessions from the previous account/chats instead of leaving
        # them reachable by the new login.
        await db.execute(
            delete(TelegramChatSession).where(
                TelegramChatSession.telegram_user_id == telegram_user_id
            )
        )
        agent_session = await create_agent_session(db, user_id=user.id, commit=False)
        record.last_used_at = datetime.now(UTC)
        db.add(
            TelegramChatSession(
                chat_id=chat_id,
                message_thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                user_id=user.id,
                api_key_id=record.id,
                agent_session_id=agent_session.id,
            )
        )
        await db.commit()

        message_id = _as_int(message.get("message_id"))
        if message_id is not None:
            try:
                await self._bot.delete_message(chat_id=chat_id, message_id=message_id)
            except TelegramApiError:
                logger.warning(
                    "Could not delete the Telegram message that carried an API key",
                    extra={"chat_id": chat_id, "telegram_user_id": telegram_user_id},
                )
        await self._reply(
            chat_id=chat_id,
            thread_id=thread_id,
            text=_LOGIN_CONFIRM_REPLY.format(
                username=user.username,
                prefix=record.key_prefix,
            ),
        )

    async def _handle_logout(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
    ) -> None:
        await db.execute(
            delete(TelegramChatSession).where(
                TelegramChatSession.telegram_user_id == telegram_user_id
            )
        )
        await db.commit()
        await self._reply(
            chat_id=chat_id,
            thread_id=thread_id,
            text=_LOGOUT_REPLY,
        )

    async def _resolve_identity(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
    ) -> TelegramIdentity | IdentityFailure:
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
                TelegramChatSession.telegram_user_id == telegram_user_id,
            )
        )
        if mapping is not None and mapping.api_key_id is not None:
            return await self._identity_from_key(db, mapping)

        # A private-chat /login authorizes the Telegram user, not only that
        # one chat. Group sessions are still separate, per requirement, and
        # are created from this binding on first use.
        binding = await db.scalar(
            select(TelegramChatSession)
            .where(
                TelegramChatSession.telegram_user_id == telegram_user_id,
                TelegramChatSession.api_key_id.is_not(None),
            )
            .order_by(TelegramChatSession.updated_at.desc())
            .limit(1)
        )
        if binding is not None:
            return await self._identity_from_key(db, binding)

        return "login"

    async def _identity_from_key(
        self,
        db: AsyncSession,
        mapping: TelegramChatSession,
    ) -> TelegramIdentity | IdentityFailure:
        api_key_id = mapping.api_key_id
        if api_key_id is None:
            return "login"
        record = await db.get(ApiKey, api_key_id)
        if record is None or record.revoked_at is not None:
            await self._drop_key_mappings(
                db,
                telegram_user_id=mapping.telegram_user_id,
                api_key_id=api_key_id,
            )
            return "revoked"
        user = await db.get(User, record.user_id)
        if user is None or not user.is_active:
            await self._drop_key_mappings(
                db,
                telegram_user_id=mapping.telegram_user_id,
                api_key_id=api_key_id,
            )
            return "inactive"
        if mapping.user_id != user.id:
            await self._drop_key_mappings(
                db,
                telegram_user_id=mapping.telegram_user_id,
                api_key_id=api_key_id,
            )
            return "revoked"
        return TelegramIdentity(user=user, api_key_id=api_key_id)

    async def _drop_key_mappings(
        self,
        db: AsyncSession,
        *,
        telegram_user_id: int,
        api_key_id: UUID,
    ) -> None:
        await db.execute(
            delete(TelegramChatSession).where(
                TelegramChatSession.telegram_user_id == telegram_user_id,
                TelegramChatSession.api_key_id == api_key_id,
            )
        )
        await db.commit()

    async def _find_active_api_key(self, db: AsyncSession, candidate: str) -> ApiKey | None:
        if not looks_like_api_key(candidate):
            return None
        return await db.scalar(
            select(ApiKey).where(
                ApiKey.key_hash == hash_api_key(candidate),
                ApiKey.revoked_at.is_(None),
            )
        )

    def _chat_allowed(self, chat_id: int) -> bool:
        return (
            not self._settings.telegram_allowed_chat_ids
            or chat_id in self._settings.telegram_allowed_chat_ids
        )

    async def _run_agent_turn(
        self,
        db: AsyncSession,
        *,
        identity: TelegramIdentity,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        text: str,
    ) -> None:
        user = identity.user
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
                telegram_user_id=telegram_user_id,
                identity=identity,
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
        sources: list[dict[str, Any]] = []
        visuals: list[dict[str, Any]] = []
        message_id: UUID | None = None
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
                        message_id = _as_uuid(event.get("message_id"))
                        sources = [
                            source
                            for source in event.get("sources") or []
                            if isinstance(source, dict)
                        ]
                        visuals = [
                            visual
                            for visual in event.get("visuals") or []
                            if isinstance(visual, dict)
                        ]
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
        footer = format_sources_footer(sources)
        reply_markup: dict[str, Any] | None = None
        if message_id is not None and sources:
            memberships = (
                await db.scalars(
                    select(WorkspaceMembership).where(WorkspaceMembership.user_id == user.id)
                )
            ).all()
            downloadable_workspace_ids = {
                membership.workspace_id
                for membership in memberships
                if "download" in ROLE_PERMISSIONS.get(membership.role, frozenset())
            }
            reply_markup = build_citation_keyboard(
                message_id,
                sources,
                downloadable_workspace_ids=downloadable_workspace_ids,
            )
        await self._reply(
            chat_id=chat_id,
            thread_id=thread_id,
            text=f"{content}\n\n{footer}" if footer else content,
            reply_markup=reply_markup,
        )
        for visual in visuals:
            await self._send_visual(chat_id=chat_id, thread_id=thread_id, visual=visual)

    async def _send_visual(
        self,
        *,
        chat_id: int,
        thread_id: int,
        visual: dict[str, Any],
    ) -> None:
        """Render one agent visual to PNG and upload it as a Telegram photo."""
        try:
            spec = VisualSpec.model_validate(visual)
            rendered = await asyncio.to_thread(render_visual_png, spec)
        except Exception:
            logger.exception(
                "Could not render a Telegram visual",
                extra={"chat_id": chat_id},
            )
            return
        if len(rendered.png) > _MAX_PHOTO_BYTES:
            logger.warning(
                "Telegram visual exceeds the photo size limit",
                extra={"chat_id": chat_id, "bytes": len(rendered.png)},
            )
            return
        try:
            await self._bot.send_photo(
                chat_id=chat_id,
                photo=rendered.png,
                caption=render_telegram_html(spec.title),
                message_thread_id=thread_id or None,
                parse_mode="html",
            )
        except TelegramApiError:
            logger.warning(
                "Could not send a Telegram visual",
                extra={"chat_id": chat_id},
            )

    async def _typing_loop(self, *, chat_id: int, thread_id: int) -> None:
        while True:
            with suppress(TelegramApiError):
                await self._bot.send_chat_action(
                    chat_id=chat_id,
                    action="typing",
                    message_thread_id=thread_id or None,
                )
            await asyncio.sleep(self._settings.telegram_typing_interval_seconds)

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

    async def _session_for(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        identity: TelegramIdentity,
    ) -> AgentSession:
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
                TelegramChatSession.telegram_user_id == telegram_user_id,
            )
        )
        if mapping is not None and mapping.user_id == identity.user.id:
            existing = await db.get(AgentSession, mapping.agent_session_id)
            if existing is not None:
                if mapping.api_key_id != identity.api_key_id:
                    mapping.api_key_id = identity.api_key_id
                    mapping.updated_at = datetime.now(UTC)
                    await db.commit()
                return existing

        agent_session = await create_agent_session(
            db,
            user_id=identity.user.id,
            commit=False,
        )
        if mapping is None:
            db.add(
                TelegramChatSession(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    telegram_user_id=telegram_user_id,
                    user_id=identity.user.id,
                    api_key_id=identity.api_key_id,
                    agent_session_id=agent_session.id,
                )
            )
        else:
            mapping.user_id = identity.user.id
            mapping.api_key_id = identity.api_key_id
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
        telegram_user_id: int,
        identity: TelegramIdentity,
    ) -> AgentSession:
        agent_session = await create_agent_session(
            db,
            user_id=identity.user.id,
            commit=False,
        )
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
                TelegramChatSession.telegram_user_id == telegram_user_id,
            )
        )
        if mapping is None:
            db.add(
                TelegramChatSession(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    telegram_user_id=telegram_user_id,
                    user_id=identity.user.id,
                    api_key_id=identity.api_key_id,
                    agent_session_id=agent_session.id,
                )
            )
        else:
            mapping.user_id = identity.user.id
            mapping.api_key_id = identity.api_key_id
            mapping.agent_session_id = agent_session.id
            mapping.updated_at = datetime.now(UTC)
        await db.commit()
        return agent_session


_IDENTITY_FAILURE_REPLIES: dict[IdentityFailure, str] = {
    "login": _LOGIN_REQUIRED_REPLY,
    "revoked": _KEY_REVOKED_REPLY,
    "inactive": _INACTIVE_ACCOUNT_REPLY,
}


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
