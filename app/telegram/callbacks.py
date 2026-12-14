"""Inline callback handling: citation previews and document downloads."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentMessage,
    Document,
    DocumentChunk,
    DocumentWorkspace,
    WorkspaceMembership,
)
from app.infrastructure.storage import ObjectStorage
from app.security.authorization import ROLE_PERMISSIONS
from app.telegram.auth import (
    _CHAT_NOT_ALLOWED_REPLY,
    _IDENTITY_FAILURE_REPLIES,
    AuthMixin,
    TelegramIdentity,
)
from app.telegram.bot import TelegramApiError
from app.telegram.citations import (
    CitationCallback,
    HighlightedPage,
    decode_citation_callback,
    extract_pdf_regions,
    format_citation_excerpt,
    format_citation_excerpt_html,
    render_highlighted_pdf_pages,
)
from app.telegram.helpers import (
    _MAX_PHOTO_BYTES,
    _as_int,
    _as_uuid,
    _int_list,
    _rate_limit_text,
    _read_storage_bytes,
    _str_list,
)
from app.telegram.text import escape_html

logger = logging.getLogger(__name__)

_ROW_MEDIA_TYPES = frozenset(
    {
        "text/csv",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/json",
    }
)
_MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
_MAX_PDF_PREVIEW_BYTES = 100 * 1024 * 1024
_FILE_ID_CACHE_MAX = 512


@dataclass(frozen=True)
class _CallbackTarget:
    """The chat, user and message a callback tap belongs to."""

    callback_query_id: str
    chat_id: int
    thread_id: int
    telegram_user_id: int
    reply_to_message_id: int | None


@dataclass
class _CitationDocument:
    """The stored document and chunk data a citation button resolves to."""

    document_id: UUID | None
    filename: str
    bucket: str
    object_key: str
    media_type: str
    size_bytes: int
    sha256: str
    chunk_text: str = ""
    chunk_provenance: dict[str, Any] | None = None
    page_numbers: list[int] = field(default_factory=list)
    section_path: list[str] = field(default_factory=list)


class CallbackMixin(AuthMixin):
    """Answer inline keyboard taps for citations and original documents."""

    _document_file_ids: dict[tuple[str, str], str]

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
        target = self._callback_target(
            callback_query,
            callback_query_id=callback_query_id,
            sender=sender,
        )
        if target is None:
            await self._answer_callback(callback_query_id)
            return
        if not self._chat_allowed(target.chat_id):
            await self._answer_callback(
                callback_query_id,
                text=_CHAT_NOT_ALLOWED_REPLY,
                show_alert=True,
            )
            return
        if not self._limiter.allow(f"{target.chat_id}:{target.telegram_user_id}"):
            await self._answer_callback(
                callback_query_id,
                text=_rate_limit_text(self._settings.telegram_rate_limit_window_seconds),
                show_alert=True,
            )
            return
        data = callback_query.get("data")
        parsed = decode_citation_callback(data) if isinstance(data, str) else None
        if parsed is None:
            await self._answer_callback(
                callback_query_id,
                text="This citation button is no longer valid.",
                show_alert=True,
            )
            return

        async with self._session_factory() as db:
            identity = await self._resolve_identity(
                db,
                chat_id=target.chat_id,
                thread_id=target.thread_id,
                telegram_user_id=target.telegram_user_id,
            )
            if isinstance(identity, str):
                await self._answer_callback(
                    callback_query_id,
                    text=_IDENTITY_FAILURE_REPLIES[identity],
                    show_alert=True,
                )
                return
            cited = await self._load_citation(
                db,
                identity=identity,
                parsed=parsed,
                callback_query_id=callback_query_id,
            )
            if cited is None:
                return
            if parsed.kind == "cit":
                await self._deliver_citation(target, parsed=parsed, cited=cited)
            else:
                await self._deliver_document(target, cited=cited)

    def _callback_target(
        self,
        callback_query: dict[str, Any],
        *,
        callback_query_id: str,
        sender: dict[str, Any],
    ) -> _CallbackTarget | None:
        cb_message = callback_query.get("message")
        telegram_user_id = _as_int(sender.get("id"))
        chat = cb_message.get("chat") if isinstance(cb_message, dict) else None
        chat_id = _as_int(chat.get("id")) if isinstance(chat, dict) else None
        if telegram_user_id is None or chat_id is None:
            return None
        thread_id = (
            (_as_int(cb_message.get("message_thread_id")) or 0)
            if isinstance(cb_message, dict)
            else 0
        )
        reply_to_message_id = (
            _as_int(cb_message.get("message_id")) if isinstance(cb_message, dict) else None
        )
        return _CallbackTarget(
            callback_query_id=callback_query_id,
            chat_id=chat_id,
            thread_id=thread_id,
            telegram_user_id=telegram_user_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _load_citation(
        self,
        db: AsyncSession,
        *,
        identity: TelegramIdentity,
        parsed: CitationCallback,
        callback_query_id: str,
    ) -> _CitationDocument | None:
        """Resolve a button payload to an authorized, still-present document."""
        agent_message = await db.get(AgentMessage, parsed.message_id)
        source: dict[str, Any] | None = None
        if agent_message is not None:
            source = next(
                (
                    candidate
                    for candidate in agent_message.sources or []
                    if isinstance(candidate, dict) and candidate.get("index") == parsed.source_index
                ),
                None,
            )
        if source is None:
            await self._answer_callback(
                callback_query_id,
                text="That citation could not be found.",
                show_alert=True,
            )
            return None

        document_id = _as_uuid(source.get("document_id"))
        workspace_id = _as_uuid(source.get("workspace_id"))
        if document_id is None or workspace_id is None:
            await self._answer_callback(
                callback_query_id,
                text="That citation could not be found.",
                show_alert=True,
            )
            return None

        authorized = await self._authorize_citation(
            db,
            identity=identity,
            parsed=parsed,
            document_id=document_id,
            workspace_id=workspace_id,
            callback_query_id=callback_query_id,
        )
        if authorized is None:
            return None
        document, document_link = authorized
        return await self._citation_document(
            db,
            document=document,
            document_link=document_link,
            source=source,
            parsed=parsed,
        )

    async def _authorize_citation(
        self,
        db: AsyncSession,
        *,
        identity: TelegramIdentity,
        parsed: CitationCallback,
        document_id: UUID,
        workspace_id: UUID,
        callback_query_id: str,
    ) -> tuple[Document, DocumentWorkspace] | None:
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
            return None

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
            return None
        document, document_link = row
        return document, document_link

    async def _citation_document(
        self,
        db: AsyncSession,
        *,
        document: Document,
        document_link: DocumentWorkspace,
        source: dict[str, Any],
        parsed: CitationCallback,
    ) -> _CitationDocument:
        filename = str(
            source.get("filename")
            or document_link.filename
            or document.original_filename
            or "document"
        )
        cited = _CitationDocument(
            document_id=document.id,
            filename=filename,
            bucket=document.bucket,
            object_key=document.object_key,
            media_type=document.detected_media_type,
            size_bytes=document.size_bytes,
            sha256=document.sha256,
            page_numbers=_int_list(source.get("page_numbers")),
            section_path=_str_list(source.get("section_path")),
        )
        if parsed.kind != "cit":
            return cited
        chunk = await self._citation_chunk(db, document=document, source=source)
        if chunk is not None:
            cited.chunk_text = chunk.text
            cited.chunk_provenance = chunk.provenance
            if chunk.page_numbers:
                cited.page_numbers = list(chunk.page_numbers)
            if chunk.section_path:
                cited.section_path = list(chunk.section_path)
        return cited

    async def _citation_chunk(
        self,
        db: AsyncSession,
        *,
        document: Document,
        source: dict[str, Any],
    ) -> DocumentChunk | None:
        chunk: DocumentChunk | None = None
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
            and document.detected_media_type not in _ROW_MEDIA_TYPES
        ):
            ordinal = source.get("ordinal")
            if isinstance(ordinal, int) and not isinstance(ordinal, bool):
                chunk = await db.scalar(
                    select(DocumentChunk).where(
                        DocumentChunk.document_id == document.id,
                        DocumentChunk.processing_run_id == document.active_processing_run_id,
                        DocumentChunk.ordinal == ordinal,
                    )
                )
        return chunk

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

    async def _deliver_citation(
        self,
        target: _CallbackTarget,
        *,
        parsed: CitationCallback,
        cited: _CitationDocument,
    ) -> None:
        # Clear the Telegram spinner before the slower render/upload.
        await self._answer_callback(target.callback_query_id)
        if await self._send_pdf_preview(target, parsed=parsed, cited=cited):
            return
        await self._send_citation_excerpt(target, parsed=parsed, cited=cited)

    async def _send_pdf_preview(
        self,
        target: _CallbackTarget,
        *,
        parsed: CitationCallback,
        cited: _CitationDocument,
    ) -> bool:
        """Send highlighted PDF pages for a citation; False falls back to text."""
        if (
            cited.media_type != "application/pdf"
            or self._runtime.storage is None
            or cited.size_bytes > _MAX_PDF_PREVIEW_BYTES
        ):
            return False
        pages: Sequence[HighlightedPage] = []
        try:
            pdf_bytes = await asyncio.to_thread(
                _read_storage_bytes,
                self._runtime.storage,
                cited.bucket,
                cited.object_key,
                _MAX_PDF_PREVIEW_BYTES,
            )
            regions_by_page = extract_pdf_regions(cited.chunk_provenance)
            pages = await asyncio.to_thread(
                render_highlighted_pdf_pages,
                pdf_bytes,
                page_numbers=cited.page_numbers,
                regions_by_page=regions_by_page,
                max_png_bytes=_MAX_PHOTO_BYTES,
            )
        except Exception:
            logger.warning(
                "Could not render a cited PDF page preview",
                extra={"chat_id": target.chat_id, "document_id": str(cited.document_id)},
                exc_info=True,
            )
        sent_any = False
        for page in pages:
            caption = escape_html(
                f"[{parsed.source_index}] {cited.filename} · p. {page.page_number}"
            )
            try:
                await self._bot.send_photo(
                    chat_id=target.chat_id,
                    photo=page.png,
                    caption=caption,
                    message_thread_id=target.thread_id or None,
                    parse_mode="html",
                    reply_to_message_id=target.reply_to_message_id,
                )
                sent_any = True
            except TelegramApiError:
                logger.warning(
                    "Could not send a cited PDF page photo; falling back to excerpt",
                    extra={"chat_id": target.chat_id, "document_id": str(cited.document_id)},
                )
        return sent_any

    async def _send_citation_excerpt(
        self,
        target: _CallbackTarget,
        *,
        parsed: CitationCallback,
        cited: _CitationDocument,
    ) -> None:
        plain_excerpt = format_citation_excerpt(
            index=parsed.source_index,
            filename=cited.filename,
            text=cited.chunk_text,
            page_numbers=cited.page_numbers,
            section_path=cited.section_path,
        )
        html_excerpt = format_citation_excerpt_html(
            index=parsed.source_index,
            filename=cited.filename,
            text=cited.chunk_text,
            page_numbers=cited.page_numbers,
            section_path=cited.section_path,
        )
        try:
            await self._bot.send_message(
                chat_id=target.chat_id,
                text=html_excerpt,
                message_thread_id=target.thread_id or None,
                parse_mode="html",
                reply_to_message_id=target.reply_to_message_id,
            )
        except TelegramApiError:
            await self._bot.send_message(
                chat_id=target.chat_id,
                text=plain_excerpt,
                message_thread_id=target.thread_id or None,
            )

    async def _deliver_document(
        self,
        target: _CallbackTarget,
        *,
        cited: _CitationDocument,
    ) -> None:
        if cited.size_bytes > _MAX_DOCUMENT_BYTES:
            await self._answer_callback(
                target.callback_query_id,
                text=(
                    "This file exceeds Telegram's 50 MB upload limit. "
                    "Download it from the Retriv web UI."
                ),
                show_alert=True,
            )
            return
        storage = self._runtime.storage
        if storage is None:
            await self._answer_callback(
                target.callback_query_id,
                text="File storage is not available right now.",
                show_alert=True,
            )
            return
        await self._answer_callback(target.callback_query_id, text="Sending file…")

        cache_key = (cited.sha256, cited.filename)
        if await self._send_cached_document(target, cited=cited, cache_key=cache_key):
            return
        file_bytes = await self._read_cited_document(target, cited=cited, storage=storage)
        if file_bytes is None:
            return
        returned_file_id = await self._upload_cited_document(
            target,
            cited=cited,
            file_bytes=file_bytes,
        )
        if returned_file_id:
            self._remember_file_id(cache_key, returned_file_id)

    async def _send_cached_document(
        self,
        target: _CallbackTarget,
        *,
        cited: _CitationDocument,
        cache_key: tuple[str, str],
    ) -> bool:
        cached_file_id = self._document_file_ids.get(cache_key)
        if cached_file_id is None:
            return False
        try:
            await self._bot.send_document(
                chat_id=target.chat_id,
                document=cached_file_id,
                filename=cited.filename,
                content_type=cited.media_type,
                caption=escape_html(cited.filename),
                message_thread_id=target.thread_id or None,
                parse_mode="html",
                reply_to_message_id=target.reply_to_message_id,
            )
        except TelegramApiError:
            # Telegram can expire or reject a reused file id; drop it and
            # fall through to a fresh byte upload.
            self._document_file_ids.pop(cache_key, None)
            return False
        return True

    async def _read_cited_document(
        self,
        target: _CallbackTarget,
        *,
        cited: _CitationDocument,
        storage: ObjectStorage,
    ) -> bytes | None:
        try:
            return await asyncio.to_thread(
                _read_storage_bytes,
                storage,
                cited.bucket,
                cited.object_key,
                _MAX_DOCUMENT_BYTES,
            )
        except Exception:
            logger.warning(
                "Could not read a cited document for Telegram",
                extra={"chat_id": target.chat_id, "document_id": str(cited.document_id)},
                exc_info=True,
            )
            await self._reply(
                chat_id=target.chat_id,
                thread_id=target.thread_id,
                text="The file could not be loaded right now. Please try again later.",
                reply_to_message_id=target.reply_to_message_id,
            )
            return None

    async def _upload_cited_document(
        self,
        target: _CallbackTarget,
        *,
        cited: _CitationDocument,
        file_bytes: bytes,
    ) -> str | None:
        try:
            return await self._bot.send_document(
                chat_id=target.chat_id,
                document=file_bytes,
                filename=cited.filename,
                content_type=cited.media_type,
                caption=escape_html(cited.filename),
                message_thread_id=target.thread_id or None,
                parse_mode="html",
                reply_to_message_id=target.reply_to_message_id,
            )
        except TelegramApiError:
            logger.warning(
                "Could not upload a cited document to Telegram",
                extra={"chat_id": target.chat_id, "document_id": str(cited.document_id)},
            )
            await self._reply(
                chat_id=target.chat_id,
                thread_id=target.thread_id,
                text=(
                    "Telegram could not accept that file right now. "
                    "Download it from the Retriv web UI."
                ),
                reply_to_message_id=target.reply_to_message_id,
            )
            return None

    def _remember_file_id(self, cache_key: tuple[str, str], file_id: str) -> None:
        if len(self._document_file_ids) >= _FILE_ID_CACHE_MAX:
            self._document_file_ids.pop(next(iter(self._document_file_ids)), None)
        self._document_file_ids[cache_key] = file_id
