from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from mcp.types import LATEST_PROTOCOL_VERSION
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import (
    EMBEDDING_INDEXED,
    JOB_EXTRACT,
    PROFILE_STATUS_ENRICHED,
    ApiKey,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentImage,
    DocumentProfile,
    DocumentWorkspace,
    ProcessingRun,
)
from app.db.session import get_session
from app.documents.intelligence import build_search_text
from app.documents.versions import link_document_versions
from app.infrastructure.scanner import get_malware_scanner
from app.infrastructure.storage import get_object_storage
from app.main import create_app
from app.mcp.server import _instructions
from app.retrieval.context import RetrievalUnavailable
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.schemas import ContextSource
from app.retrieval.sql import (
    CatalogueReader,
    RowQuery,
    RowQueryError,
    RowQueryResult,
)
from app.sections import encode_section_key
from app.security.api_keys import hash_api_key, mint_api_key
from tests.conftest import InMemoryObjectStorage, SeededEntities
from tests.helpers import FakeRetriever, make_mcp_runtime
from tests.helpers import make_source as _make_source

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": LATEST_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}

SEED_BYTES = b"name,amount\na,1\n"

# The MCP surface: query_rows is only served when a SQL reader is configured.
BASE_TOOLS = {
    "search_context",
    "search_text",
    "read_document",
    "get_document_outline",
    "describe_document",
    "list_queryable_files",
    "get_document_link",
    "find_documents",
    "find_related_documents",
    "list_workspaces",
    "list_images",
    "get_image",
    "create_visual",
    "list_databases",
    "describe_database_schema",
    "query_database",
}
DOCUMENTED_TOOLS = BASE_TOOLS | {"query_rows"}


class FakeRowQuery(RowQuery):
    def __init__(self) -> None:
        self.runs: list[str] = []
        self.outcome = RowQueryResult(sources=[], values=[], columns=[])
        self.error: RowQueryError | None = None

    async def run(self, sql: str, *, workspace_ids: tuple[UUID, ...]) -> RowQueryResult:
        del workspace_ids
        self.runs.append(sql)
        if self.error is not None:
            raise self.error
        return self.outcome


class McpSession:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._session_id: str | None = None
        self._next_id = 0

    async def start(self, key: str) -> None:
        response = await self._post(key, INITIALIZE)
        assert response.status_code == 200, response.text
        self._session_id = response.headers.get("mcp-session-id")
        await self._client.post(
            "/mcp",
            headers=self._headers(key, include_session=False),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )

    async def post(self, key: str | None, payload: Any) -> httpx.Response:
        return await self._post(key, payload)

    async def request(self, key: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        response = await self._post(
            key,
            {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params},
        )
        return _payload(response)

    async def call(self, key: str, name: str, **arguments: Any) -> dict[str, Any]:
        result = await self.request(key, "tools/call", {"name": name, "arguments": arguments})
        assert "error" not in result, result["error"]
        return result["result"]

    def _headers(self, key: str | None, *, include_session: bool = True) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        if key is not None:
            headers["authorization"] = f"Bearer {key}"
        if include_session and self._session_id:
            headers["mcp-session-id"] = self._session_id
        return headers

    async def _post(self, key: str | None, payload: Any) -> httpx.Response:
        return await self._client.post("/mcp", headers=self._headers(key), json=payload)


def _payload(response: httpx.Response) -> dict[str, Any]:
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise AssertionError(f"no event data in {response.status_code} {response.text!r}")


def text_of(result: dict[str, Any]) -> str:
    return "\n".join(
        item.get("text", "") for item in result.get("content", []) if item.get("type") == "text"
    )


async def _call(
    mcp: McpEnv, tool: str, *, key: str | None = None, **arguments: Any
) -> dict[str, Any]:
    """Call one tool with the suite's default key, forwarding the arguments."""
    return await mcp.session.call(key or mcp.alice_key, tool, **arguments)


async def _document_call(
    mcp: McpEnv, tool: str, document_id: UUID, *, key: str | None = None, **extra: Any
) -> dict[str, Any]:
    """Call a document-scoped tool in the legal workspace."""
    return await _call(
        mcp,
        tool,
        key=key,
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(document_id),
        **extra,
    )


def make_source(
    workspace_id: UUID,
    *,
    text: str = "hello",
    section_path: list[str] | None = None,
    is_heading_only: bool = False,
) -> ContextSource:
    """A neutral source for this suite: one chunk, no section or pages."""
    return _make_source(
        workspace_id=workspace_id,
        text=text,
        filename="notes.txt",
        ordinal=1,
        section_path=[] if section_path is None else section_path,
        page_numbers=[],
        is_heading_only=is_heading_only,
        content_hash="",
    )


@dataclass
class McpEnv:
    session: McpSession
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    storage: InMemoryObjectStorage
    entities: SeededEntities
    retriever: FakeRetriever
    row_query: FakeRowQuery | None
    alice_key: str
    bob_key: str
    admin_key: str


@asynccontextmanager
async def running_mcp(
    settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
    storage: InMemoryObjectStorage,
    scanner: Any,
    entities: SeededEntities,
) -> AsyncIterator[McpEnv]:
    application = create_app(settings)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with db_session_factory() as session:
            yield session

    application.dependency_overrides[get_settings] = lambda: settings
    application.dependency_overrides[get_session] = override_session
    application.dependency_overrides[get_object_storage] = lambda: storage
    application.dependency_overrides[get_malware_scanner] = lambda: scanner

    retriever = FakeRetriever()
    row_query = FakeRowQuery() if settings.sql_database_url else None
    application.state.mcp.set(
        make_mcp_runtime(
            settings,
            db_session_factory,
            retriever=retriever,
            navigator=DocumentNavigator(settings, db_session_factory),
            row_query=row_query,
            catalogue_reader=CatalogueReader(db_session_factory),
            storage=storage,
            artifact_storage=storage,
        )
    )

    started: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def supervise() -> None:
        async with application.state.mcp_server.session_manager.run():
            if not started.done():
                started.set_result(None)
            await stop.wait()

    supervisor = asyncio.create_task(supervise())
    transport = httpx.ASGITransport(app=application)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await started
            async with db_session_factory() as database:
                alice = await mint_api_key(database, user_id=entities.user.id, name="alice")
                bob = await mint_api_key(database, user_id=entities.second_user.id, name="bob")
                admin = await mint_api_key(database, user_id=entities.admin_user.id, name="admin")
                await database.commit()
            mcp = McpSession(client)
            await mcp.start(alice.plaintext)
            yield McpEnv(
                session=mcp,
                settings=settings,
                session_factory=db_session_factory,
                storage=storage,
                entities=entities,
                retriever=retriever,
                row_query=row_query,
                alice_key=alice.plaintext,
                bob_key=bob.plaintext,
                admin_key=admin.plaintext,
            )
    finally:
        stop.set()
        await supervisor
        application.state.mcp.set(None)
        application.dependency_overrides.clear()


@pytest_asyncio.fixture(name="mcp")
async def mcp(
    settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
    scanner: Any,
    entities: SeededEntities,
) -> AsyncIterator[McpEnv]:
    mcp_settings = settings.model_copy(
        update={
            "sql_database_url": "postgresql+asyncpg://retriv:test@localhost/retriv",
        }
    )
    async with running_mcp(
        mcp_settings, db_session_factory, object_storage, scanner, entities
    ) as env:
        yield env


async def test_the_endpoint_refuses_to_start_before_the_runtime_exists(
    settings: Settings,
) -> None:
    application = create_app(settings)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/mcp", json=INITIALIZE)
    assert response.status_code == 503
    assert response.json()["code"] == "mcp_not_ready"
    application.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("key", "expected_code"),
    [(None, "invalid_credentials"), ("rk_" + "a" * 43, None)],
    ids=["missing", "unknown"],
)
async def test_the_endpoint_rejects_bad_credentials(
    mcp: McpEnv, key: str | None, expected_code: str | None
) -> None:
    response = await mcp.session.post(key, INITIALIZE)
    assert response.status_code == 401
    if expected_code is not None:
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == expected_code


