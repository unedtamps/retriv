from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import opentelemetry.instrumentation.botocore as botocore_instrumentation
import opentelemetry.instrumentation.httpx as httpx_instrumentation
import pymupdf
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model_settings import AgentModelConfig
from app.agents.sessions import create_agent_session
from app.core.config import Settings
from app.db.models import (
    JOB_EXTRACT,
    AgentMessage,
    AgentModelSetting,
    AgentSession,
    Document,
    DocumentChunk,
    DocumentWorkspace,
    ProcessingRun,
    TelegramChatSession,
    TelegramProcessedUpdate,
    User,
)
from app.mcp.runtime import McpRuntime
from app.observability import tracing as tracing_module
from app.observability.tracing import (
    _redact_telegram_url,
    _redact_telegram_url_async,
    configure_tracing,
    shutdown_tracing,
)
from app.security.api_keys import mint_api_key, revoke_api_key
from app.telegram.bot import TelegramApiError, TelegramBot
from app.telegram.citations import encode_citation_callback
from app.telegram.poller import TelegramPoller
from app.telegram.redaction import redact_telegram_bot_url
from app.telegram.service import (
    ChatRateLimiter,
    TelegramAgentService,
)
from app.telegram.text import (
    format_sources_footer,
    render_telegram_html,
    split_message,
    utf16_units,
)
from tests.conftest import InMemoryObjectStorage, SeededEntities

TELEGRAM_USER_ID = 12345
CHAT_ID = 555
PROCESSING_REPLY = "Only text messages are supported"


