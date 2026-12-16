import json
from collections.abc import AsyncIterator, Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatTurn, OpenAICompatibleChatProvider, ToolCall
from app.agents.harness import (
    MAX_SEARCH_LIMIT,
    ToolRejection,
    _bool_argument,
    _execute_tool,
    _grounding_failure,
    _tool_specs,
)
from app.core.config import Settings, get_settings
from app.db.models import (
    JOB_EXTRACT,
    Document,
    DocumentWorkspace,
    ProcessingRun,
)
from app.retrieval.context import RetrievalUnavailable
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.schemas import ContextSource
from app.retrieval.sql import CatalogueReader
from tests.conftest import InMemoryObjectStorage
from tests.helpers import (
    FakeRetriever,
    login_headers,
    make_mcp_runtime,
    make_served_source,
    make_source,
    seed_model_config,
)

OWNER_PASSWORD = "correct-horse-battery-staple"
OUTSIDER_PASSWORD = "another-correct-password"


class FakeChatProvider:
    def __init__(self, turns: list[ChatTurn]) -> None:
        self.turns = list(turns)
        self.prompts: list[list[dict[str, Any]]] = []
        self.closed = False

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
    ) -> ChatTurn:
        del tools, temperature
        self.prompts.append([dict(message) for message in messages])
        if not self.turns:
            raise AssertionError("the model was asked for more turns than scripted")
        return self.turns.pop(0)

    async def aclose(self) -> None:
        self.closed = True


def a_source(workspace_id: Any) -> ContextSource:
    return make_source(
        workspace_id=workspace_id,
        text="Net revenue rose by a tenth.",
        ordinal=3,
        section_path=["Revenue"],
        page_numbers=[2],
    )


def sse_events(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for frame in body.split("\n\n"):
        for line in frame.split("\n"):
            if line.startswith("data:"):
                events.append(json.loads(line[len("data:") :]))
    return events


def _tool_turn(*calls: tuple[str, str, dict[str, Any]]) -> ChatTurn:
    return ChatTurn(
        content=None,
        tool_calls=[
            ToolCall(id=call_id, name=name, arguments=arguments)
            for call_id, name, arguments in calls
        ],
    )


def _search_turn(call_id: str = "call-1", query: str = "revenue") -> ChatTurn:
    return _tool_turn((call_id, "search_context", {"query": query}))


def _mock_provider(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    model: str = "test-model",
) -> OpenAICompatibleChatProvider:
    return OpenAICompatibleChatProvider(
        base_url="https://gateway.test/v1",
        api_key="k",
        model=model,
        transport=httpx.MockTransport(handler),
    )


async def _chat(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    message: str,
    **payload: Any,
) -> list[dict[str, Any]]:
    response = await client.post(
        "/v1/agent/chat",
        json={"message": message, **payload},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return sse_events(response.text)


async def _run_chat(
    client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
    runtime_env: FakeRetriever,
    scripted_model: FakeChatProvider,
    *,
    turns: list[ChatTurn],
    message: str,
    workspace_id: Any = None,
    username: str = "alice",
    password: str = OWNER_PASSWORD,
    **payload: Any,
) -> list[dict[str, Any]]:
    await seed_model_config(db_session_factory)
    if workspace_id is not None:
        await seed_retrieval_result(runtime_env, workspace_id)
    scripted_model.turns = turns
    headers = await login_headers(client, username, password)
    return await _chat(client, headers, message, **payload)


@pytest_asyncio.fixture
async def runtime_env(
    app: Any,
    db_session_factory: async_sessionmaker[AsyncSession],
    settings: Any,
) -> AsyncIterator[FakeRetriever]:
    retriever = FakeRetriever()
    app.state.mcp.set(
        make_mcp_runtime(
            settings,
            db_session_factory,
            retriever=retriever,
            navigator=DocumentNavigator(settings, db_session_factory),
            catalogue_reader=CatalogueReader(db_session_factory),
            storage=InMemoryObjectStorage(),
            artifact_storage=InMemoryObjectStorage(),
        )
    )
    yield retriever
    app.state.mcp.set(None)


@pytest.fixture
def scripted_model(monkeypatch: pytest.MonkeyPatch) -> FakeChatProvider:
    provider = FakeChatProvider([])
    monkeypatch.setattr("app.routes.agent.provider_for", lambda config, session_id=None: provider)
    return provider


async def seed_retrieval_result(runtime_env: FakeRetriever, workspace_id: Any) -> None:
    runtime_env.results.append([a_source(workspace_id)])


async def seed_queryable_csv(
    db_session_factory: async_sessionmaker[AsyncSession],
    workspace_id: Any,
    *,
    filename: str = "invoices.csv",
) -> None:
    async with db_session_factory() as session, session.begin():
        document = Document(
            origin_workspace_id=workspace_id,
            original_filename=filename,
            detected_media_type="text/csv",
            size_bytes=20,
            sha256=uuid4().hex * 2,
            bucket="raw-documents",
            object_key=f"raw-documents/{workspace_id}/{uuid4()}",
        )
        session.add(document)
        await session.flush()
        session.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=document.id,
                filename=filename,
            )
        )
        run = ProcessingRun(
            document_id=document.id,
            origin_workspace_id=workspace_id,
            job_kind=JOB_EXTRACT,
            pipeline_version="2026.1",
            status="ready",
            row_count=2,
            csv_columns=[{"sheet": "", "columns": ["name", "amount"], "rows": 2}],
        )
        session.add(run)
        await session.flush()
        document.active_processing_run_id = run.id