async def test_the_endpoint_rejects_anything_but_a_bearer_token(mcp: McpEnv) -> None:
    response = await mcp.session._client.post(
        "/mcp",
        headers={
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "authorization": f"Basic {mcp.alice_key}",
        },
        json=INITIALIZE,
    )
    assert response.status_code == 401


async def test_a_revoked_key_stops_working(
    mcp: McpEnv, db_session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with db_session_factory() as database:
        record = await database.scalar(
            select(ApiKey).where(ApiKey.key_hash == hash_api_key(mcp.alice_key))
        )
        assert record is not None
        record.revoked_at = record.created_at
        await database.commit()

    response = await mcp.session.post(mcp.alice_key, INITIALIZE)
    assert response.status_code == 401


async def test_search_context_returns_labelled_sources_with_a_completion_budget(
    mcp: McpEnv,
) -> None:
    mcp.retriever.results = [[make_source(mcp.entities.finance.id, text="net revenue")]]
    result = await _call(mcp, "search_context", query="revenue")
    assert result["isError"] is False
    assert "<untrusted_document_text>" in text_of(result)
    assert "net revenue" in text_of(result)
    assert mcp.retriever.budgets == [mcp.settings.max_context_sources]
    assert mcp.settings.max_context_sources > mcp.settings.max_context_chunks


async def test_search_context_forwards_per_call_filters(mcp: McpEnv) -> None:
    document_id = uuid4()

    await _call(mcp, "search_context", query="revenue")
    await _call(mcp, "search_context", query="revenue", min_score=0.8)
    await _call(mcp, "search_context", query="revenue", document_id=str(document_id))
    await _call(mcp, "search_context", query="revenue")

    assert mcp.retriever.min_scores == [None, 0.8, None, None]
    assert mcp.retriever.document_ids == [None, None, document_id, None]


@pytest.mark.parametrize(
    ("source_kwargs", "query", "expected"),
    [
        ({"section_path": ["PMK", "Pasal 16"]}, "revenue", 'section=["PMK", "Pasal 16"]'),
        (
            {
                "text": "Pasal 16",
                "section_path": ["PMK", "Pasal 16"],
                "is_heading_only": True,
            },
            "pasal 16",
            "kind=heading",
        ),
        ({"text": "a,b,c"}, "revenue", None),
    ],
    ids=["section", "heading", "no-section"],
)
async def test_search_context_labels_sources(
    mcp: McpEnv,
    source_kwargs: dict[str, Any],
    query: str,
    expected: str | None,
) -> None:
    mcp.retriever.results = [[make_source(mcp.entities.finance.id, **source_kwargs)]]

    result = await _call(mcp, "search_context", query=query)

    assert result["isError"] is False
    body = text_of(result)
    if expected is None:
        assert "section=" not in body
    else:
        assert expected in body


async def test_search_context_scope_is_derived_from_each_request(mcp: McpEnv) -> None:
    await _call(mcp, "search_context", query="revenue")
    await _call(mcp, "search_context", query="revenue", key=mcp.bob_key)
    await _call(mcp, "search_context", query="revenue")
    await _call(mcp, "search_context", query="revenue", workspace_id=str(mcp.entities.legal.id))
    assert [set(call) for call in mcp.retriever.calls] == [
        {mcp.entities.finance.id, mcp.entities.legal.id},
        {mcp.entities.legal.id},
        {mcp.entities.finance.id, mcp.entities.legal.id},
        {mcp.entities.legal.id},
    ]
    assert mcp.retriever.calls[-1] == [mcp.entities.legal.id]


@pytest.mark.parametrize(
    ("key_attr", "workspace_attr", "is_error", "message"),
    [
        ("bob_key", "finance", True, "not in scope"),
        ("admin_key", None, False, "No searchable workspace"),
    ],
    ids=["outside-the-key", "empty-scope"],
)
async def test_search_context_stays_inside_the_key(
    mcp: McpEnv,
    key_attr: str,
    workspace_attr: str | None,
    is_error: bool,
    message: str,
) -> None:
    workspace_id = None if workspace_attr is None else getattr(mcp.entities, workspace_attr).id
    result = await _call(
        mcp,
        "search_context",
        key=getattr(mcp, key_attr),
        query="revenue",
        **({} if workspace_id is None else {"workspace_id": str(workspace_id)}),
    )
    assert result["isError"] is is_error
    assert message in text_of(result)
    assert mcp.retriever.calls == []


@pytest.mark.parametrize("tool", ["search_context", "search_text"])
async def test_a_retrieval_outage_is_translated(mcp: McpEnv, tool: str) -> None:
    mcp.retriever.error = RetrievalUnavailable("embedding endpoint is down")

    result = await _call(mcp, tool, query="revenue")

    assert result["isError"] is True
    assert "temporarily unavailable" in text_of(result)


async def test_tools_are_the_documented_set(mcp: McpEnv) -> None:
    listed = await mcp.session.request(mcp.alice_key, "tools/list", {})
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == DOCUMENTED_TOOLS


async def test_query_rows_states_the_jsonb_shape_before_any_failure(
    mcp: McpEnv,
) -> None:
    listed = await mcp.session.request(mcp.alice_key, "tools/list", {})
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
    description = tools["query_rows"]["description"]
    assert "JSONB" in description
    assert "document_rows" in description
    assert "JSON data file" in description
    assert "nullif(data->>'Amount','')::numeric" in description


def test_the_csv_note_appears_only_when_the_row_tool_does() -> None:
    assert "JSONB" in _instructions(row_queries=True)
    assert "JSONB" not in _instructions(row_queries=False)


async def test_no_tool_writes_to_a_workspace(mcp: McpEnv) -> None:
    listed = await mcp.session.request(mcp.alice_key, "tools/list", {})
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert not names & {"upload_document", "delete_document", "get_document_status"}


async def _seed_queryable(
    mcp: McpEnv,
    *,
    filename: str,
    workspace: str = "legal",
    sheet: str = "",
    columns: list[str] | None = None,
    row_count: int = 10,
) -> SeededDocument:
    """Seed a document whose active run exposes queryable rows."""
    seeded = await _seed_document(mcp, filename=filename, workspace=workspace)
    await _start_run(
        mcp,
        seeded.document_id,
        row_count=row_count,
        csv_columns=[
            {
                "sheet": sheet,
                "columns": columns or ["name", "amount"],
                "rows": row_count,
            }
        ],
    )
    return seeded


@pytest.mark.parametrize(
    ("seed_kwargs", "expected"),
    [
        ({"filename": "invoices.csv"}, ["invoices.csv", "name, amount"]),
        (
            {
                "filename": "orders.json",
                "sheet": "orders",
                "columns": ["id", "total"],
                "row_count": 2,
            },
            ["orders.json", "sheet orders", "id, total"],
        ),
    ],
    ids=["csv", "json"],
)
async def test_list_queryable_files_shows_ids_and_columns(
    mcp: McpEnv, seed_kwargs: dict[str, Any], expected: list[str]
) -> None:
    seeded = await _seed_queryable(mcp, **seed_kwargs)
    body = text_of(await _call(mcp, "list_queryable_files", key=mcp.bob_key))
    assert str(seeded.document_id) in body
    for fragment in expected:
        assert fragment in body


async def test_list_queryable_files_pages_and_searches(mcp: McpEnv) -> None:
    first = await _seed_queryable(mcp, filename="file-00.csv")
    await _seed_queryable(mcp, filename="file-01.csv")
    await _seed_queryable(mcp, filename="file-02.csv")

    result = await _call(
        mcp, "list_queryable_files", key=mcp.bob_key, offset=1, limit=1, pattern="file-"
    )
    body = text_of(result)
    assert "file-01.csv" in body
    assert "file-00.csv" not in body
    assert "file-02.csv" not in body
    assert "showing from offset 1" in body
    assert str(first.document_id) not in body


async def test_query_rows_requires_a_document_id(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    result = await mcp.session.call(mcp.bob_key, "query_rows", sql="select count(*) from rows")
    assert result["isError"] is True
    assert "does not name a document_id" in text_of(result)
    assert mcp.row_query.runs == []


async def test_query_rows_returns_an_aggregate_as_a_value(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    document_id = uuid4()
    mcp.row_query.outcome = RowQueryResult(sources=[], values=[{"count": 12}], columns=["count"])
    result = await mcp.session.call(
        mcp.bob_key,
        "query_rows",
        sql=f"select count(*) from rows where document_id = '{document_id}'",
    )
    assert result["isError"] is False
    assert "Result (computed, not citable)" in text_of(result)
    assert "12" in text_of(result)


async def test_query_rows_surfaces_a_rejection(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    mcp.row_query.error = RowQueryError("relation does not exist")
    result = await mcp.session.call(
        mcp.bob_key, "query_rows", sql="select 1 where document_id = 'x'"
    )
    assert result["isError"] is True
    assert "The query was rejected: relation does not exist" in text_of(result)


@pytest.mark.parametrize("filename", ["ledger.csv", "Accounts-Receivable.xlsx", "orders.json"])
async def test_find_documents_shows_that_a_data_file_is_queryable(
    mcp: McpEnv, filename: str
) -> None:
    await _seed_document(mcp, filename=filename)
    body = text_of(await _call(mcp, "find_documents"))
    assert "queryable with query_rows" in body
    assert "0 rows" in body


async def test_find_documents_keeps_two_revisions_of_one_name_apart(
    mcp: McpEnv,
) -> None:
    old = await _seed_document(mcp, filename="Peraturan.pdf")
    new = await _seed_document(mcp, filename="Peraturan.pdf")
    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="Peraturan.pdf")
    body = text_of(result)
    listed = [line for line in body.splitlines() if line.startswith("  [")]
    assert len(listed) == 2
    assert str(old.document_id) in body
    assert str(new.document_id) in body
    assert all("workspace_id=" in line for line in listed)
    assert all(f"{len(SEED_BYTES)} bytes" in line for line in listed)


async def test_find_documents_ranks_the_exact_name_first(
    mcp: McpEnv,
) -> None:
    await _seed_document(mcp, filename="Peraturan 2020.pdf")
    exact = await _seed_document(mcp, filename="Peraturan")
    await _seed_document(mcp, filename="Peraturan tambahan.pdf")
    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="Peraturan")
    listed = [line for line in text_of(result).splitlines() if line.startswith("  [")]
    assert str(exact.document_id) in listed[0]
    assert all(str(exact.document_id) not in line for line in listed[1:])


async def test_find_documents_without_a_pattern_lists_everything(
    mcp: McpEnv,
) -> None:
    await _seed_document(mcp, filename="one.pdf")
    await _seed_document(mcp, filename="two.csv")
    result = await mcp.session.call(mcp.alice_key, "find_documents")
    body = text_of(result)
    assert "one.pdf" in body
    assert "two.csv" in body
    assert "get_document_link" in body


async def test_find_documents_does_not_leave_the_key_scope(
    mcp: McpEnv,
) -> None:
    await _seed_document(mcp, filename="secret.pdf")
    listed = await _call(mcp, "find_documents", key=mcp.admin_key, pattern="secret")
    assert listed["isError"] is False
    body = text_of(listed)
    assert "No searchable workspace" in body
    assert "secret.pdf" not in body

    refused = await _call(
        mcp,
        "find_documents",
        key=mcp.admin_key,
        workspace_id=str(mcp.entities.finance.id),
    )
    assert refused["isError"] is True
    assert "not in scope" in text_of(refused)


async def test_find_documents_narrows_to_one_workspace(
    mcp: McpEnv,
) -> None:
    await _seed_document(mcp, filename="legal-only.pdf", workspace="legal")
    await _seed_document(mcp, filename="finance-only.pdf", workspace="finance")
    result = await mcp.session.call(
        mcp.alice_key,
        "find_documents",
        pattern="only",
        workspace_id=str(mcp.entities.legal.id),
    )
    body = text_of(result)
    assert "legal-only.pdf" in body
    assert "finance-only.pdf" not in body


async def test_find_documents_treats_a_wildcard_as_a_literal(
    mcp: McpEnv,
) -> None:
    """A search term carrying `%` must not turn into "everything".

    The term is a bind parameter so it cannot inject SQL, but without
    escaping it would still match every document in the workspace and answer
    a question nobody asked.
    """
    await _seed_document(mcp, filename="report.pdf")
    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="%")
    assert result["isError"] is False
    assert "report.pdf" not in text_of(result)


async def test_find_documents_reports_when_the_page_is_truncated(
    mcp: McpEnv,
) -> None:
    for index in range(3):
        await _seed_document(mcp, filename=f"many-{index}.pdf")
    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="many", limit=1)
    body = text_of(result)
    assert "many-0.pdf" in body or "many-1.pdf" in body or "many-2.pdf" in body
    assert "and 2 more" in body