async def _seed_model_config(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as db:
        if await db.get(AgentModelSetting, 1) is None:
            db.add(
                AgentModelSetting(
                    id=1,
                    provider="custom",
                    base_url="https://models.example/v1",
                    api_key="test-key",
                    model="test-model",
                )
            )
            await db.commit()


async def _mint_telegram_key(
    db_session_factory: async_sessionmaker[AsyncSession],
    user_id: UUID,
) -> tuple[UUID, str, str]:
    async with db_session_factory() as db:
        minted = await mint_api_key(db, user_id=user_id, name="telegram-test")
        key_id = minted.record.id
        prefix = minted.record.key_prefix
        await db.commit()
    return key_id, prefix, minted.plaintext


async def _revoke_telegram_key(
    db_session_factory: async_sessionmaker[AsyncSession],
    *,
    key_id: UUID,
    user_id: UUID,
) -> None:
    async with db_session_factory() as db:
        assert await revoke_api_key(db, key_id=key_id, user_id=user_id)
        await db.commit()


def _telegram_settings(settings: Settings, **updates: Any) -> Settings:
    values: dict[str, Any] = {
        "telegram_typing_interval_seconds": 0.01,
    }
    values.update(updates)
    return settings.model_copy(update=values)


async def _authorize(
    db_session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: UUID,
    telegram_user_id: int = TELEGRAM_USER_ID,
    chat_id: int = CHAT_ID,
    thread_id: int = 0,
) -> UUID:
    """Seed the binding a private-chat ``/login`` would have created."""
    async with db_session_factory() as db:
        minted = await mint_api_key(db, user_id=user_id, name="telegram-auth")
        agent_session = await create_agent_session(db, user_id=user_id, commit=False)
        db.add(
            TelegramChatSession(
                chat_id=chat_id,
                message_thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                user_id=user_id,
                api_key_id=minted.record.id,
                agent_session_id=agent_session.id,
            )
        )
        await db.commit()
        return minted.record.id


class RecordingBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.deletions: list[dict[str, Any]] = []
        self.photos: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.callbacks: list[dict[str, Any]] = []

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        self.messages.append(
            {
                "chat_id": chat_id,
                "text": text,
                "thread_id": message_thread_id,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
                "reply_to_message_id": reply_to_message_id,
            }
        )

    async def send_chat_action(
        self,
        *,
        chat_id: int,
        action: str = "typing",
        message_thread_id: int | None = None,
    ) -> None:
        self.actions.append({"chat_id": chat_id, "action": action, "thread_id": message_thread_id})

    async def send_photo(
        self,
        *,
        chat_id: int,
        photo: bytes,
        caption: str | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        self.photos.append(
            {
                "chat_id": chat_id,
                "photo": photo,
                "caption": caption,
                "thread_id": message_thread_id,
                "parse_mode": parse_mode,
                "reply_to_message_id": reply_to_message_id,
            }
        )

    async def send_document(
        self,
        *,
        chat_id: int,
        document: bytes | str,
        filename: str = "document",
        content_type: str = "application/octet-stream",
        caption: str | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> str | None:
        self.documents.append(
            {
                "chat_id": chat_id,
                "document": document,
                "filename": filename,
                "content_type": content_type,
                "caption": caption,
                "thread_id": message_thread_id,
                "parse_mode": parse_mode,
                "reply_to_message_id": reply_to_message_id,
            }
        )
        if isinstance(document, bytes):
            return f"file-id-{len(self.documents)}"
        return None

    async def answer_callback_query(
        self,
        *,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        self.callbacks.append(
            {
                "callback_query_id": callback_query_id,
                "text": text,
                "show_alert": show_alert,
            }
        )

    async def delete_message(self, *, chat_id: int, message_id: int) -> None:
        self.deletions.append({"chat_id": chat_id, "message_id": message_id})


class FakeRunManager:
    def __init__(self, events: list[dict[str, Any]] | None = None) -> None:
        self.started: list[dict[str, Any]] = []
        self.cancelled: list[UUID] = []
        self.events = events or []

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
    ) -> tuple[Any, Any]:
        del db, runtime, settings, config
        run_id = uuid4()
        self.started.append(
            {
                "session_id": session_id,
                "user_id": current_user.id,
                "message": message,
                "run_id": run_id,
            }
        )
        return object(), SimpleRun(run_id)

    async def stream_events(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        after_seq: int = 0,
    ) -> AsyncIterator[bytes]:
        del run_id, user_id, after_seq
        await _yield_to_typing()
        for event in self.events:
            yield f"data: {json.dumps(event)}\n\n".encode()

    async def cancel_run(
        self,
        db: AsyncSession,
        *,
        run_id: UUID,
        user_id: UUID,
    ) -> Any:
        del db, user_id
        self.cancelled.append(run_id)
        return SimpleRun(run_id)


class SimpleRun:
    def __init__(self, run_id: UUID) -> None:
        self.id = run_id


async def _yield_to_typing() -> None:
    await asyncio.sleep(0)


def _service(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    bot: RecordingBot,
    manager: FakeRunManager,
    *,
    runtime: McpRuntime | None = None,
    **settings_updates: Any,
) -> TelegramAgentService:
    return TelegramAgentService(
        session_factory=db_session_factory,
        bot=bot,
        run_manager=manager,
        settings=_telegram_settings(settings, **settings_updates),
        runtime=runtime if runtime is not None else cast(McpRuntime, None),
    )


def _message_update(
    *,
    update_id: int,
    text: str | None = "How did revenue change?",
    chat_id: int = CHAT_ID,
    telegram_user_id: int = TELEGRAM_USER_ID,
    thread_id: int | None = None,
    is_bot: bool = False,
    chat_type: str = "private",
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": update_id,
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": telegram_user_id, "is_bot": is_bot},
    }
    if text is not None:
        message["text"] = text
    else:
        message["photo"] = [{"file_id": "photo"}]
    if thread_id is not None:
        message["message_thread_id"] = thread_id
    return {"update_id": update_id, "message": message}


def _final(content: str) -> dict[str, Any]:
    return {"type": "final", "content": content, "sources": [], "visuals": []}


def _cited_final(
    content: str,
    *,
    message_id: UUID,
    sources: list[dict[str, Any]],
    visuals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "type": "final",
        "content": content,
        "message_id": str(message_id),
        "sources": sources,
        "visuals": visuals or [],
    }


def _callback_update(
    *,
    update_id: int,
    data: str,
    chat_id: int = CHAT_ID,
    telegram_user_id: int = TELEGRAM_USER_ID,
    chat_type: str = "private",
    thread_id: int | None = None,
    message_id: int = 900,
    is_bot: bool = False,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": message_id,
        "chat": {"id": chat_id, "type": chat_type},
    }
    if thread_id is not None:
        message["message_thread_id"] = thread_id
    callback: dict[str, Any] = {
        "id": f"cb-{update_id}",
        "from": {"id": telegram_user_id, "is_bot": is_bot},
        "message": message,
        "data": data,
    }
    return {"update_id": update_id, "callback_query": callback}


def _make_pdf(page_count: int = 1) -> bytes:
    document = pymupdf.open()
    for page_number in range(1, page_count + 1):
        page = document.new_page(width=400, height=500)
        page.insert_text((72, 72), f"Page {page_number} heading", fontsize=20)
        page.insert_text(
            (72, 120),
            "The quick brown fox jumps over the lazy dog. " * 8,
            fontsize=12,
        )
    data = document.tobytes()
    document.close()
    return data


class CountingStorage(InMemoryObjectStorage):
    """An in-memory store that also records how often an object is opened."""

    def __init__(self) -> None:
        super().__init__()
        self.opened: list[tuple[str, str]] = []

    def open_object(self, *, bucket: str, key: str) -> Any:
        self.opened.append((bucket, key))
        return super().open_object(bucket=bucket, key=key)


def _runtime_with(storage: InMemoryObjectStorage) -> McpRuntime:
    return cast(McpRuntime, SimpleNamespace(storage=storage))


async def _seed_cited_document(
    db_session_factory: async_sessionmaker[AsyncSession],
    storage: InMemoryObjectStorage,
    *,
    workspace_id: UUID,
    user_id: UUID,
    filename: str = "annual.pdf",
    media_type: str = "application/pdf",
    file_bytes: bytes = b"stored",
    size_bytes: int | None = None,
    chunk_text: str = "Revenue grew 12%.",
    provenance: dict[str, Any] | None = None,
    page_numbers: list[int] | None = None,
    section_path: list[str] | None = None,
    ordinal: int = 1,
    message_id: UUID | None = None,
) -> dict[str, Any]:
    """Seed a cited assistant message, a linked document and its chunk."""
    message_id = message_id or uuid4()
    document_id = uuid4()
    chunk_id = uuid4()
    processing_run_id = uuid4()
    object_key = f"raw-documents/{workspace_id}/{uuid4()}"
    source = {
        "index": 1,
        "chunk_id": str(chunk_id),
        "document_id": str(document_id),
        "workspace_id": str(workspace_id),
        "filename": filename,
        "ordinal": ordinal,
        "section_path": list(section_path or []),
        "page_numbers": list(page_numbers or []),
    }
    async with db_session_factory() as db:
        document = Document(
            id=document_id,
            origin_workspace_id=workspace_id,
            original_filename=filename,
            detected_media_type=media_type,
            size_bytes=size_bytes if size_bytes is not None else len(file_bytes),
            sha256=uuid4().hex * 2,
            bucket="raw-documents",
            object_key=object_key,
            created_by_user_id=user_id,
        )
        db.add(document)
        await db.flush()
        run = ProcessingRun(
            id=processing_run_id,
            document_id=document_id,
            origin_workspace_id=workspace_id,
            job_kind=JOB_EXTRACT,
            pipeline_version="2026.1",
            status="ready",
        )
        db.add(run)
        await db.flush()
        document.active_processing_run_id = processing_run_id
        db.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=document_id,
                filename=filename,
                created_by_user_id=user_id,
            )
        )
        db.add(
            DocumentChunk(
                id=chunk_id,
                origin_workspace_id=workspace_id,
                document_id=document_id,
                processing_run_id=processing_run_id,
                ordinal=ordinal,
                text=chunk_text,
                token_count=len(chunk_text.split()),
                section_path=list(section_path or []),
                section_key="",
                page_numbers=list(page_numbers or []),
                provenance=provenance or {},
                content_hash=uuid4().hex * 2,
            )
        )
        agent_session = await create_agent_session(db, user_id=user_id, commit=False)
        db.add(
            AgentMessage(
                id=message_id,
                session_id=agent_session.id,
                seq=1,
                role="assistant",
                content="cited answer",
                sources=[source],
            )
        )
        await db.commit()
    storage.objects[("raw-documents", object_key)] = file_bytes
    return {
        "message_id": message_id,
        "document_id": document_id,
        "source": source,
        "object_key": object_key,
    }


def test_split_message_keeps_text_and_respects_utf16_limit() -> None:
    assert split_message("short answer") == ["short answer"]

    long_text = "a sentence with spaces. " * 500
    parts = split_message(long_text, limit=100)

    assert len(parts) > 1
    assert all(utf16_units(part) <= 100 for part in parts)
    assert "".join(parts) == long_text


def test_split_message_counts_utf16_units_and_balances_code_fences() -> None:
    emoji = "😀" * 5_000
    emoji_parts = split_message(emoji)

    assert all(utf16_units(part) <= 4096 for part in emoji_parts)
    assert "".join(emoji_parts) == emoji

    fenced = "intro\n```python\n" + "\n".join(f"value = {i}" for i in range(500)) + "\n```\noutro"
    parts = split_message(fenced, limit=200)

    assert all(utf16_units(part) <= 200 for part in parts)
    assert all(part.count("```") % 2 == 0 for part in parts[:-1])
    assert parts[0].rstrip().endswith("```")
    assert parts[-1].strip().endswith("outro")


def test_render_telegram_html_converts_the_supported_subset() -> None:
    rendered = render_telegram_html(
        "## Heading\n"
        "**bold** and *italic* and ~~gone~~ and `a < b`\n"
        "[docs](https://example.com/a_b)\n"
        "> quoted\n"
        "- item\n"
        "```python\nprint('<hi>')\n```"
    )

    assert "<b>Heading</b>" in rendered
    assert "<b>bold</b>" in rendered
    assert "<i>italic</i>" in rendered
    assert "<s>gone</s>" in rendered
    assert "<code>a &lt; b</code>" in rendered
    assert '<a href="https://example.com/a_b">docs</a>' in rendered
    assert "<blockquote>quoted</blockquote>" in rendered
    assert "• item" in rendered
    assert "<pre><code class=\"language-python\">print('&lt;hi&gt;')</code></pre>" in rendered


def test_render_telegram_html_leaves_unsupported_and_unmatched_markup_literal() -> None:
    assert render_telegram_html("plain & <text>") == "plain &amp; &lt;text&gt;"
    assert render_telegram_html("2 * 3 * 4") == "2 * 3 * 4"
    assert render_telegram_html("a `unclosed") == "a `unclosed"
    assert render_telegram_html("```\nunclosed fence") == "<pre>unclosed fence</pre>"


def test_format_sources_footer_compresses_pages_and_skips_invalid_entries() -> None:
    footer = format_sources_footer(
        [
            {
                "index": 1,
                "filename": "annual.pdf",
                "page_numbers": [3, 4, 5, 7],
                "section_path": ["Financials", "Revenue"],
            },
            {"index": 2, "filename": "policy.docx"},
            {"index": "bad", "filename": "ignored.pdf"},
        ]
    )

    assert footer == (
        "Sources:\n[1] annual.pdf · p. 3-5, 7 · Financials > Revenue\n[2] policy.docx"
    )
    assert format_sources_footer([]) == ""


def test_telegram_bot_settings_need_only_a_token() -> None:
    configured = Settings(
        environment="test",
        telegram_bot_token=SecretStr("123456789:test-token"),
    )

    assert configured.telegram_bot_token is not None
    assert configured.telegram_allowed_chat_ids == []


def test_chat_rate_limiter_is_a_sliding_window() -> None:
    now = [0.0]

    def clock() -> float:
        return now[0]

    limiter = ChatRateLimiter(max_messages=2, window_seconds=10, clock=clock)

    assert limiter.allow("chat") is True
    assert limiter.allow("chat") is True
    assert limiter.allow("chat") is False
    now[0] = 11.0
    assert limiter.allow("chat") is True


async def test_messages_map_to_one_agent_session_per_chat_and_thread(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    authorized_key_id = await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))
    await service.handle_update(_message_update(update_id=2))
    await service.handle_update(_message_update(update_id=3, thread_id=77))

    assert len(manager.started) == 3
    assert manager.started[0]["session_id"] == manager.started[1]["session_id"]
    assert manager.started[0]["session_id"] != manager.started[2]["session_id"]
    assert manager.started[0]["user_id"] == entities.user.id

    async with db_session_factory() as db:
        sessions = list((await db.scalars(select(AgentSession))).all())
        mappings = list((await db.scalars(select(TelegramChatSession))).all())
        assert len(sessions) == 2
        assert len(mappings) == 2
        assert {mapping.message_thread_id for mapping in mappings} == {0, 77}
        assert {mapping.telegram_user_id for mapping in mappings} == {TELEGRAM_USER_ID}
        assert {mapping.api_key_id for mapping in mappings} == {authorized_key_id}