async def test_chat_without_a_configured_model_is_refused(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
) -> None:
    del entities
    headers = await login_headers(client, "alice", OWNER_PASSWORD)
    response = await client.post(
        "/v1/agent/chat",
        json={"message": "What is in these documents?"},
        headers=headers,
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "agent_not_configured"


async def test_chat_refuses_a_user_with_no_memberships(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    del entities
    await seed_model_config(db_session_factory)
    headers = await login_headers(client, "admin", "admin-correct-password")
    response = await client.post(
        "/v1/agent/chat",
        json={"message": "What is in these documents?"},
        headers=headers,
    )
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "no_searchable_workspaces"


async def test_chat_streams_tool_calls_to_an_answer(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn(),
            ChatTurn(content="Net revenue rose by a tenth [1], per report.pdf.", tool_calls=[]),
        ],
        message="How did revenue move?",
        workspace_id=entities.finance.id,
    )

    kinds = [event["type"] for event in events]
    assert kinds == ["turn_start", "tool_call", "tool_result", "final"]
    assert events[0]["turns_allowed"] == 50
    assert events[1]["name"] == "search_context"
    assert "Net revenue rose by a tenth." in events[2]["preview"]
    assert "page_number=2" in events[2]["preview"]
    assert events[3]["content"].startswith("Net revenue rose")
    assert [source["index"] for source in events[3]["sources"]] == [1]
    assert events[3]["sources"][0]["filename"] == "report.pdf"
    assert events[3]["sources"][0]["ordinal"] == 3
    assert events[3]["sources"][0]["page_numbers"] == [2]

    assert len(runtime_env.scopes) == 1
    assert set(runtime_env.scopes[0]) == {entities.finance.id, entities.legal.id}
    tool_message = next(
        message for message in scripted_model.prompts[1] if message.get("role") == "tool"
    )
    assert "untrusted_document_text" in tool_message["content"]
    assert scripted_model.closed


async def test_a_stopped_run_carries_tool_results_into_the_next_turn(
    client: httpx.AsyncClient,
    app: Any,
    settings: Settings,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    await seed_model_config(db_session_factory)
    await seed_retrieval_result(runtime_env, entities.finance.id)
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(
        update={"agent_max_turns": 1}
    )
    scripted_model.turns = [_search_turn()]

    headers = await login_headers(client, "alice", OWNER_PASSWORD)
    stopped = await _chat(client, headers, "How did revenue move?")
    error = stopped[-1]
    assert error["type"] == "error"
    context = error["resume_context"]
    assert "search_context" in context
    assert "Net revenue rose by a tenth." in context

    scripted_model.turns = [ChatTurn(content="The revenue rose [1].", tool_calls=[])]
    resumed = await client.post(
        "/v1/agent/chat",
        json={"message": "Continue", "resume_context": context},
        headers=headers,
    )
    assert resumed.status_code == 200
    prompt = scripted_model.prompts[-1]
    assert any("<previous_tool_results>" in message.get("content", "") for message in prompt)
    assert any("Net revenue rose by a tenth." in message.get("content", "") for message in prompt)


async def test_a_repeated_chunk_keeps_one_citation_label(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    await seed_model_config(db_session_factory)
    source = a_source(entities.finance.id)
    runtime_env.results.extend([[source], [source]])
    scripted_model.turns = [
        _search_turn(),
        _search_turn("call-2", "revenue again"),
        ChatTurn(content="Net revenue rose by a tenth [1].", tool_calls=[]),
    ]

    headers = await login_headers(client, "alice", OWNER_PASSWORD)
    events = await _chat(client, headers, "How did revenue move?")
    previews = [event["preview"] for event in events if event["type"] == "tool_result"]
    assert all("[1] filename=" in preview for preview in previews)
    assert [source["index"] for source in events[-1]["sources"]] == [1]


async def test_chat_can_list_queryable_files_without_a_row_reader(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    await seed_queryable_csv(db_session_factory, entities.finance.id)
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _tool_turn(("call-1", "list_queryable_files", {"pattern": "invoices"})),
            ChatTurn(content="Finance has invoices.csv.", tool_calls=[]),
        ],
        message="Which invoice files can I query?",
    )

    assert [event["type"] for event in events] == [
        "turn_start",
        "tool_call",
        "tool_result",
        "final",
    ]
    assert events[1]["name"] == "list_queryable_files"
    assert "invoices.csv" in events[2]["preview"]
    assert "name, amount" in events[2]["preview"]
    assert events[3]["content"] == "Finance has invoices.csv."


async def test_a_tool_rejection_is_fed_back_to_the_model(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    del entities
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _tool_turn(("call-1", "explode", {})),
            ChatTurn(content="Understood; I cannot do that.", tool_calls=[]),
        ],
        message="explode the database",
    )

    tool_message = next(
        message for message in scripted_model.prompts[1] if message.get("role") == "tool"
    )
    assert tool_message["content"].startswith("Rejected: Unknown tool")
    assert events[-1]["type"] == "final"


async def test_chat_scope_is_the_caller_memberships(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn("call-1", "holdings"),
            ChatTurn(content="Here is what Legal holds [1].", tool_calls=[]),
        ],
        message="What do we have?",
        workspace_id=entities.legal.id,
        username="bob",
        password=OUTSIDER_PASSWORD,
    )
    assert runtime_env.scopes == [[entities.legal.id]]