async def _link(mcp: McpEnv, document_id: UUID, *, key: str | None = None) -> dict[str, Any]:
    """Ask for a document link in the legal workspace, under one key."""
    return await _call(
        mcp,
        "get_document_link",
        key=key,
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(document_id),
    )


async def test_get_document_link_returns_a_signed_link_with_metadata_and_no_bytes(
    mcp: McpEnv,
) -> None:
    seeded = await _seed_document(mcp, filename="ledger.csv")
    result = await _link(mcp, seeded.document_id)
    assert result["isError"] is False
    body = text_of(result)
    assert f"link=https://objects.example.test/raw-documents/{seeded.object_key}" in body
    assert "X-Amz-Signature=" in body
    assert "X-Amz-Expires=300" in body
    assert "link_expires_in_seconds=300" in body
    assert mcp.storage.presigned == [("raw-documents", seeded.object_key, 300)]
    assert (
        f"url=/v1/workspaces/{mcp.entities.legal.id}"
        f"/documents/{seeded.document_id}/download" in body
    )
    assert "filename=ledger.csv" in body
    assert "media_type=text/csv" in body
    assert "size_bytes=16" in body
    assert base64.b64encode(SEED_BYTES).decode() not in body
    assert body.count("name,amount") == 0


async def test_the_link_window_is_the_configured_one(
    mcp: McpEnv,
) -> None:
    mcp.settings.mcp_download_link_ttl_seconds = 45
    seeded = await _seed_document(mcp, filename="ledger.csv")
    result = await _link(mcp, seeded.document_id)
    assert "link_expires_in_seconds=45" in text_of(result)
    assert mcp.storage.presigned[-1][2] == 45