async def test_new_command_rotates_the_session_and_keeps_the_old_one(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1, text="first"))
    first_session = manager.started[0]["session_id"]
    await service.handle_update(_message_update(update_id=2, text="/new"))
    assert any(message["text"].startswith("Started a new conversation") for message in bot.messages)
    await service.handle_update(_message_update(update_id=3, text="second"))

    assert manager.started[1]["session_id"] != first_session

    async with db_session_factory() as db:
        sessions = list((await db.scalars(select(AgentSession))).all())
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == CHAT_ID,
                TelegramChatSession.telegram_user_id == TELEGRAM_USER_ID,
            )
        )
        assert len(sessions) == 2
        assert mapping is not None
        assert mapping.agent_session_id == manager.started[1]["session_id"]


async def test_unauthorized_and_non_text_messages_do_not_start_runs(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1, telegram_user_id=999999))
    assert manager.started == []
    assert "/login" in bot.messages[-1]["text"]

    await _authorize(db_session_factory, user_id=entities.user.id)
    await service.handle_update(_message_update(update_id=2, text=None))
    assert manager.started == []
    assert PROCESSING_REPLY in bot.messages[-1]["text"]


async def test_rate_limit_rejection_does_not_start_a_run(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        manager,
        telegram_rate_limit_messages=1,
    )

    await service.handle_update(_message_update(update_id=1, text="first"))
    await service.handle_update(_message_update(update_id=2, text="second"))

    assert len(manager.started) == 1
    assert "Too many messages" in bot.messages[-1]["text"]


async def test_duplicate_update_is_ignored(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)
    update = _message_update(update_id=41)

    await service.handle_update(update)
    await service.handle_update(update)

    assert len(manager.started) == 1
    assert len(bot.messages) == 1
    assert await service.next_update_offset() == 42

    async with db_session_factory() as db:
        assert await db.get(TelegramProcessedUpdate, 41) is not None