async def test_a_document_tool_outside_the_scope_is_rejected(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _tool_turn(
                (
                    "call-1",
                    "read_document",
                    {
                        "document_id": str(uuid4()),
                        "workspace_id": str(entities.finance.id),
                    },
                )
            ),
            ChatTurn(content="I cannot read that workspace's documents.", tool_calls=[]),
        ],
        message="Read the finance report.",
        username="bob",
        password=OUTSIDER_PASSWORD,
    )

    tool_message = next(
        message for message in scripted_model.prompts[1] if message.get("role") == "tool"
    )
    assert tool_message["content"].startswith("Rejected: That workspace is not in scope")
    assert events[-1]["type"] == "final"


async def seed_document(
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: Any,
    user_id: Any,
) -> Any:
    async with session_factory() as session:
        document = Document(
            origin_workspace_id=workspace_id,
            original_filename="legal-deck.pdf",
            detected_media_type="application/pdf",
            size_bytes=1024,
            sha256=uuid4().hex * 2,
            bucket="raw-documents",
            object_key=f"raw-documents/{workspace_id}/{uuid4()}",
            created_by_user_id=user_id,
        )
        session.add(document)
        await session.flush()
        session.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=document.id,
                filename="legal-deck.pdf",
                created_by_user_id=user_id,
            )
        )
        await session.commit()
        return document.id


async def test_download_refuses_a_role_without_the_permission(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    document_id = await seed_document(db_session_factory, entities.legal.id, entities.user.id)
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _tool_turn(
                (
                    "call-1",
                    "get_document_link",
                    {
                        "document_id": str(document_id),
                        "workspace_id": str(entities.legal.id),
                    },
                )
            ),
            ChatTurn(content="I cannot download that file for you.", tool_calls=[]),
        ],
        message="Download the legal deck.",
        username="bob",
        password=OUTSIDER_PASSWORD,
    )

    tool_message = next(
        message for message in scripted_model.prompts[1] if message.get("role") == "tool"
    )
    assert tool_message["content"].startswith("Rejected: ")
    assert "permission" in tool_message["content"]
    assert events[-1]["type"] == "final"