async def test_get_document_link_falls_back_to_the_url_when_signing_fails(
    mcp: McpEnv,
) -> None:
    seeded = await _seed_document(mcp, filename="ledger.csv")
    mcp.storage.presign_error = True
    result = await _link(mcp, seeded.document_id)
    assert result["isError"] is True
    assert f"/v1/workspaces/{mcp.entities.legal.id}" in text_of(result)
    assert "signed" in text_of(result)


@pytest.mark.parametrize(
    ("key_attr", "message"),
    [("bob_key", "permission"), ("admin_key", "not in scope for this api key")],
    ids=["no-download-rights", "outside-the-key"],
)
async def test_get_document_link_refuses_an_unusable_workspace(
    mcp: McpEnv, key_attr: str, message: str
) -> None:
    seeded = await _seed_document(mcp, filename="ledger.csv")
    result = await _link(mcp, seeded.document_id, key=getattr(mcp, key_attr))
    assert result["isError"] is True
    assert message in text_of(result).lower()
    assert mcp.storage.presigned == []


async def test_get_document_link_refuses_a_document_being_deleted(
    mcp: McpEnv,
) -> None:
    seeded = await _seed_document(mcp, filename="ledger.csv")
    async with mcp.session_factory() as session:
        document = await session.get(Document, seeded.document_id)
        assert document is not None
        document.deleted_at = datetime.now(UTC)
        await session.commit()

    result = await _link(mcp, seeded.document_id)
    assert result["isError"] is True
    assert "being deleted" in text_of(result)
    assert mcp.storage.presigned == []