async def test_long_final_answer_is_split_and_typing_is_sent(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    answer = "A full answer. " * 800
    manager = FakeRunManager([_final(answer)])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert len(bot.messages) > 1
    assert "".join(message["text"] for message in bot.messages) == answer
    assert all(utf16_units(message["text"]) <= 4096 for message in bot.messages)
    assert all(message["parse_mode"] == "html" for message in bot.messages)
    assert bot.actions
    assert bot.actions[0]["action"] == "typing"


async def test_error_event_is_surfaced_to_the_chat(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    manager = FakeRunManager([{"type": "error", "message": "model exploded"}])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert len(manager.started) == 1
    assert "The agent run failed: model exploded" in bot.messages[-1]["text"]


async def test_final_visual_is_sent_as_a_photo_and_sources_are_appended(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    visual = {
        "kind": "bar",
        "title": "Revenue by quarter",
        "labels": ["Q1"],
        "series": [{"name": "2026", "values": [10]}],
    }
    sources = [
        {
            "index": 1,
            "document_id": str(uuid4()),
            "workspace_id": str(uuid4()),
            "filename": "annual-report.pdf",
            "ordinal": 12,
            "section_path": ["Financials", "Revenue"],
            "page_numbers": [3, 4, 5, 7],
        }
    ]
    manager = FakeRunManager(
        [
            {
                "type": "final",
                "content": "Revenue grew [1].",
                "sources": sources,
                "visuals": [visual],
            }
        ]
    )
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert "Sources:" in bot.messages[0]["text"]
    assert "[1] annual-report.pdf · p. 3-5, 7 · Financials &gt; Revenue" in bot.messages[0]["text"]
    assert len(bot.photos) == 1
    assert bot.photos[0]["photo"].startswith(b"\x89PNG\r\n\x1a\n")
    assert bot.photos[0]["caption"] == "Revenue by quarter"
    assert bot.photos[0]["parse_mode"] == "html"


async def test_reply_falls_back_to_plain_text_when_html_is_rejected(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)

    class HtmlStrictBot(RecordingBot):
        async def send_message(
            self,
            *,
            chat_id: int,
            text: str,
            message_thread_id: int | None = None,
            parse_mode: str | None = None,
            reply_markup: dict[str, Any] | None = None,
            reply_to_message_id: int | None = None,
        ) -> None:
            if parse_mode == "html":
                raise TelegramApiError("can't parse entities")
            await super().send_message(
                chat_id=chat_id,
                text=text,
                message_thread_id=message_thread_id,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
            )

    bot = HtmlStrictBot()
    manager = FakeRunManager([_final("**answer**")])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert len(manager.started) == 1
    assert bot.messages[-1]["text"] == "**answer**"
    assert bot.messages[-1]["parse_mode"] is None


async def test_failed_handling_is_not_marked_processed_and_can_retry(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)

    class FlakyBot(RecordingBot):
        def __init__(self) -> None:
            super().__init__()
            # Two attempts per reply: the HTML send and the plain fallback.
            self.failures = 2

        async def send_message(
            self,
            *,
            chat_id: int,
            text: str,
            message_thread_id: int | None = None,
            parse_mode: str | None = None,
            reply_markup: dict[str, Any] | None = None,
            reply_to_message_id: int | None = None,
        ) -> None:
            if self.failures:
                self.failures -= 1
                raise TelegramApiError("temporary send failure")
            await super().send_message(
                chat_id=chat_id,
                text=text,
                message_thread_id=message_thread_id,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
            )

    bot = FlakyBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)
    update = _message_update(update_id=51, text="/help")

    await service.handle_update(update)

    async with db_session_factory() as db:
        assert await db.get(TelegramProcessedUpdate, 51) is None

    await service.handle_update(update)

    async with db_session_factory() as db:
        assert await db.get(TelegramProcessedUpdate, 51) is not None
    assert any(
        "/login" in message["text"] and "api-key" in message["text"] for message in bot.messages
    )


async def test_login_accepts_a_valid_private_key_and_deletes_the_message(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    key_id, prefix, key = await _mint_telegram_key(
        db_session_factory,
        entities.second_user.id,
    )
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)
    login_chat = 9001
    login_user = 777

    await service.handle_update(
        _message_update(
            update_id=1,
            text=f"/login {key}",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )

    assert bot.deletions == [{"chat_id": login_chat, "message_id": 1}]
    assert len(bot.messages) == 1
    assert key not in bot.messages[0]["text"]
    assert entities.second_user.username in bot.messages[0]["text"]
    assert prefix in bot.messages[0]["text"]
    assert manager.started == []

    async with db_session_factory() as db:
        mapping = await db.scalar(
            select(TelegramChatSession).where(TelegramChatSession.telegram_user_id == login_user)
        )
        assert mapping is not None
        assert mapping.user_id == entities.second_user.id
        assert mapping.api_key_id == key_id
        session = await db.get(AgentSession, mapping.agent_session_id)
        assert session is not None
        assert session.user_id == entities.second_user.id

    await service.handle_update(
        _message_update(
            update_id=2,
            text="hello",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )

    assert len(manager.started) == 1
    assert manager.started[0]["user_id"] == entities.second_user.id


async def test_login_refuses_invalid_keys_and_rate_limits_attempts(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        manager,
        telegram_login_rate_limit_attempts=1,
    )
    invalid_key = "rk_" + "a" * 43

    await service.handle_update(
        _message_update(
            update_id=1,
            text=f"/login {invalid_key}",
            telegram_user_id=888,
        )
    )
    assert "not valid" in bot.messages[-1]["text"]
    assert invalid_key not in bot.messages[-1]["text"]

    await service.handle_update(
        _message_update(
            update_id=2,
            text=f"/login {invalid_key}",
            telegram_user_id=888,
        )
    )
    assert "Too many login attempts" in bot.messages[-1]["text"]
    assert invalid_key not in bot.messages[-1]["text"]

    async with db_session_factory() as db:
        assert (
            await db.scalar(
                select(TelegramChatSession).where(TelegramChatSession.telegram_user_id == 888)
            )
            is None
        )
    assert manager.started == []


async def test_revoked_key_on_a_later_message_drops_the_mapping(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    key_id, _, key = await _mint_telegram_key(db_session_factory, entities.second_user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)
    login_chat = 9002
    login_user = 778

    await service.handle_update(
        _message_update(
            update_id=1,
            text=f"/login {key}",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )
    await _revoke_telegram_key(
        db_session_factory,
        key_id=key_id,
        user_id=entities.second_user.id,
    )

    await service.handle_update(
        _message_update(
            update_id=2,
            text="still there?",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )

    assert manager.started == []
    assert "no longer valid" in bot.messages[-1]["text"]
    async with db_session_factory() as db:
        assert (
            await db.scalar(
                select(TelegramChatSession).where(
                    TelegramChatSession.telegram_user_id == login_user
                )
            )
            is None
        )


async def test_login_in_a_group_is_refused_without_using_the_key(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    _, _, key = await _mint_telegram_key(db_session_factory, entities.second_user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)
    group_chat = 7001
    group_user = 779

    await service.handle_update(
        _message_update(
            update_id=1,
            text=f"/login {key}",
            chat_id=group_chat,
            telegram_user_id=group_user,
            chat_type="group",
        )
    )

    assert "private chat" in bot.messages[-1]["text"]
    assert key not in bot.messages[-1]["text"]
    assert bot.deletions == []
    async with db_session_factory() as db:
        assert (
            await db.scalar(
                select(TelegramChatSession).where(
                    TelegramChatSession.telegram_user_id == group_user
                )
            )
            is None
        )
    assert manager.started == []

    await service.handle_update(
        _message_update(
            update_id=2,
            text="hello",
            chat_id=group_chat,
            telegram_user_id=group_user,
            chat_type="supergroup",
        )
    )
    assert manager.started == []
    assert "/login" in bot.messages[-1]["text"]


async def test_logout_clears_the_mapping_and_requires_login_again(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    _, _, key = await _mint_telegram_key(db_session_factory, entities.second_user.id)
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)
    login_chat = 9003
    login_user = 780

    await service.handle_update(
        _message_update(
            update_id=1,
            text=f"/login {key}",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )
    await service.handle_update(
        _message_update(
            update_id=2,
            text="/logout",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )
    assert "Logged out" in bot.messages[-1]["text"]

    await service.handle_update(
        _message_update(
            update_id=3,
            text="hello again",
            chat_id=login_chat,
            telegram_user_id=login_user,
        )
    )

    assert manager.started == []
    assert "/login" in bot.messages[-1]["text"]
    async with db_session_factory() as db:
        assert (
            await db.scalar(
                select(TelegramChatSession).where(
                    TelegramChatSession.telegram_user_id == login_user
                )
            )
            is None
        )


async def test_two_users_in_one_group_get_separate_sessions(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    second_key_id, _, second_key = await _mint_telegram_key(
        db_session_factory,
        entities.second_user.id,
    )
    admin_key_id, _, admin_key = await _mint_telegram_key(
        db_session_factory,
        entities.admin_user.id,
    )
    bot = RecordingBot()
    manager = FakeRunManager([_final("answer")])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(
        _message_update(
            update_id=1,
            text=f"/login {second_key}",
            chat_id=9101,
            telegram_user_id=901,
        )
    )
    await service.handle_update(
        _message_update(
            update_id=2,
            text=f"/login {admin_key}",
            chat_id=9102,
            telegram_user_id=902,
        )
    )

    group_chat = 9200
    await service.handle_update(
        _message_update(
            update_id=3,
            text="question one",
            chat_id=group_chat,
            telegram_user_id=901,
            thread_id=5,
            chat_type="group",
        )
    )
    await service.handle_update(
        _message_update(
            update_id=4,
            text="question two",
            chat_id=group_chat,
            telegram_user_id=902,
            thread_id=5,
            chat_type="group",
        )
    )

    assert len(manager.started) == 2
    assert manager.started[0]["session_id"] != manager.started[1]["session_id"]
    assert {manager.started[0]["user_id"], manager.started[1]["user_id"]} == {
        entities.second_user.id,
        entities.admin_user.id,
    }
    async with db_session_factory() as db:
        mappings = list(
            (
                await db.scalars(
                    select(TelegramChatSession).where(TelegramChatSession.chat_id == group_chat)
                )
            ).all()
        )
        assert len(mappings) == 2
        assert {mapping.telegram_user_id for mapping in mappings} == {901, 902}
        assert {mapping.api_key_id for mapping in mappings} == {
            second_key_id,
            admin_key_id,
        }
        assert len({mapping.agent_session_id for mapping in mappings}) == 2


def _mock_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[TelegramBot, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    bot = TelegramBot(
        "super-secret-token",
        base_url="https://telegram.test",
        transport=httpx.MockTransport(recording_handler),
    )
    return bot, requests


async def test_telegram_bot_calls_the_bot_api_over_mock_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 1}]})
        return httpx.Response(200, json={"ok": True, "result": True})

    bot, requests = _mock_client(handler)
    try:
        updates = await bot.get_updates(offset=0, poll_timeout=1)
        await bot.send_message(chat_id=CHAT_ID, text="hello")
        await bot.send_chat_action(chat_id=CHAT_ID)
        await bot.delete_message(chat_id=CHAT_ID, message_id=99)
    finally:
        await bot.aclose()

    assert updates == [{"update_id": 1}]
    assert len(requests) == 4
    assert all("super-secret-token" in str(request.url) for request in requests)
    assert requests[1].content is not None
    assert json.loads(requests[1].content)["text"] == "hello"
    assert requests[3].content is not None
    assert json.loads(requests[3].content) == {"chat_id": CHAT_ID, "message_id": 99}
    assert requests[3].url.path.endswith("/deleteMessage")


async def test_telegram_bot_errors_do_not_leak_the_token() -> None:
    def failing(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            500,
            json={"ok": False, "description": "internal Telegram failure"},
        )

    bot, _ = _mock_client(failing)
    try:
        with pytest.raises(TelegramApiError) as exc_info:
            await bot.send_message(chat_id=CHAT_ID, text="hello")
    finally:
        await bot.aclose()

    message = str(exc_info.value)
    assert "super-secret-token" not in message
    assert "internal Telegram failure" in message


def test_redact_telegram_bot_url_only_touches_bot_paths() -> None:
    assert (
        redact_telegram_bot_url("https://api.telegram.org/botsuper-secret-token/sendMessage")
        == "https://api.telegram.org/bot<redacted>/sendMessage"
    )
    assert redact_telegram_bot_url("https://example.test/health") == "https://example.test/health"


async def test_bot_request_logs_redact_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"ok": True, "result": True})

    caplog.set_level(logging.INFO, logger="httpx")
    bot, _ = _mock_client(handler)
    try:
        await bot.send_message(chat_id=CHAT_ID, text="hello")
    finally:
        await bot.aclose()

    assert "super-secret-token" not in caplog.text
    assert "/bot<redacted>/sendMessage" in caplog.text


async def test_poller_advances_the_offset_with_mocked_http() -> None:
    handled: list[int] = []
    offsets: list[int] = []
    handled_event = asyncio.Event()

    class FakeService:
        async def next_update_offset(self) -> int:
            return 0

        async def prune_processed_updates(self) -> None:
            return None

        async def handle_update(self, update: dict[str, Any]) -> None:
            handled.append(int(update["update_id"]))
            handled_event.set()

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        offsets.append(int(payload["offset"]))
        if payload["offset"] == 0:
            return httpx.Response(
                200,
                json={"ok": True, "result": [{"update_id": 7}]},
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    bot = TelegramBot(
        "super-secret-token",
        base_url="https://telegram.test",
        transport=httpx.MockTransport(handler),
    )
    poller = TelegramPoller(
        service=cast(TelegramAgentService, FakeService()),
        bot=bot,
        poll_timeout_seconds=1,
        poll_interval_seconds=0.01,
    )
    task = asyncio.create_task(poller.run())
    try:
        await asyncio.wait_for(handled_event.wait(), timeout=2)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await bot.aclose()

    assert handled == [7]
    assert offsets[:2] == [0, 8]


async def test_poller_dispatches_without_waiting_for_a_long_run() -> None:
    release_first = asyncio.Event()
    first_started = asyncio.Event()
    second_done = asyncio.Event()
    polled_again = asyncio.Event()
    get_updates_calls = 0

    class FakeService:
        async def next_update_offset(self) -> int:
            return 0

        async def prune_processed_updates(self) -> None:
            return None

        async def handle_update(self, update: dict[str, Any]) -> None:
            if int(update["update_id"]) == 1:
                first_started.set()
                await release_first.wait()
            else:
                second_done.set()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_updates_calls
        get_updates_calls += 1
        payload = json.loads(request.content)
        if payload["offset"] == 0:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"update_id": 1, "message": {"chat": {"id": 101}}},
                        {"update_id": 2, "message": {"chat": {"id": 202}}},
                    ],
                },
            )
        polled_again.set()
        return httpx.Response(200, json={"ok": True, "result": []})

    bot = TelegramBot(
        "super-secret-token",
        base_url="https://telegram.test",
        transport=httpx.MockTransport(handler),
    )
    poller = TelegramPoller(
        service=cast(TelegramAgentService, FakeService()),
        bot=bot,
        poll_timeout_seconds=1,
        poll_interval_seconds=0.01,
        max_concurrent_updates=2,
    )
    task = asyncio.create_task(poller.run())
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.wait_for(second_done.wait(), timeout=2)
        await asyncio.wait_for(polled_again.wait(), timeout=2)
        assert not release_first.is_set()
        assert get_updates_calls >= 2
    finally:
        release_first.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await bot.aclose()


async def test_poller_keeps_updates_in_one_chat_ordered() -> None:
    order: list[int] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_done = asyncio.Event()

    class FakeService:
        async def next_update_offset(self) -> int:
            return 0

        async def prune_processed_updates(self) -> None:
            return None

        async def handle_update(self, update: dict[str, Any]) -> None:
            update_id = int(update["update_id"])
            order.append(update_id)
            if update_id == 1:
                first_started.set()
                await release_first.wait()
            else:
                second_done.set()

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["offset"] == 0:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"update_id": 1, "message": {"chat": {"id": 101}}},
                        {"update_id": 2, "message": {"chat": {"id": 101}}},
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    bot = TelegramBot(
        "super-secret-token",
        base_url="https://telegram.test",
        transport=httpx.MockTransport(handler),
    )
    poller = TelegramPoller(
        service=cast(TelegramAgentService, FakeService()),
        bot=bot,
        poll_timeout_seconds=1,
        poll_interval_seconds=0.01,
        max_concurrent_updates=2,
    )
    task = asyncio.create_task(poller.run())
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert not second_done.is_set()
        release_first.set()
        await asyncio.wait_for(second_done.wait(), timeout=2)
        assert order == [1, 2]
    finally:
        release_first.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await bot.aclose()


async def test_poller_cancels_in_flight_handlers_on_shutdown() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class FakeService:
        async def next_update_offset(self) -> int:
            return 0

        async def prune_processed_updates(self) -> None:
            return None

        async def handle_update(self, update: dict[str, Any]) -> None:
            del update
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["offset"] == 0:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [{"update_id": 1, "message": {"chat": {"id": 101}}}],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    bot = TelegramBot(
        "super-secret-token",
        base_url="https://telegram.test",
        transport=httpx.MockTransport(handler),
    )
    poller = TelegramPoller(
        service=cast(TelegramAgentService, FakeService()),
        bot=bot,
        poll_timeout_seconds=1,
        poll_interval_seconds=0.01,
    )
    task = asyncio.create_task(poller.run())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    await bot.aclose()

    assert cancelled.is_set()


def test_tracing_hook_redacts_the_bot_url() -> None:
    url = "https://api.telegram.org/botsuper-secret-token/sendMessage"

    class FakeSpan:
        def __init__(self) -> None:
            self.attributes: dict[str, Any] = {
                "http.url": url,
                "url.full": url,
                "http.request.method": "POST",
            }

        def set_attribute(self, key: str, value: Any) -> None:
            self.attributes[key] = value

    span = FakeSpan()
    _redact_telegram_url(span, SimpleNamespace(url=url))

    assert "super-secret-token" not in str(span.attributes)
    assert span.attributes["http.url"] == ("https://api.telegram.org/bot<redacted>/sendMessage")
    assert span.attributes["url.full"] == span.attributes["http.url"]
    assert span.attributes["http.request.method"] == "POST"

    async_span = FakeSpan()
    asyncio.run(_redact_telegram_url_async(async_span, SimpleNamespace(url=url)))
    assert async_span.attributes["http.url"] == span.attributes["http.url"]


def test_tracing_wires_the_redaction_into_async_http_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class FakeHttpInstrumentor:
        def instrument(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    class FakeInstrumentor:
        def instrument(self, **kwargs: Any) -> None:
            del kwargs

    class FakeProvider:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def add_span_processor(self, processor: Any) -> None:
            del processor

        def shutdown(self) -> None:
            pass

    # Keep the test off the process-global tracer provider: OpenTelemetry
    # refuses to replace it, which would leak into other tests.
    monkeypatch.setattr(tracing_module, "TracerProvider", FakeProvider)
    monkeypatch.setattr(tracing_module.trace, "set_tracer_provider", lambda provider: None)
    monkeypatch.setattr(httpx_instrumentation, "HTTPXClientInstrumentor", FakeHttpInstrumentor)
    monkeypatch.setattr(botocore_instrumentation, "BotocoreInstrumentor", FakeInstrumentor)
    settings = Settings(environment="test", tracing_enabled=True)

    try:
        configure_tracing(
            settings,
            "retriv-test",
            span_processor=SimpleSpanProcessor(InMemorySpanExporter()),
        )
    finally:
        shutdown_tracing()

    assert captured["request_hook"] is _redact_telegram_url
    assert inspect.iscoroutinefunction(captured["async_request_hook"])
    assert captured["async_request_hook"] is _redact_telegram_url_async


async def test_telegram_bot_transport_covers_callbacks_and_documents() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": []})
        if request.url.path.endswith("/sendDocument"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"document": {"file_id": "doc-file-1"}}},
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    bot, requests = _mock_client(handler)
    try:
        await bot.get_updates(offset=0, poll_timeout=1)
        await bot.send_message(
            chat_id=CHAT_ID,
            text="hello",
            reply_markup={"inline_keyboard": [[{"text": "x", "callback_data": "cit:1"}]]},
            reply_to_message_id=42,
        )
        await bot.send_photo(
            chat_id=CHAT_ID,
            photo=b"\x89PNG data",
            caption="page",
            reply_to_message_id=43,
        )
        uploaded = await bot.send_document(
            chat_id=CHAT_ID,
            document=b"%PDF-bytes",
            filename="annual.pdf",
            content_type="application/pdf",
            caption="annual.pdf",
            reply_to_message_id=44,
        )
        reused = await bot.send_document(
            chat_id=CHAT_ID,
            document="cached-file-id",
            filename="annual.pdf",
            content_type="application/pdf",
            reply_to_message_id=45,
        )
        await bot.answer_callback_query(callback_query_id="cb-1", text="Sending file…")
        await bot.answer_callback_query(
            callback_query_id="cb-2",
            text="Not allowed",
            show_alert=True,
        )
    finally:
        await bot.aclose()

    paths = [request.url.path.rsplit("/", 1)[-1] for request in requests]
    assert paths == [
        "getUpdates",
        "sendMessage",
        "sendPhoto",
        "sendDocument",
        "sendDocument",
        "answerCallbackQuery",
        "answerCallbackQuery",
    ]
    update_payload = json.loads(requests[0].content)
    assert update_payload["allowed_updates"] == ["message", "callback_query"]

    message_payload = json.loads(requests[1].content)
    assert message_payload["reply_markup"] == {
        "inline_keyboard": [[{"text": "x", "callback_data": "cit:1"}]]
    }
    assert message_payload["reply_to_message_id"] == 42

    assert b"reply_to_message_id" in requests[2].content
    assert b"43" in requests[2].content

    assert b'filename="annual.pdf"' in requests[3].content
    assert b"%PDF-bytes" in requests[3].content
    assert uploaded == "doc-file-1"

    reused_payload = json.loads(requests[4].content)
    assert reused_payload["document"] == "cached-file-id"
    assert reused_payload["reply_to_message_id"] == 45
    assert reused == "doc-file-1"

    spinner = json.loads(requests[5].content)
    assert spinner == {"callback_query_id": "cb-1", "text": "Sending file…"}
    alert = json.loads(requests[6].content)
    assert alert == {
        "callback_query_id": "cb-2",
        "text": "Not allowed",
        "show_alert": True,
    }


def test_chat_key_reads_a_callback_query_chat() -> None:
    from app.telegram.poller import _chat_key

    update = _callback_update(
        update_id=1,
        data=f"cit:{uuid4().hex}:1",
        chat_id=4242,
    )
    assert _chat_key(update) == 4242
    assert _chat_key({"update_id": 2}) == 0


async def test_poller_serializes_callback_queries_per_chat() -> None:
    order: list[int] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_done = asyncio.Event()

    class FakeService:
        async def next_update_offset(self) -> int:
            return 0

        async def prune_processed_updates(self) -> None:
            return None

        async def handle_update(self, update: dict[str, Any]) -> None:
            update_id = int(update["update_id"])
            order.append(update_id)
            if update_id == 1:
                first_started.set()
                await release_first.wait()
            else:
                second_done.set()

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["offset"] == 0:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        _callback_update(update_id=1, data=f"cit:{uuid4().hex}:1", chat_id=303),
                        _callback_update(update_id=2, data=f"cit:{uuid4().hex}:1", chat_id=303),
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    bot = TelegramBot(
        "super-secret-token",
        base_url="https://telegram.test",
        transport=httpx.MockTransport(handler),
    )
    poller = TelegramPoller(
        service=cast(TelegramAgentService, FakeService()),
        bot=bot,
        poll_timeout_seconds=1,
        poll_interval_seconds=0.01,
        max_concurrent_updates=2,
    )
    task = asyncio.create_task(poller.run())
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert not second_done.is_set()
        release_first.set()
        await asyncio.wait_for(second_done.wait(), timeout=2)
        assert order == [1, 2]
    finally:
        release_first.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await bot.aclose()


async def test_cited_answer_attaches_owner_citation_and_download_buttons(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    bot = RecordingBot()
    message_id = uuid4()
    document_id = uuid4()
    sources = [
        {
            "index": 1,
            "document_id": str(document_id),
            "workspace_id": str(entities.finance.id),
            "filename": "finance.pdf",
            "ordinal": 1,
            "page_numbers": [1],
        },
        {
            "index": 2,
            "document_id": str(document_id),
            "workspace_id": str(entities.finance.id),
            "filename": "finance.pdf",
            "ordinal": 2,
            "page_numbers": [2],
        },
    ]
    manager = FakeRunManager(
        [_cited_final("A cited answer. " * 800, message_id=message_id, sources=sources)]
    )
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert len(bot.messages) > 1
    assert all(message["reply_markup"] is None for message in bot.messages[:-1])
    markup = bot.messages[-1]["reply_markup"]
    assert markup is not None
    buttons = [button for row in markup["inline_keyboard"] for button in row]
    citations = [b for b in buttons if b["callback_data"].startswith("cit:")]
    downloads = [b for b in buttons if b["callback_data"].startswith("doc:")]
    assert len(citations) == 2
    assert len(downloads) == 1


async def test_viewer_cited_answer_has_no_download_buttons(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.second_user.id)
    bot = RecordingBot()
    message_id = uuid4()
    sources = [
        {
            "index": 1,
            "document_id": str(uuid4()),
            "workspace_id": str(entities.legal.id),
            "filename": "legal.pdf",
            "ordinal": 1,
            "page_numbers": [1],
        }
    ]
    manager = FakeRunManager(
        [_cited_final("A cited answer.", message_id=message_id, sources=sources)]
    )
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    markup = bot.messages[-1]["reply_markup"]
    assert markup is not None
    buttons = [button for row in markup["inline_keyboard"] for button in row]
    assert any(button["callback_data"].startswith("cit:") for button in buttons)
    assert not any(button["callback_data"].startswith("doc:") for button in buttons)


async def test_callback_cit_pdf_sends_a_highlighted_page(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    storage = CountingStorage()
    pdf = _make_pdf()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.finance.id,
        user_id=entities.user.id,
        filename="annual.pdf",
        media_type="application/pdf",
        file_bytes=pdf,
        page_numbers=[1],
        provenance={"regions": [{"page_no": 1, "bbox": [0.15, 0.1, 0.8, 0.25]}]},
    )
    bot = RecordingBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )

    await service.handle_update(
        _callback_update(
            update_id=1,
            data=encode_citation_callback("cit", seeded["message_id"], 1),
        )
    )

    assert len(bot.photos) == 1
    photo = bot.photos[0]
    assert photo["photo"].startswith(b"\x89PNG\r\n\x1a\n")
    assert photo["caption"] == "[1] annual.pdf · p. 1"
    assert photo["reply_to_message_id"] == 900
    assert bot.callbacks[0] == {
        "callback_query_id": "cb-1",
        "text": None,
        "show_alert": False,
    }
    async with db_session_factory() as db:
        assert await db.get(TelegramProcessedUpdate, 1) is not None


async def test_callback_cit_non_pdf_sends_a_blockquote_excerpt(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    storage = CountingStorage()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.finance.id,
        user_id=entities.user.id,
        filename="invoices.csv",
        media_type="text/csv",
        file_bytes=b"name,amount\nA,1\n",
        chunk_text="Revenue grew 12%.",
        section_path=["Financials"],
    )
    bot = RecordingBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )

    await service.handle_update(
        _callback_update(
            update_id=1,
            data=encode_citation_callback("cit", seeded["message_id"], 1),
        )
    )

    assert bot.photos == []
    assert len(bot.messages) == 1
    message = bot.messages[0]
    assert "[1] invoices.csv" in message["text"]
    assert "<blockquote>Revenue grew 12%.</blockquote>" in message["text"]
    assert message["reply_to_message_id"] == 900


async def test_callback_doc_uploads_then_reuses_the_cached_file_id(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    storage = CountingStorage()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.finance.id,
        user_id=entities.user.id,
        filename="annual.pdf",
        media_type="application/pdf",
        file_bytes=b"%PDF-bytes",
    )
    bot = RecordingBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )
    data = encode_citation_callback("doc", seeded["message_id"], 1)

    await service.handle_update(_callback_update(update_id=1, data=data))

    assert len(bot.documents) == 1
    assert bot.documents[0]["document"] == b"%PDF-bytes"
    assert bot.documents[0]["caption"] == "annual.pdf"
    assert bot.documents[0]["reply_to_message_id"] == 900
    assert len(storage.opened) == 1

    await service.handle_update(_callback_update(update_id=2, data=data))

    assert len(bot.documents) == 2
    assert bot.documents[1]["document"] == "file-id-1"
    assert len(storage.opened) == 1