async def test_a_retrieval_outage_is_reported_not_fatal(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    del entities
    runtime_env.error = RetrievalUnavailable("Scoped context retrieval failed validation")
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn(),
            ChatTurn(content="I cannot reach the documents right now.", tool_calls=[]),
        ],
        message="How did revenue move?",
    )

    tool_message = next(
        message for message in scripted_model.prompts[1] if message.get("role") == "tool"
    )
    assert tool_message["content"].startswith("Unavailable: ")
    assert events[-1]["type"] == "final"
    assert "cannot reach" in events[-1]["content"]


class FakeStreamingProvider:
    def __init__(self, turns: list[list[dict[str, Any]]]) -> None:
        self.turns = list(turns)
        self.prompts: list[list[dict[str, Any]]] = []
        self.closed = False

    async def stream_turn(
        self, *, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AsyncIterator[dict[str, Any]]:
        del tools
        self.prompts.append([dict(message) for message in messages])
        for piece in self.turns.pop(0):
            yield piece

    async def aclose(self) -> None:
        self.closed = True


async def test_a_streaming_answer_forwards_deltas_then_final(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeStreamingProvider(
        [
            [{"kind": "turn", "turn": _search_turn()}],
            [
                {"kind": "delta", "text": "Net "},
                {"kind": "delta", "text": "revenue rose "},
                {"kind": "delta", "text": "by a tenth [1]."},
                {"kind": "turn", "turn": ChatTurn(content="Net revenue rose by a tenth [1].")},
            ],
        ]
    )
    monkeypatch.setattr("app.routes.agent.provider_for", lambda config, session_id=None: provider)
    await seed_model_config(db_session_factory)
    await seed_retrieval_result(runtime_env, entities.finance.id)

    headers = await login_headers(client, "alice", OWNER_PASSWORD)
    events = await _chat(client, headers, "How did revenue move?")
    kinds = [event["type"] for event in events]
    assert kinds == [
        "turn_start",
        "tool_call",
        "tool_result",
        "message_delta",
        "message_delta",
        "message_delta",
        "final",
    ]
    assert "".join(e.get("content", "") for e in events if e["type"] == "message_delta") == (
        "Net revenue rose by a tenth [1]."
    )
    assert events[-1]["content"] == "Net revenue rose by a tenth [1]."


async def test_stream_turn_assembles_fragmented_tool_calls() -> None:
    sse_body = (
        'data: {"model":"test-model","choices":[{"index":0,"delta":'
        '{"role":"assistant","content":"Let me look. "}}]}\n\n'
        'data: {"model":"test-model","choices":[{"index":0,"delta":'
        '{"tool_calls":[{"index":0,"id":"call-9","type":"function",'
        '"function":{"name":"search_context","arguments":"{\\"query\\": \\""}}]'
        "}}]}\n\n"
        'data: {"model":"test-model","choices":[{"index":0,"delta":'
        '{"tool_calls":[{"index":0,'
        '"function":{"arguments":"revenue\\"}"}}]}}]}\n\n'
        "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body,
        )

    provider = _mock_provider(handler)
    deltas: list[str] = []
    turn = None
    async for piece in provider.stream_turn(
        messages=[{"role": "user", "content": "revenue?"}], tools=[{"type": "function"}]
    ):
        if piece["kind"] == "delta":
            deltas.append(piece["text"])
        else:
            turn = piece["turn"]
    await provider.aclose()

    assert "".join(deltas) == "Let me look. "
    assert turn is not None
    assert turn.content == "Let me look. "
    assert [(call.id, call.name, call.arguments) for call in turn.tool_calls] == [
        ("call-9", "search_context", {"query": "revenue"})
    ]


async def test_complete_sends_temperature_only_when_asked() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            },
        )

    provider = _mock_provider(handler)
    try:
        await provider.complete(
            messages=[{"role": "user", "content": "hi"}], tools=[], temperature=0.0
        )
        await provider.complete(messages=[{"role": "user", "content": "hi"}], tools=[])
    finally:
        await provider.aclose()

    assert bodies[0]["temperature"] == 0.0
    assert "temperature" not in bodies[1]


class FakeAdminProvider:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def test_connection(self) -> str:
        return "deepseek-v4.1-flash"

    async def aclose(self) -> None:
        return None