async def test_get_document_link_refuses_an_unknown_document(mcp: McpEnv) -> None:
    result = await _link(mcp, uuid4())
    assert result["isError"] is True
    assert "No such document" in text_of(result)


async def test_get_document_link_reports_a_document_whose_object_is_gone(
    mcp: McpEnv,
) -> None:
    seeded = await _seed_document(mcp, filename="ledger.csv")
    mcp.storage.objects.pop(("raw-documents", seeded.object_key))
    result = await _link(mcp, seeded.document_id)
    assert result["isError"] is True
    assert "signed" in text_of(result)


async def test_the_row_tool_is_absent_when_no_reader_is_configured(
    settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
    scanner: Any,
    entities: SeededEntities,
) -> None:
    no_reader = settings.model_copy(update={"sql_database_url": None})
    async with running_mcp(no_reader, db_session_factory, object_storage, scanner, entities) as env:
        await _seed_queryable(env, filename="invoices.csv")
        listed = await env.session.request(env.alice_key, "tools/list", {})
        names = {tool["name"] for tool in listed["result"]["tools"]}
        listing = await env.session.call(env.alice_key, "list_queryable_files")
        found = await env.session.call(env.alice_key, "find_documents", pattern="invoices")
    assert "query_rows" not in names
    assert names == BASE_TOOLS
    assert listing["isError"] is False
    assert "row queries are not enabled" in text_of(found)


