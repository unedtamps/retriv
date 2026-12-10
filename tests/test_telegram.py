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
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model_settings import AgentModelConfig
from app.core.config import Settings
from app.db.models import (
    AgentModelSetting,
    AgentSession,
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
from app.telegram.bot import TelegramApiError, TelegramBot
from app.telegram.poller import TelegramPoller
from app.telegram.redaction import redact_telegram_bot_url
from app.telegram.service import (
    ChatRateLimiter,
    TelegramAgentService,
    authorize_telegram_identity,
)
from app.telegram.text import split_message, utf16_units
from tests.conftest import SeededEntities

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


def _telegram_settings(
    settings: Settings,
    entities: SeededEntities,
    **updates: Any,
) -> Settings:
    values: dict[str, Any] = {
        "telegram_owner_telegram_id": TELEGRAM_USER_ID,
        "telegram_owner_user_id": entities.user.id,
        "telegram_typing_interval_seconds": 0.01,
    }
    values.update(updates)
    return settings.model_copy(update=values)


class RecordingBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
    ) -> None:
        self.messages.append({"chat_id": chat_id, "text": text, "thread_id": message_thread_id})

    async def send_chat_action(
        self,
        *,
        chat_id: int,
        action: str = "typing",
        message_thread_id: int | None = None,
    ) -> None:
        self.actions.append({"chat_id": chat_id, "action": action, "thread_id": message_thread_id})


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
    **settings_updates: Any,
) -> TelegramAgentService:
    return TelegramAgentService(
        session_factory=db_session_factory,
        bot=bot,
        run_manager=manager,
        settings=_telegram_settings(settings, entities, **settings_updates),
        runtime=cast(McpRuntime, None),
    )


def _message_update(
    *,
    update_id: int,
    text: str | None = "How did revenue change?",
    chat_id: int = CHAT_ID,
    telegram_user_id: int = TELEGRAM_USER_ID,
    thread_id: int | None = None,
    is_bot: bool = False,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": update_id,
        "chat": {"id": chat_id, "type": "private"},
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


def test_authorization_is_single_owner() -> None:
    owner_user_id = uuid4()
    settings = Settings(
        environment="test",
        telegram_owner_telegram_id=TELEGRAM_USER_ID,
        telegram_owner_user_id=owner_user_id,
    )

    assert (
        authorize_telegram_identity(
            settings,
            telegram_user_id=TELEGRAM_USER_ID,
            chat_id=CHAT_ID,
        )
        == owner_user_id
    )
    assert authorize_telegram_identity(settings, telegram_user_id=999, chat_id=CHAT_ID) is None

    chat_limited = settings.model_copy(update={"telegram_allowed_chat_ids": [CHAT_ID + 1]})
    assert (
        authorize_telegram_identity(
            chat_limited,
            telegram_user_id=TELEGRAM_USER_ID,
            chat_id=CHAT_ID,
        )
        is None
    )
    assert (
        authorize_telegram_identity(
            settings.model_copy(
                update={
                    "telegram_owner_telegram_id": None,
                    "telegram_owner_user_id": None,
                }
            ),
            telegram_user_id=TELEGRAM_USER_ID,
            chat_id=CHAT_ID,
        )
        is None
    )


def test_telegram_owner_configuration_must_be_complete() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="test", telegram_owner_telegram_id=TELEGRAM_USER_ID)
    with pytest.raises(ValidationError):
        Settings(environment="test", telegram_owner_user_id=uuid4())
    with pytest.raises(ValidationError):
        Settings(
            environment="test",
            telegram_bot_token=SecretStr("123456789:test-token"),
        )

    configured = Settings(
        environment="test",
        telegram_bot_token=SecretStr("123456789:test-token"),
        telegram_owner_telegram_id=TELEGRAM_USER_ID,
        telegram_owner_user_id=uuid4(),
    )
    assert configured.telegram_owner_telegram_id == TELEGRAM_USER_ID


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


async def test_new_command_rotates_the_session_and_keeps_the_old_one(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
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
            select(TelegramChatSession).where(TelegramChatSession.chat_id == CHAT_ID)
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
    assert "not authorized" in bot.messages[-1]["text"]

    await service.handle_update(_message_update(update_id=2, text=None))
    assert manager.started == []
    assert PROCESSING_REPLY in bot.messages[-1]["text"]


async def test_rate_limit_rejection_does_not_start_a_run(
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
    bot = RecordingBot()
    answer = "A full answer. " * 800
    manager = FakeRunManager([_final(answer)])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert len(bot.messages) > 1
    assert "".join(message["text"] for message in bot.messages) == answer
    assert all(utf16_units(message["text"]) <= 4096 for message in bot.messages)
    assert bot.actions
    assert bot.actions[0]["action"] == "typing"


async def test_error_event_is_surfaced_to_the_chat(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_model_config(db_session_factory)
    bot = RecordingBot()
    manager = FakeRunManager([{"type": "error", "message": "model exploded"}])
    service = _service(settings, entities, db_session_factory, bot, manager)

    await service.handle_update(_message_update(update_id=1))

    assert len(manager.started) == 1
    assert "The agent run failed: model exploded" in bot.messages[-1]["text"]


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
    finally:
        await bot.aclose()

    assert updates == [{"update_id": 1}]
    assert len(requests) == 3
    assert all("super-secret-token" in str(request.url) for request in requests)
    assert requests[1].content is not None
    assert json.loads(requests[1].content)["text"] == "hello"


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