async def _admin_headers(client: httpx.AsyncClient) -> dict[str, str]:
    return await login_headers(client, "admin", "admin-correct-password")


async def test_a_preset_provider_fills_the_url_and_default_model(
    client: httpx.AsyncClient,
    entities: Any,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.db.models import AgentModelSetting as Row

    del entities
    monkeypatch.setattr("app.routes.admin.OpenAICompatibleChatProvider", FakeAdminProvider)
    headers = await _admin_headers(client)
    response = await client.put(
        "/v1/admin/agent-model",
        json={"provider": "opencode-go", "api_key": "sk-test-opencode-1"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["provider"] == "opencode-go"
    assert body["base_url"] == "https://opencode.ai/zen/go/v1"
    assert body["model"] == "deepseek-v4.1-flash"
    assert body["last_test_ok"] is True
    assert body["last_test_model"] == "deepseek-v4.1-flash"
    assert body["key_hint"].startswith("…")
    provider_keys = {entry["key"] for entry in body["available_providers"]}
    assert provider_keys == {"custom", "opencode-go", "deepseek"}

    async with db_session_factory() as session:
        row = await session.get(Row, 1)
    assert row is not None
    assert row.provider == "opencode-go"
    assert row.base_url == "https://opencode.ai/zen/go/v1"


async def test_a_custom_provider_without_a_base_url_is_refused(
    client: httpx.AsyncClient,
    entities: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del entities
    monkeypatch.setattr("app.routes.admin.OpenAICompatibleChatProvider", FakeAdminProvider)
    headers = await _admin_headers(client)
    response = await client.put(
        "/v1/admin/agent-model",
        json={"provider": "custom", "api_key": "sk-something"},
        headers=headers,
    )
    assert response.status_code == 422, response.text


async def test_the_opencode_preset_carries_the_session_header() -> None:
    """OpenCode Go rejects calls without a stable per-conversation id.

    The preset knows that; the provider builder attaches it, and a preset
    without such a rule sends nothing.
    """
    from app.agents.model_settings import AgentModelConfig, provider_for

    session = "conversation-12345678"
    opencode = provider_for(
        AgentModelConfig(
            provider="opencode-go",
            base_url="https://opencode.ai/zen/go/v1",
            api_key="k",
            model="deepseek-v4.1-flash",
        ),
        session,
    )
    assert opencode._client.headers["x-opencode-session"] == session
    await opencode.aclose()

    deepseek = provider_for(
        AgentModelConfig(
            provider="deepseek",
            base_url="https://api.deepseek.com",
            api_key="k",
            model="deepseek-chat",
        ),
        session,
    )
    assert "x-opencode-session" not in deepseek._client.headers
    await deepseek.aclose()


async def test_the_client_session_id_reaches_the_provider(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del entities, runtime_env
    await seed_model_config(db_session_factory)
    captured: dict[str, Any] = {}
    provider = FakeChatProvider(
        [ChatTurn(content="Done.", tool_calls=[]), ChatTurn(content="Again.", tool_calls=[])]
    )

    def capturing_provider_for(config: Any, session_id: str | None = None) -> Any:
        del config
        captured["session_id"] = session_id
        return provider

    monkeypatch.setattr("app.routes.agent.provider_for", capturing_provider_for)
    headers = await login_headers(client, "alice", OWNER_PASSWORD)
    response = await client.post(
        "/v1/agent/chat",
        json={"message": "hello", "session_id": "my-conversation-0001"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert captured["session_id"] == "my-conversation-0001"

    response = await client.post(
        "/v1/agent/chat",
        json={"message": "hello again"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    generated = captured["session_id"]
    assert isinstance(generated, str)
    UUID(generated)


class _LimitRecordingKit:
    default_search_limit = 3

    def __init__(self) -> None:
        self.limits: list[int] = []
        self.min_scores: list[float | None] = []
        self.document_ids: list[Any] = []
        self.include_superseded_calls: list[bool] = []
        self.as_of_calls: list[date | None] = []
        self.text_queries: list[tuple[str, int, Any]] = []
        self.text_include_superseded: list[bool] = []
        self.text_as_of_calls: list[date | None] = []
        self.outlines: list[tuple[Any, Any, int]] = []
        self.described: list[tuple[Any, Any, date | None]] = []
        self.workspaces_called = False

    async def search_context(
        self,
        *,
        query: str,
        limit: int,
        workspace_id: Any = None,
        document_id: Any = None,
        min_score: float | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
        start_index: int = 1,
        citations: Any = None,
    ) -> str:
        del query, workspace_id, start_index, citations
        self.limits.append(limit)
        self.min_scores.append(min_score)
        self.document_ids.append(document_id)
        self.include_superseded_calls.append(include_superseded)
        self.as_of_calls.append(as_of)
        return "ok"

    async def search_text(
        self,
        *,
        query: str,
        limit: int,
        workspace_id: Any = None,
        document_id: Any = None,
        include_superseded: bool = False,
        as_of: date | None = None,
        start_index: int = 1,
        citations: Any = None,
    ) -> str:
        del workspace_id, start_index, citations
        self.text_queries.append((query, limit, document_id))
        self.text_include_superseded.append(include_superseded)
        self.text_as_of_calls.append(as_of)
        return "ok"

    async def list_workspaces(self) -> str:
        self.workspaces_called = True
        return "ok"

    async def get_document_outline(
        self, *, document_id: Any, workspace_id: Any, limit: int = 200
    ) -> str:
        self.outlines.append((document_id, workspace_id, limit))
        return "ok"

    async def describe_document(
        self, *, document_id: Any, workspace_id: Any, as_of: date | None = None
    ) -> str:
        self.described.append((document_id, workspace_id, as_of))
        return "ok"


async def test_search_limit_defaults_to_the_configured_value_and_is_clamped() -> None:
    kit: Any = _LimitRecordingKit()
    await _execute_tool(kit, "search_context", {"query": "revenue"})
    await _execute_tool(kit, "search_context", {"query": "revenue", "limit": 500})
    await _execute_tool(kit, "search_context", {"query": "revenue", "limit": 0})
    assert kit.limits == [3, MAX_SEARCH_LIMIT, 1]


async def test_search_min_score_is_optional_and_clamped() -> None:
    kit: Any = _LimitRecordingKit()
    await _execute_tool(kit, "search_context", {"query": "revenue"})
    await _execute_tool(kit, "search_context", {"query": "revenue", "min_score": 0.8})
    await _execute_tool(kit, "search_context", {"query": "revenue", "min_score": 5})
    await _execute_tool(kit, "search_context", {"query": "revenue", "min_score": -5})
    assert kit.min_scores == [None, 0.8, 1.0, -1.0]


async def test_search_document_id_is_passed_through() -> None:
    kit: Any = _LimitRecordingKit()
    document_id = uuid4()
    await _execute_tool(
        kit,
        "search_context",
        {"query": "revenue", "document_id": str(document_id)},
    )
    await _execute_tool(kit, "search_context", {"query": "revenue"})
    assert kit.document_ids == [document_id, None]


async def test_the_new_tools_dispatch_with_clamped_arguments() -> None:
    kit: Any = _LimitRecordingKit()
    document_id = uuid4()
    workspace_id = uuid4()

    await _execute_tool(kit, "search_text", {"query": "Pasal 7", "limit": 500})
    await _execute_tool(kit, "search_text", {"query": "Pasal 7"})
    await _execute_tool(kit, "list_workspaces", {})
    await _execute_tool(
        kit,
        "get_document_outline",
        {
            "document_id": str(document_id),
            "workspace_id": str(workspace_id),
            "limit": 900,
        },
    )
    await _execute_tool(
        kit,
        "describe_document",
        {"document_id": str(document_id), "workspace_id": str(workspace_id)},
    )

    assert [entry[1] for entry in kit.text_queries] == [MAX_SEARCH_LIMIT, 3]
    assert kit.workspaces_called is True
    assert kit.outlines == [(document_id, workspace_id, 500)]
    assert kit.described == [(document_id, workspace_id, None)]


def test_document_tools_accept_document_id_without_a_workspace() -> None:
    specs = _tool_specs(row_queries=False)
    by_name = {spec["function"]["name"]: spec["function"] for spec in specs}
    for name in (
        "read_document",
        "get_document_outline",
        "describe_document",
        "list_images",
        "get_document_link",
    ):
        parameters = by_name[name]["parameters"]
        assert parameters["required"] == ["document_id"]
        assert "workspace_id" in parameters["properties"]
    assert by_name["get_image"]["parameters"]["required"] == ["document_id", "ref"]


async def test_an_outline_without_a_workspace_uses_the_whole_scope() -> None:
    kit: Any = _LimitRecordingKit()
    document_id = uuid4()

    outcome = await _execute_tool(
        kit,
        "get_document_outline",
        {"document_id": str(document_id)},
    )

    assert kit.outlines == [(document_id, None, 200)]
    assert outcome.text == "ok"


@pytest.mark.parametrize(
    ("first", "retry", "reason", "hidden"),
    [
        (
            "Net revenue rose by a tenth.",
            "Net revenue still rose by a tenth.",
            "no_citation",
            "Net revenue",
        ),
        (
            "Net revenue rose by a tenth [9].",
            "Net revenue rose by a tenth [9].",
            "invalid_citation",
            None,
        ),
    ],
)
async def test_an_ungrounded_answer_is_replaced(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
    first: str,
    retry: str,
    reason: str,
    hidden: str | None,
) -> None:
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn(),
            ChatTurn(content=first, tool_calls=[]),
            ChatTurn(content=retry, tool_calls=[]),
        ],
        message="How did revenue move?",
        workspace_id=entities.finance.id,
    )
    final = events[-1]
    assert final["type"] == "final"
    assert final["replaced"] is True
    assert final["reason"] == reason
    if hidden is not None:
        assert hidden not in final["content"]
        assert "could not verify" in final["content"]


async def test_an_answer_without_any_tool_is_replaced(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    del entities
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[ChatTurn(content="Paris is the capital of France.", tool_calls=[])],
        message="What is the capital of France?",
    )
    final = events[-1]
    assert final["type"] == "final"
    assert final["replaced"] is True
    assert final["reason"] == "no_tool"
    assert "Paris" not in final["content"]


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        (
            "Net revenue rose by a tenth.",
            "Net revenue rose by a tenth [1].",
            "How did revenue move?",
        ),
        (
            "The 2026 edition revises simplicity (see reference [42]) [1].",
            "The 2026 edition revises simplicity (reference 42) [1].",
            "What changed in the new edition?",
        ),
    ],
)
async def test_a_retried_answer_recovers(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
    first: str,
    second: str,
    message: str,
) -> None:
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn(),
            ChatTurn(content=first, tool_calls=[]),
            ChatTurn(content=second, tool_calls=[]),
        ],
        message=message,
        workspace_id=entities.finance.id,
    )
    final = events[-1]
    assert final["type"] == "final"
    assert "replaced" not in final
    assert final["content"] == second
    assert len(final["sources"]) == 1
    assert final["sources"][0]["index"] == 1


async def test_bracketed_numbers_in_code_spans_do_not_trigger_invalid_citation(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn(),
            ChatTurn(
                content=(
                    "The report indexes `items[0]` and `rows[42]` as shown [1]:\n"
                    "```python\nvalue = rows[99]\n```"
                ),
                tool_calls=[],
            ),
        ],
        message="How is revenue indexed?",
        workspace_id=entities.finance.id,
    )
    final = events[-1]
    assert final["type"] == "final"
    assert "replaced" not in final
    assert len(final["sources"]) == 1


async def test_a_not_found_answer_after_a_search_is_allowed(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[
            _search_turn(),
            ChatTurn(content="The documents do not mention that.", tool_calls=[]),
        ],
        message="What about revenue?",
        workspace_id=entities.finance.id,
    )
    final = events[-1]
    assert final["type"] == "final"
    assert "replaced" not in final
    assert final["content"] == "The documents do not mention that."


async def test_a_meta_message_is_answered_without_a_tool(
    client: httpx.AsyncClient,
    entities: Any,
    runtime_env: FakeRetriever,
    db_session_factory: async_sessionmaker[AsyncSession],
    scripted_model: FakeChatProvider,
) -> None:
    del entities
    events = await _run_chat(
        client,
        db_session_factory,
        runtime_env,
        scripted_model,
        turns=[ChatTurn(content="Halo! Saya bisa mencari di dokumen workspace.", tool_calls=[])],
        message="Halo",
    )
    final = events[-1]
    assert final["type"] == "final"
    assert "replaced" not in final
    assert final["content"].startswith("Halo!")


async def test_retrieval_settings_roundtrip(
    client: httpx.AsyncClient,
    entities: Any,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.schemas import RetrievalTestResult
    from app.db.models import RetrievalSetting as Row

    del entities
    tested: list[tuple[str, str]] = []

    async def fake_test(settings: Any, provider: str, model: str) -> RetrievalTestResult:
        del settings
        tested.append((provider, model))
        return RetrievalTestResult(ok=True, model=model, latency_ms=7, score=1.5)

    monkeypatch.setattr("app.routes.admin._test_rerank", fake_test)
    headers = await _admin_headers(client)

    before = await client.get("/v1/admin/retrieval", headers=headers)
    assert before.status_code == 200, before.text
    assert before.json()["rerank_enabled"] is False
    assert before.json()["rerank_provider"] == "laya"
    assert before.json()["rerank_model"] == "laya"
    assert before.json()["rerank_blend"] == 1.0
    assert before.json()["rerank_candidates"] == 30
    assert before.json()["rerank_base_url"].startswith("http")

    response = await client.put(
        "/v1/admin/retrieval",
        json={
            "rerank_enabled": True,
            "rerank_model": "laya",
            "rerank_candidates": 30,
            "rerank_concurrency": 8,
            "rerank_min_score": None,
            "rerank_timeout_ms": 10_000,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rerank_enabled"] is True
    assert body["rerank_provider"] == "laya"
    assert body["rerank_blend"] == 1.0
    assert body["last_test_ok"] is True
    assert body["last_test_ms"] == 7
    assert body["last_test_error"] is None

    async with db_session_factory() as session:
        row = await session.get(Row, 1)
    assert row is not None
    assert row.rerank_enabled is True
    assert row.rerank_provider == "laya"
    assert row.rerank_blend == 1.0
    assert row.rerank_concurrency == 8

    response = await client.put(
        "/v1/admin/retrieval",
        json={
            "rerank_enabled": True,
            "rerank_provider": "bge",
            "rerank_model": "bge-reranker-v2-m3",
            "rerank_blend": 0.3,
            "rerank_candidates": 30,
            "rerank_concurrency": 8,
            "rerank_min_score": None,
            "rerank_timeout_ms": 10_000,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rerank_provider"] == "bge"
    assert body["rerank_blend"] == 0.3
    assert tested == [("laya", "laya"), ("bge", "bge-reranker-v2-m3")]

    async with db_session_factory() as session:
        row = await session.get(Row, 1)
    assert row is not None
    assert row.rerank_provider == "bge"
    assert row.rerank_blend == 0.3


async def test_include_superseded_dispatches_to_search_tools() -> None:
    kit: Any = _LimitRecordingKit()
    await _execute_tool(kit, "search_context", {"query": "policy"})
    await _execute_tool(kit, "search_context", {"query": "policy", "include_superseded": True})
    await _execute_tool(kit, "search_text", {"query": "Pasal 7"})
    await _execute_tool(kit, "search_text", {"query": "Pasal 7", "include_superseded": True})

    assert kit.include_superseded_calls == [False, True]
    assert kit.text_include_superseded == [False, True]


# --- agent-domain regressions folded from tests/test_bughunt_regressions.py ---


def test_bool_argument_parses_strings_strictly() -> None:
    assert _bool_argument({}, "include_superseded", False) is False
    assert _bool_argument({"include_superseded": "false"}, "include_superseded") is False
    assert _bool_argument({"include_superseded": "FALSE"}, "include_superseded") is False
    assert _bool_argument({"include_superseded": "0"}, "include_superseded") is False
    assert _bool_argument({"include_superseded": "true"}, "include_superseded") is True
    assert _bool_argument({"include_superseded": True}, "include_superseded") is True
    with pytest.raises(ToolRejection):
        _bool_argument({"include_superseded": "maybe"}, "include_superseded")


def test_grounding_failure_visual_citations_and_dangling_empty_served() -> None:
    served = [
        make_served_source(
            index=1,
            filename="report.pdf",
            ordinal=0,
            section_path=["Summary"],
            page_numbers=[1],
        )
    ]
    assert (
        _grounding_failure(
            "See the chart above.",
            served,
            ["search_context", "create_visual"],
            "Show me revenue",
            visuals=[{"id": "vis-1", "citations": [1]}],
        )
        is None
    )
    assert (
        _grounding_failure(
            "There are 12 documents [5].",
            [],
            ["find_documents"],
            "How many documents?",
        )
        == "invalid_citation"
    )