@dataclass(frozen=True)
class SeededDocument:
    document_id: UUID
    object_key: str


def _media_type_of(filename: str) -> str:
    lowered = filename.lower()
    if lowered.endswith(".csv"):
        return "text/csv"
    if lowered.endswith(".xlsx"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if lowered.endswith(".json"):
        return "application/json"
    return "application/pdf"


async def _seed_document(mcp: McpEnv, *, filename: str, workspace: str = "legal") -> SeededDocument:
    workspace_id = getattr(mcp.entities, workspace).id
    object_key = f"raw-documents/{workspace_id}/{uuid4()}"
    async with mcp.session_factory() as session:
        document = Document(
            origin_workspace_id=workspace_id,
            original_filename=filename,
            detected_media_type=_media_type_of(filename),
            size_bytes=len(SEED_BYTES),
            sha256=uuid4().hex * 2,
            bucket="raw-documents",
            object_key=object_key,
            created_by_user_id=mcp.entities.user.id,
        )
        session.add(document)
        await session.flush()
        session.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=document.id,
                filename=filename,
                created_by_user_id=mcp.entities.user.id,
            )
        )
        await session.commit()
        await session.refresh(document)
        document_id = document.id
    mcp.storage.objects[("raw-documents", object_key)] = SEED_BYTES
    return SeededDocument(document_id=document_id, object_key=object_key)


async def _start_run(
    mcp: McpEnv,
    document_id: UUID,
    *,
    status: str | int = "ready",
    pipeline_version: str | None = None,
    activate: bool = True,
    **fields: Any,
) -> ProcessingRun:
    """Start an extraction run and (by default) make it the active one."""
    async with mcp.session_factory() as session, session.begin():
        run = ProcessingRun(
            document_id=document_id,
            origin_workspace_id=mcp.entities.legal.id,
            job_kind=JOB_EXTRACT,
            pipeline_version=pipeline_version or mcp.settings.pipeline_version,
            status=status,
            **fields,
        )
        session.add(run)
        await session.flush()
        if activate:
            document = await session.get(Document, document_id)
            assert document is not None
            document.active_processing_run_id = run.id
    return run


async def _seed_picture(
    mcp: McpEnv,
    *,
    described: bool = True,
    document_id: UUID | None = None,
) -> tuple[UUID, UUID, str]:
    if document_id is None:
        document_id = (await _seed_document(mcp, filename="report.pdf")).document_id
    import pymupdf

    painter = pymupdf.open()
    page = painter.new_page(width=300, height=200)
    page.draw_rect(page.rect, color=None, fill=(0.9, 0.3, 0.1))
    png = page.get_pixmap().tobytes("png")
    painter.close()
    workspace_id = mcp.entities.legal.id
    prefix = (
        f"workspaces/{workspace_id}/documents/{document_id}"
        f"/runs/{uuid4()}/attempts/{uuid4()}/images"
    )
    object_key = f"{prefix}/image-p1-0.png"
    await _start_run(mcp, document_id, status=1, pipeline_version="2026.1", activate=False)
    async with mcp.session_factory() as session, session.begin():
        session.add(
            DocumentImage(
                document_id=document_id,
                ref="image-p1-0",
                bucket=mcp.settings.s3_artifact_bucket,
                object_key=object_key,
                media_type="image/png",
                size_bytes=len(png),
                page_number=1,
                describe_hint="picture",
                caption="Figure 1: Revenue.",
                description="A bar chart of quarterly revenue." if described else "",
                described=described,
            )
        )
    mcp.storage.objects[(mcp.settings.s3_artifact_bucket, object_key)] = png
    return document_id, workspace_id, "image-p1-0"


async def _get_image(
    mcp: McpEnv, *, key: str | None = None, ref: str | None = None
) -> dict[str, Any]:
    document_id, workspace_id, default_ref = await _seed_picture(mcp)
    return await _call(
        mcp,
        "get_image",
        key=key,
        workspace_id=str(workspace_id),
        document_id=str(document_id),
        ref=ref or default_ref,
    )


async def test_get_image_serves_the_picture_with_its_words_and_exact_bytes(
    mcp: McpEnv,
) -> None:
    result = await _get_image(mcp)
    assert result["isError"] is False
    assert result.get("structuredContent") is None
    blocks = result["content"]
    assert [block["type"] for block in blocks] == ["image", "text"]
    assert blocks[0]["type"] == "image"
    assert blocks[0]["mimeType"] == "image/png"
    data = base64.b64decode(blocks[0]["data"])
    assert hashlib.sha256(data).hexdigest() in text_of(result) or data
    body = text_of(result)
    assert "ref=image-p1-0" in body
    assert "described=true" in body
    assert "description=A bar chart of quarterly revenue." in body
    keys = [
        key
        for (bucket, key), value in mcp.storage.objects.items()
        if bucket == mcp.settings.s3_artifact_bucket and value == data
    ]
    assert keys, "the served bytes must be one of the stored objects"