async def test_callback_doc_for_a_viewer_is_rejected_without_sending(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.second_user.id, telegram_user_id=222)
    storage = CountingStorage()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.legal.id,
        user_id=entities.user.id,
        filename="contract.pdf",
        media_type="application/pdf",
        file_bytes=b"%PDF-bytes",
    )
    bot = RecordingBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )

    await service.handle_update(
        _callback_update(
            update_id=1,
            data=encode_citation_callback("doc", seeded["message_id"], 1),
            telegram_user_id=222,
            chat_type="group",
        )
    )

    assert bot.documents == []
    assert bot.callbacks[-1]["show_alert"] is True
    assert (
        bot.callbacks[-1]["text"]
        == "Your workspace role does not allow downloading original files."
    )


async def test_callback_cit_for_a_non_member_leaks_nothing(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.admin_user.id, telegram_user_id=333)
    storage = CountingStorage()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.finance.id,
        user_id=entities.user.id,
        filename="secret.pdf",
        media_type="application/pdf",
        file_bytes=_make_pdf(),
    )
    bot = RecordingBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )

    await service.handle_update(
        _callback_update(
            update_id=1,
            data=encode_citation_callback("cit", seeded["message_id"], 1),
            telegram_user_id=333,
        )
    )

    assert bot.photos == []
    assert bot.messages == []
    assert bot.callbacks[-1]["show_alert"] is True
    assert bot.callbacks[-1]["text"] == "You do not have access to this document."