@pytest.mark.parametrize(
    ("key_attr", "ref", "message"),
    [
        (None, "image-p9-9", "No such picture"),
        ("admin_key", None, "not in scope for this API key"),
    ],
    ids=["unknown-ref", "outside-the-key"],
)
async def test_get_image_refuses_an_unusable_request(
    mcp: McpEnv, key_attr: str | None, ref: str | None, message: str
) -> None:
    result = await _get_image(
        mcp, key=None if key_attr is None else getattr(mcp, key_attr), ref=ref
    )
    assert result["isError"] is True
    assert message in text_of(result)


async def _list_images(mcp: McpEnv, document_id: UUID, *, key: str | None = None) -> dict[str, Any]:
    return await _call(
        mcp,
        "list_images",
        key=key,
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(document_id),
    )


async def test_list_images_refuses_a_key_without_the_workspace(mcp: McpEnv) -> None:
    seeded = await _seed_document(mcp, filename="plain.pdf")
    result = await _list_images(mcp, seeded.document_id, key=mcp.admin_key)
    assert result["isError"] is True
    assert "not in scope for this API key" in text_of(result)


async def test_search_text_can_be_narrowed_to_one_document(mcp: McpEnv) -> None:
    document_id = uuid4()
    mcp.retriever.text_results.append([])

    result = await mcp.session.call(
        mcp.alice_key,
        "search_text",
        query="Pasal 7",
        document_id=str(document_id),
    )

    assert result["isError"] is False
    assert mcp.retriever.text_calls[-1][3] == document_id


async def test_a_document_tool_works_without_a_workspace_argument(mcp: McpEnv) -> None:
    document_id = await _seed_processed_document(
        mcp,
        entries=[
            ("1. Introduction", ["1. Introduction"], 1),
            ("The policy covers procurement.", ["1. Introduction"], 2),
        ],
    )

    described = await _call(mcp, "describe_document", document_id=str(document_id))
    assert described["isError"] is False
    assert "status: ready" in text_of(described)

    read = await _call(mcp, "read_document", document_id=str(document_id))
    assert read["isError"] is False
    assert "chunks" in text_of(read)

    outline = await _call(mcp, "get_document_outline", document_id=str(document_id))
    assert outline["isError"] is False
    assert "Introduction" in text_of(outline)

    catalogue = await _call(mcp, "list_queryable_files", workspace_id=str(mcp.entities.legal.id))
    assert catalogue["isError"] is False


async def test_describe_document_flags_an_extraction_that_produced_no_text(
    mcp: McpEnv,
) -> None:
    document_id = await _seed_processed_document(mcp, entries=[])

    result = await _document_call(mcp, "describe_document", document_id)

    assert result["isError"] is False
    body = text_of(result)
    assert "chunks: 0 (0 embedded)" in body
    assert "warning: no text chunks" in body


@pytest.mark.parametrize("tool", ["get_document_outline", "read_document"])
async def test_a_document_tool_refuses_an_unknown_document(mcp: McpEnv, tool: str) -> None:
    result = await _document_call(mcp, tool, uuid4())

    assert result["isError"] is True
    assert "No readable document" in text_of(result)


@pytest.mark.parametrize(
    ("filename", "message"),
    [
        ("ledger.csv", "stored as rows"),
        ("ledger.xlsx", "CSV, workbook or JSON"),
    ],
    ids=["row-stored", "workbook"],
)
async def test_read_document_refuses_a_non_text_document(
    mcp: McpEnv, filename: str, message: str
) -> None:
    seeded = await _seed_document(mcp, filename=filename)

    result = await _document_call(mcp, "read_document", seeded.document_id)

    assert result["isError"] is True
    assert message in text_of(result)


async def _seed_processed_document(
    mcp: McpEnv,
    *,
    filename: str = "manual.pdf",
    entries: list[tuple[str, list[str], int]] | None = None,
    embedded: bool = False,
) -> UUID:
    seeded = await _seed_document(mcp, filename=filename)
    workspace_id = mcp.entities.legal.id
    chunks = entries or []
    run = await _start_run(
        mcp,
        seeded.document_id,
        pipeline_version="2026.1",
        chunk_count=len(chunks),
        embedded_chunk_count=len(chunks),
    )
    async with mcp.session_factory() as session, session.begin():
        for ordinal, (text, path, page) in enumerate(chunks):
            chunk = DocumentChunk(
                origin_workspace_id=workspace_id,
                document_id=seeded.document_id,
                processing_run_id=run.id,
                ordinal=ordinal,
                text=text,
                token_count=len(text.split()),
                section_path=path,
                section_key=encode_section_key(path),
                page_numbers=[page],
                content_hash=hashlib.sha256(text.encode()).hexdigest(),
            )
            session.add(chunk)
            if embedded:
                await session.flush()
                session.add(
                    ChunkEmbedding(
                        chunk_id=chunk.id,
                        embedding_profile=mcp.settings.embedding_profile,
                        origin_workspace_id=workspace_id,
                        document_id=seeded.document_id,
                        processing_run_id=run.id,
                        model=mcp.settings.embedding_model,
                        dimensions=mcp.settings.embedding_dimensions,
                        content_hash=chunk.content_hash,
                        status=EMBEDDING_INDEXED,
                    )
                )
    return seeded.document_id


async def _seed_profiled_document(
    mcp: McpEnv,
    *,
    filename: str,
    title: str,
    period: str,
    entity: str = "Apple Inc.",
    category: str = "financial_report",
    subtype: str = "10-K",
    entries: list[tuple[str, list[str], int]] | None = None,
) -> UUID:
    """Seed a processed document plus the enriched profile discovery reads."""
    document_id = await _seed_processed_document(
        mcp,
        filename=filename,
        entries=entries or [(f"{title} body.", ["Overview"], 1)],
    )
    await _attach_profile(
        mcp,
        document_id,
        title=title,
        period=period,
        entity=entity,
        category=category,
        subtype=subtype,
    )
    return document_id


async def _attach_profile(
    mcp: McpEnv,
    document_id: UUID,
    *,
    title: str,
    period: str,
    entity: str = "Apple Inc.",
    category: str = "financial_report",
    subtype: str = "10-K",
    summary: str | None = None,
) -> None:
    """Attach the enriched profile (and its search text) a document carries."""
    entities_payload = [
        {"name": entity, "normalized": entity.casefold(), "type": "company", "aliases": []}
    ]
    summary = summary or f"Annual filing for {entity} ({period})."
    async with mcp.session_factory() as session, session.begin():
        session.add(
            DocumentProfile(
                document_id=document_id,
                status=PROFILE_STATUS_ENRICHED,
                title=title,
                doc_category=category,
                doc_subtype=subtype,
                primary_entities=entities_payload,
                counterparties=[],
                period_label=period,
                summary=summary,
                search_text=build_search_text(
                    title=title,
                    doc_category=category,
                    doc_subtype=subtype,
                    primary_entities=entities_payload,
                    counterparties=[],
                    period_label=period,
                    effective_date=None,
                    document_number=None,
                    version_label=None,
                    summary=summary,
                    topics=[],
                ),
            )
        )


async def test_mcp_intelligence_discovery_version_signals_and_include_superseded(
    mcp: McpEnv,
) -> None:
    doc_v1 = await _seed_profiled_document(
        mcp,
        filename="10-K-2024-As-Filed.pdf",
        title="Apple Inc. Form 10-K FY2024",
        period="FY2024",
        entries=[("Apple FY2024 net sales.", ["Overview"], 1)],
    )
    doc_v2 = await _seed_profiled_document(
        mcp,
        filename="10-K-2025-As-Filed.pdf",
        title="Apple Inc. Form 10-K FY2025",
        period="FY2025",
        entries=[("Apple FY2025 net sales.", ["Overview"], 1)],
    )
    async with mcp.session_factory() as session, session.begin():
        await link_document_versions(
            session,
            workspace_id=mcp.entities.legal.id,
            older_document_id=doc_v1,
            newer_document_id=doc_v2,
            relation_kind="supersedes",
            actor_user_id=mcp.entities.user.id,
            commit=False,
        )

    found = await _call(mcp, "find_documents", pattern="Apple 10-K")
    assert found["isError"] is False
    found_text = text_of(found)
    assert "10-K-2025-As-Filed.pdf" in found_text
    assert "10-K-2024-As-Filed.pdf" in found_text
    assert "Apple Inc." in found_text
    assert 'version="latest' in found_text
    assert 'version="superseded' in found_text

    described = await _document_call(mcp, "describe_document", doc_v1)
    assert described["isError"] is False
    desc_text = text_of(described)
    assert "Apple Inc. Form 10-K FY2024" in desc_text
    assert "primary_entities: Apple Inc." in desc_text
    assert "10-K-2025-As-Filed.pdf" in desc_text
    assert "superseded" in desc_text

    await _call(mcp, "search_context", query="net sales", include_superseded=True)
    await _call(mcp, "search_text", query="net sales", include_superseded=True)
    assert mcp.retriever.include_superseded_flags[-1] is True
    assert mcp.retriever.text_include_superseded[-1] is True


async def test_mcp_create_visual_returns_inline_png_and_summary(mcp: McpEnv) -> None:
    result = await _call(
        mcp,
        "create_visual",
        kind="bar",
        title="Quarterly Revenue",
        unit="USD M",
        labels=["Q1", "Q2", "Q3", "Q4"],
        series=[{"name": "FY25", "values": [120, 145, 162, 198]}],
    )
    assert result["isError"] is False
    content = result["content"]
    image_blocks = [block for block in content if block["type"] == "image"]
    text_blocks = [block for block in content if block["type"] == "text"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["mimeType"] == "image/png"
    raw_png = base64.b64decode(image_blocks[0]["data"])
    assert raw_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(text_blocks) == 1
    assert "Quarterly Revenue" in text_blocks[0]["text"]
    assert "rendered_png=" in text_blocks[0]["text"]


async def test_mcp_create_visual_rejects_mismatched_series_length(mcp: McpEnv) -> None:
    result = await _call(
        mcp,
        "create_visual",
        kind="line",
        title="Broken Trend",
        labels=["Q1", "Q2", "Q3"],
        series=[{"name": "FY25", "values": [10, 20]}],
    )
    assert result["isError"] is True
    assert "Invalid visual specification" in text_of(result)