async def test_callback_doc_over_the_upload_limit_is_rejected(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    storage = CountingStorage()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.finance.id,
        user_id=entities.user.id,
        filename="huge.pdf",
        media_type="application/pdf",
        file_bytes=b"x",
        size_bytes=50 * 1024 * 1024 + 1,
    )
    bot = RecordingBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )

    await service.handle_update(
        _callback_update(
            update_id=1,
            data=encode_citation_callback("doc", seeded["message_id"], 1),
        )
    )

    assert bot.documents == []
    assert bot.callbacks[-1]["show_alert"] is True
    assert "50 MB" in bot.callbacks[-1]["text"]


async def test_callback_cit_photo_failure_falls_back_to_html_excerpt(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    class FailingPhotoBot(RecordingBot):
        async def send_photo(self, **kwargs: Any) -> None:
            del kwargs
            raise TelegramApiError(
                "Telegram sendPhoto failed with HTTP 400: PHOTO_INVALID_DIMENSIONS"
            )

    await _seed_model_config(db_session_factory)
    await _authorize(db_session_factory, user_id=entities.user.id)
    storage = CountingStorage()
    seeded = await _seed_cited_document(
        db_session_factory,
        storage,
        workspace_id=entities.finance.id,
        user_id=entities.user.id,
        filename="[evil](https://evil.example).pdf",
        media_type="application/pdf",
        file_bytes=_make_pdf(),
        chunk_text="Cited figure $42M [bad](https://evil.example)",
        page_numbers=[1],
        provenance={"regions": [{"page_no": 1, "bbox": [0.1, 0.1, 0.8, 0.25]}]},
    )
    bot = FailingPhotoBot()
    service = _service(
        settings,
        entities,
        db_session_factory,
        bot,
        FakeRunManager(),
        runtime=_runtime_with(storage),
    )

    await service.handle_update(
        _callback_update(
            update_id=1,
            data=encode_citation_callback("cit", seeded["message_id"], 1),
        )
    )

    assert len(bot.messages) == 1
    sent = bot.messages[0]["text"]
    assert "<a " not in sent
    assert "<blockquote>Cited figure $42M [bad](https://evil.example)</blockquote>" in sent
    assert len(bot.callbacks) == 1
