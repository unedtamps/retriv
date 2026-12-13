"""MCP protocol integration tests for structured output (issue #13).

Every test here drives the real streamable-HTTP ``/mcp`` JSON-RPC endpoint and
checks the two halves of the contract: ``tools/list`` advertises an
``outputSchema`` for each text/data tool, and ``tools/call`` returns the
existing formatted ``content`` alongside a ``structuredContent`` payload that
validates against the matching Pydantic model in :mod:`app.mcp.schemas`.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    EMBEDDING_INDEXED,
    PROFILE_STATUS_ENRICHED,
    ChunkEmbedding,
    DocumentChunk,
    DocumentImage,
    DocumentProfile,
)
from app.documents.intelligence import build_search_text
from app.documents.versions import link_document_versions
from app.mcp.schemas import (
    DescribeDocumentOutput,
    DocumentLinkOutput,
    DocumentOutlineOutput,
    FindDocumentsOutput,
    ListImagesOutput,
    ListQueryableFilesOutput,
    ListWorkspacesOutput,
    QueryRowsOutput,
    ReadDocumentOutput,
    SearchChunksOutput,
)
from app.retrieval.sql import RowQueryResult, RowResult
from tests.conftest import InMemoryObjectStorage, SeededEntities
from tests.test_mcp import (
    SEED_BYTES,
    McpEnv,
    _seed_document,
    _seed_picture,
    _seed_processed_document,
    _seed_queryable_csv,
    _seed_queryable_json,
    make_source,
    running_mcp,
    text_of,
)

TEXT_TOOLS: dict[str, type[BaseModel]] = {
    "list_workspaces": ListWorkspacesOutput,
    "find_documents": FindDocumentsOutput,
    "describe_document": DescribeDocumentOutput,
    "get_document_outline": DocumentOutlineOutput,
    "list_queryable_files": ListQueryableFilesOutput,
    "list_images": ListImagesOutput,
    "get_document_link": DocumentLinkOutput,
    "search_context": SearchChunksOutput,
    "search_text": SearchChunksOutput,
    "read_document": ReadDocumentOutput,
    "query_rows": QueryRowsOutput,
}

BINARY_TOOLS = ("get_image", "create_visual")


@pytest_asyncio.fixture
async def mcp(
    settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
    scanner: Any,
    entities: SeededEntities,
) -> AsyncIterator[McpEnv]:
    mcp_settings = settings.model_copy(
        update={"sql_database_url": "postgresql+asyncpg://retriv:test@localhost/retriv"}
    )
    async with running_mcp(
        mcp_settings, db_session_factory, object_storage, scanner, entities
    ) as env:
        yield env


# --- Dual-output helpers ----------------------------------------------------


def checked[ModelT: BaseModel](result: dict[str, Any], model: type[ModelT]) -> ModelT:
    """Assert the dual-output contract and validate the structured payload."""
    assert result["isError"] is False, text_of(result)
    assert text_of(result), "a text tool keeps its formatted text"
    raw = result.get("structuredContent")
    assert raw is not None, "the tool must return structuredContent"
    assert json.loads(json.dumps(raw)) == raw, "structuredContent must be plain JSON"
    return model.model_validate(raw)


def assert_no_structured(result: dict[str, Any]) -> None:
    assert result["isError"] is True, result
    assert result.get("structuredContent") is None


async def _seed_profiled_document(
    mcp: McpEnv,
    *,
    filename: str,
    title: str,
    period: str,
    entity: str = "Apple Inc.",
    category: str = "financial_report",
    subtype: str = "10-K",
) -> UUID:
    document_id = await _seed_processed_document(
        mcp, filename=filename, entries=[(f"{title} body.", ["Overview"], 1)]
    )
    entities_payload = [
        {"name": entity, "normalized": entity.casefold(), "type": "company", "aliases": []}
    ]
    summary = f"Annual filing for {entity} ({period})."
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
    return document_id


async def _embed_chunks(mcp: McpEnv, document_id: UUID) -> None:
    """Give a seeded document's chunks the embeddings read_document joins on."""
    async with mcp.session_factory() as session, session.begin():
        chunks = (
            await session.scalars(
                select(DocumentChunk).where(DocumentChunk.document_id == document_id)
            )
        ).all()
        for chunk in chunks:
            session.add(
                ChunkEmbedding(
                    chunk_id=chunk.id,
                    embedding_profile=mcp.settings.embedding_profile,
                    origin_workspace_id=chunk.origin_workspace_id,
                    document_id=chunk.document_id,
                    processing_run_id=chunk.processing_run_id,
                    model=mcp.settings.embedding_model,
                    dimensions=mcp.settings.embedding_dimensions,
                    content_hash=chunk.content_hash,
                    status=EMBEDDING_INDEXED,
                )
            )


async def _attach_image(mcp: McpEnv, document_id: UUID, *, described: bool) -> str:
    ref = "image-p1-0"
    async with mcp.session_factory() as session, session.begin():
        session.add(
            DocumentImage(
                document_id=document_id,
                ref=ref,
                bucket=mcp.settings.s3_artifact_bucket,
                object_key=f"workspaces/{uuid4()}/images/{ref}.png",
                media_type="image/png",
                size_bytes=123,
                page_number=1,
                describe_hint="picture",
                caption="Figure 1: Revenue.",
                description="A bar chart of quarterly revenue." if described else "",
                described=described,
            )
        )
    return ref


# --- tools/list: outputSchema advertisement ---------------------------------


async def test_every_text_tool_advertises_its_output_schema(mcp: McpEnv) -> None:
    listed = await mcp.session.request(mcp.alice_key, "tools/list", {})
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}

    assert set(TEXT_TOOLS) <= set(tools)
    for name, model in TEXT_TOOLS.items():
        schema = tools[name].get("outputSchema")
        assert schema is not None, name
        assert schema["type"] == "object", name
        assert schema["properties"], name
        assert set(schema["properties"]) == set(model.model_fields), name


async def test_binary_tools_advertise_no_output_schema(mcp: McpEnv) -> None:
    listed = await mcp.session.request(mcp.alice_key, "tools/list", {})
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}

    for name in BINARY_TOOLS:
        assert "outputSchema" not in tools[name], name


# --- list_workspaces --------------------------------------------------------


async def test_list_workspaces_returns_the_callers_workspaces(mcp: McpEnv) -> None:
    await _seed_document(mcp, filename="contract.pdf")

    result = await mcp.session.call(mcp.alice_key, "list_workspaces")
    payload = checked(result, ListWorkspacesOutput)

    by_slug = {workspace.slug: workspace for workspace in payload.workspaces}
    assert set(by_slug) == {"finance", "legal"}
    legal = by_slug["legal"]
    assert legal.workspace_id == str(mcp.entities.legal.id)
    assert legal.name == "Legal"
    assert legal.role == "owner"
    assert legal.document_count == 1
    assert by_slug["finance"].document_count == 0
    assert "Legal" in text_of(result)
    assert "(owner)" in text_of(result)


async def test_list_workspaces_is_scoped_to_the_key(mcp: McpEnv) -> None:
    result = await mcp.session.call(mcp.bob_key, "list_workspaces")
    payload = checked(result, ListWorkspacesOutput)

    assert [workspace.slug for workspace in payload.workspaces] == ["legal"]
    assert payload.workspaces[0].workspace_id == str(mcp.entities.legal.id)
    assert payload.workspaces[0].role == "viewer"
    assert "finance" not in text_of(result)


async def test_list_workspaces_reports_an_empty_scope(mcp: McpEnv) -> None:
    result = await mcp.session.call(mcp.admin_key, "list_workspaces")
    payload = checked(result, ListWorkspacesOutput)

    assert payload.workspaces == []
    assert "No workspaces are in scope" in text_of(result)


# --- find_documents --------------------------------------------------------


async def test_find_documents_reports_intelligence_in_structured_content(mcp: McpEnv) -> None:
    document_id = await _seed_profiled_document(
        mcp,
        filename="10-K-2024-As-Filed.pdf",
        title="Apple Inc. Form 10-K FY2024",
        period="FY2024",
    )

    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="Apple")
    payload = checked(result, FindDocumentsOutput)

    assert payload.pattern == "Apple"
    assert payload.total == 1
    item = payload.documents[0]
    assert item.document_id == str(document_id)
    assert item.workspace_id == str(mcp.entities.legal.id)
    assert item.filename == "10-K-2024-As-Filed.pdf"
    assert item.status == "ready"
    assert item.size_bytes == len(SEED_BYTES)
    assert item.media_type == "application/pdf"
    assert item.title == "Apple Inc. Form 10-K FY2024"
    assert item.entities == ["Apple Inc."]
    assert item.doc_type == "10-K"
    assert item.period == "FY2024"
    assert item.is_row_stored is False
    assert item.row_count == 0
    assert "Apple Inc." in text_of(result)
    assert 'type="10-K"' in text_of(result)


async def test_find_documents_filters_by_pattern(mcp: McpEnv) -> None:
    matching = await _seed_document(mcp, filename="annual-report.pdf")
    await _seed_document(mcp, filename="ledger.csv")

    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="annual")
    payload = checked(result, FindDocumentsOutput)

    assert [item.document_id for item in payload.documents] == [str(matching.document_id)]
    assert payload.total == 1
    assert "annual-report.pdf" in text_of(result)
    assert "ledger.csv" not in text_of(result)


async def test_find_documents_marks_a_row_stored_file_queryable(mcp: McpEnv) -> None:
    seeded = await _seed_queryable_csv(mcp, filename="invoices.csv")

    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="invoices")
    payload = checked(result, FindDocumentsOutput)

    item = payload.documents[0]
    assert item.document_id == str(seeded.document_id)
    assert item.is_row_stored is True
    assert item.row_count == 10
    assert item.media_type == "text/csv"
    assert "queryable with query_rows" in text_of(result)


async def test_find_documents_reports_an_empty_match(mcp: McpEnv) -> None:
    await _seed_document(mcp, filename="one.pdf")

    result = await mcp.session.call(mcp.alice_key, "find_documents", pattern="nonexistent")
    payload = checked(result, FindDocumentsOutput)

    assert payload.pattern == "nonexistent"
    assert payload.total == 0
    assert payload.documents == []
    assert "No document matching 'nonexistent'" in text_of(result)


async def test_find_documents_carries_version_signals(mcp: McpEnv) -> None:
    old = await _seed_processed_document(
        mcp, filename="policy-2024.pdf", entries=[("old", ["Policy"], 1)]
    )
    new = await _seed_processed_document(
        mcp, filename="policy-2025.pdf", entries=[("new", ["Policy"], 1)]
    )
    series_first = await _seed_processed_document(
        mcp, filename="report-q1.pdf", entries=[("q1", ["Report"], 1)]
    )
    series_last = await _seed_processed_document(
        mcp, filename="report-q2.pdf", entries=[("q2", ["Report"], 1)]
    )
    async with mcp.session_factory() as session, session.begin():
        await link_document_versions(
            session,
            workspace_id=mcp.entities.legal.id,
            older_document_id=old,
            newer_document_id=new,
            relation_kind="supersedes",
            actor_user_id=mcp.entities.user.id,
            commit=False,
        )
        await link_document_versions(
            session,
            workspace_id=mcp.entities.legal.id,
            older_document_id=series_first,
            newer_document_id=series_last,
            relation_kind="periodic_series",
            actor_user_id=mcp.entities.user.id,
            commit=False,
        )

    result = await mcp.session.call(mcp.alice_key, "find_documents")
    payload = checked(result, FindDocumentsOutput)
    by_id = {item.document_id: item for item in payload.documents}

    superseded = by_id[str(old)]
    latest = by_id[str(new)]
    assert superseded.version_relation == "supersedes"
    assert superseded.is_superseded is True
    assert superseded.is_latest is False
    assert superseded.version_rank == 1
    assert superseded.version_count == 2
    assert superseded.latest_document_id == str(new)

    assert latest.version_relation == "supersedes"
    assert latest.is_latest is True
    assert latest.is_superseded is False
    assert latest.version_rank == 2

    first_in_series = by_id[str(series_first)]
    last_in_series = by_id[str(series_last)]
    assert first_in_series.version_relation == "periodic_series"
    assert first_in_series.is_superseded is False
    assert last_in_series.is_latest is True

    body = text_of(result)
    assert 'version="superseded' in body
    assert 'version="latest' in body
    assert 'version="series' in body


# --- describe_document -----------------------------------------------------


async def test_describe_document_reports_extraction_and_versions(mcp: McpEnv) -> None:
    first = await _seed_processed_document(
        mcp,
        filename="manual-2024.pdf",
        entries=[
            ("1. Introduction", ["1. Introduction"], 1),
            ("The policy covers procurement.", ["1. Introduction"], 2),
            ("2. Methods", ["2. Methods"], 4),
        ],
    )
    second = await _seed_processed_document(
        mcp, filename="manual-2025.pdf", entries=[("2. Methods", ["2. Methods"], 4)]
    )
    await _attach_image(mcp, first, described=True)
    async with mcp.session_factory() as session, session.begin():
        session.add(
            DocumentProfile(
                document_id=first,
                status=PROFILE_STATUS_ENRICHED,
                title="Procurement Manual",
                doc_category="policy",
                doc_subtype="manual",
                primary_entities=[
                    {"name": "Acme Corp", "normalized": "acme", "type": "company", "aliases": []}
                ],
                counterparties=[],
                period_label="FY2024",
                summary="How procurement works.",
            )
        )
        await session.flush()
        await link_document_versions(
            session,
            workspace_id=mcp.entities.legal.id,
            older_document_id=first,
            newer_document_id=second,
            relation_kind="supersedes",
            actor_user_id=mcp.entities.user.id,
            commit=False,
        )

    result = await mcp.session.call(
        mcp.alice_key,
        "describe_document",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(first),
    )
    payload = checked(result, DescribeDocumentOutput)

    assert payload.document_id == str(first)
    assert payload.workspace_id == str(mcp.entities.legal.id)
    assert payload.workspace_name == "Legal"
    assert payload.filename == "manual-2024.pdf"
    assert payload.media_type == "application/pdf"
    assert payload.size_bytes == len(SEED_BYTES)
    assert payload.uploaded_at is not None
    assert payload.status == "ready"
    assert payload.title == "Procurement Manual"
    assert payload.primary_entities == ["Acme Corp"]
    assert payload.period_label == "FY2024"
    assert payload.summary == "How procurement works."
    assert payload.chunks == 3
    assert payload.embedded_chunks == 3
    assert payload.pages == 4
    assert payload.sections == 2
    assert payload.images == 1
    assert payload.described_images == 1
    assert payload.row_stored is False
    assert payload.queryable is True
    assert payload.version_relation == "supersedes"
    assert payload.version_group_name is not None
    assert payload.version_is_latest is False

    siblings = {item.document_id: item for item in payload.version_siblings}
    assert siblings[str(first)].is_current is True
    assert siblings[str(first)].is_latest is False
    assert siblings[str(second)].is_current is False
    assert siblings[str(second)].is_latest is True

    body = text_of(result)
    assert "Procurement Manual" in body
    assert "manual-2025.pdf" in body
    assert "chunks: 3 (3 embedded)" in body


async def test_describe_document_reports_row_tables(mcp: McpEnv) -> None:
    seeded = await _seed_queryable_json(mcp)

    result = await mcp.session.call(
        mcp.alice_key,
        "describe_document",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(seeded.document_id),
    )
    payload = checked(result, DescribeDocumentOutput)

    assert payload.row_stored is True
    assert payload.queryable is True
    assert payload.rows == 2
    assert payload.columns == ["id", "total"]
    assert len(payload.tables) == 1
    assert payload.tables[0].sheet == "orders"
    assert payload.tables[0].columns == ["id", "total"]
    assert payload.tables[0].row_count == 2
    assert payload.chunks == 0
    assert payload.pages == 0
    assert "table orders: 2 rows; columns: id, total" in text_of(result)


# --- get_document_outline --------------------------------------------------


async def test_get_document_outline_structures_headings(mcp: McpEnv) -> None:
    document_id = await _seed_processed_document(
        mcp,
        entries=[
            ("1. Introduction", ["1. Introduction"], 1),
            ("2. Methods", ["2. Methods"], 4),
            ("2.1 Open tendering", ["2. Methods", "2.1 Open tendering"], 5),
        ],
    )

    result = await mcp.session.call(
        mcp.alice_key,
        "get_document_outline",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(document_id),
    )
    payload = checked(result, DocumentOutlineOutput)

    assert payload.document_id == str(document_id)
    assert payload.workspace_id == str(mcp.entities.legal.id)
    assert payload.filename == "manual.pdf"
    assert payload.total_chunks == 3
    assert payload.page_count == 5
    assert payload.section_count == 3
    assert payload.truncated is False
    assert [heading.ordinal for heading in payload.headings] == [0, 1, 2]
    assert [heading.title for heading in payload.headings] == [
        "1. Introduction",
        "2. Methods",
        "2.1 Open tendering",
    ]
    assert payload.headings[2].section_path == ["2. Methods", "2.1 Open tendering"]
    assert payload.headings[2].page_numbers == [5]
    assert all(heading.chunks == 1 for heading in payload.headings)
    assert "[ordinal 2, page 5, 1 chunk(s)]" in text_of(result)


async def test_get_document_outline_without_headings_is_empty(mcp: McpEnv) -> None:
    document_id = await _seed_processed_document(
        mcp, entries=[("plain text", [], 1), ("more text", [], 2)]
    )

    result = await mcp.session.call(
        mcp.alice_key, "get_document_outline", document_id=str(document_id)
    )
    payload = checked(result, DocumentOutlineOutput)

    assert payload.headings == []
    assert payload.section_count == 0
    assert payload.total_chunks == 2
    assert "No section headings were extracted" in text_of(result)


# --- list_queryable_files --------------------------------------------------


async def test_list_queryable_files_structures_the_catalogue(mcp: McpEnv) -> None:
    seeded = await _seed_queryable_csv(mcp, filename="invoices.csv")

    result = await mcp.session.call(mcp.alice_key, "list_queryable_files")
    payload = checked(result, ListQueryableFilesOutput)

    assert payload.offset == 0
    assert payload.hidden == 0
    assert payload.queryable is True
    assert len(payload.files) == 1
    entry = payload.files[0]
    assert entry.document_id == str(seeded.document_id)
    assert entry.workspace_id == str(mcp.entities.legal.id)
    assert entry.filename == "invoices.csv"
    assert entry.media_type == "text/csv"
    assert entry.sheet == ""
    assert entry.row_count == 10
    assert entry.columns == ["name", "amount"]
    assert "invoices.csv" in text_of(result)


async def test_list_queryable_files_reports_an_empty_match(mcp: McpEnv) -> None:
    await _seed_queryable_csv(mcp, filename="invoices.csv")

    result = await mcp.session.call(mcp.alice_key, "list_queryable_files", pattern="nothing")
    payload = checked(result, ListQueryableFilesOutput)

    assert payload.files == []
    assert payload.queryable is True
    assert "none yet" in text_of(result)


# --- list_images -----------------------------------------------------------


async def test_list_images_structures_extracted_pictures(mcp: McpEnv) -> None:
    document_id, workspace_id, ref = await _seed_picture(mcp, described=True)

    result = await mcp.session.call(
        mcp.alice_key,
        "list_images",
        workspace_id=str(workspace_id),
        document_id=str(document_id),
    )
    payload = checked(result, ListImagesOutput)

    assert payload.document_id == str(document_id)
    assert payload.workspace_id == str(workspace_id)
    assert payload.filename == "report.pdf"
    assert len(payload.images) == 1
    image = payload.images[0]
    UUID(image.image_id)
    assert image.ref == ref
    assert image.page_number == 1
    assert image.media_type == "image/png"
    assert image.size_bytes > 0
    assert image.caption == "Figure 1: Revenue."
    assert image.described is True
    assert image.description == "A bar chart of quarterly revenue."
    assert "1 picture(s)" in text_of(result)
    assert "described" in text_of(result)


async def test_list_images_of_a_document_without_pictures(mcp: McpEnv) -> None:
    seeded = await _seed_document(mcp, filename="plain.pdf")

    result = await mcp.session.call(
        mcp.alice_key,
        "list_images",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(seeded.document_id),
    )
    payload = checked(result, ListImagesOutput)

    assert payload.images == []
    assert payload.filename == "plain.pdf"
    assert "no extracted pictures" in text_of(result)


# --- get_document_link -----------------------------------------------------


async def test_get_document_link_structures_both_addresses(mcp: McpEnv) -> None:
    seeded = await _seed_document(mcp, filename="ledger.csv")

    result = await mcp.session.call(
        mcp.alice_key,
        "get_document_link",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(seeded.document_id),
    )
    payload = checked(result, DocumentLinkOutput)

    assert payload.document_id == str(seeded.document_id)
    assert payload.workspace_id == str(mcp.entities.legal.id)
    assert payload.filename == "ledger.csv"
    assert payload.media_type == "text/csv"
    assert payload.size_bytes == len(SEED_BYTES)
    assert payload.link.startswith("https://objects.example.test/raw-documents/")
    assert "X-Amz-Signature=" in payload.link
    assert (
        payload.url
        == f"/v1/workspaces/{mcp.entities.legal.id}/documents/{seeded.document_id}/download"
    )
    assert payload.expires_in_seconds == 300
    assert f"link={payload.link}" in text_of(result)
    assert f"url={payload.url}" in text_of(result)


# --- search_context --------------------------------------------------------


async def test_search_context_structures_text_and_heading_hits(mcp: McpEnv) -> None:
    latest_id = uuid4()
    text_source = make_source(mcp.entities.legal.id, text="net revenue")
    heading = make_source(mcp.entities.legal.id, text="Pasal 16")
    object.__setattr__(heading, "is_heading_only", True)
    object.__setattr__(heading, "section_path", ["PMK", "Pasal 16"])
    object.__setattr__(heading, "version_status", "superseded")
    object.__setattr__(heading, "version_group_name", "PMK")
    object.__setattr__(heading, "version_rank", 1)
    object.__setattr__(heading, "version_count", 2)
    object.__setattr__(heading, "latest_document_id", latest_id)
    object.__setattr__(heading, "latest_filename", "PMK-2025.pdf")
    mcp.retriever.results = [[text_source, heading]]

    result = await mcp.session.call(mcp.alice_key, "search_context", query="revenue")
    payload = checked(result, SearchChunksOutput)

    assert payload.query == "revenue"
    assert len(payload.chunks) == 2
    assert payload.chunks[0].kind == "text"
    assert payload.chunks[0].version_signal is None
    assert payload.chunks[0].text == "net revenue"

    structured_heading = payload.chunks[1]
    assert structured_heading.kind == "heading"
    assert structured_heading.section_path == ["PMK", "Pasal 16"]
    signal = structured_heading.version_signal
    assert signal is not None
    assert signal.status == "superseded"
    assert signal.group_name == "PMK"
    assert signal.version_rank == 1
    assert signal.version_count == 2
    assert signal.latest_document_id == str(latest_id)
    assert signal.latest_filename == "PMK-2025.pdf"

    body = text_of(result)
    assert "<untrusted_document_text>" in body
    assert "kind=heading" in body


async def test_search_context_structures_an_empty_result(mcp: McpEnv) -> None:
    mcp.retriever.results = [[]]

    result = await mcp.session.call(mcp.alice_key, "search_context", query="revenue")
    payload = checked(result, SearchChunksOutput)

    assert payload.query == "revenue"
    assert payload.chunks == []
    assert "No relevant sources were found." in text_of(result)


# --- search_text -----------------------------------------------------------


async def test_search_text_structures_hits_with_version_signal(mcp: McpEnv) -> None:
    source = make_source(mcp.entities.legal.id, text="Invoice INV-2024-001 was settled.")
    object.__setattr__(source, "version_status", "latest")
    object.__setattr__(source, "version_group_name", "Invoices")
    object.__setattr__(source, "version_rank", 2)
    object.__setattr__(source, "version_count", 2)
    mcp.retriever.text_results.append([source])

    result = await mcp.session.call(mcp.alice_key, "search_text", query="INV-2024-001")
    payload = checked(result, SearchChunksOutput)

    assert payload.query == "INV-2024-001"
    assert len(payload.chunks) == 1
    signal = payload.chunks[0].version_signal
    assert signal is not None
    assert signal.status == "latest"
    assert signal.group_name == "Invoices"
    assert signal.version_rank == 2
    assert signal.version_count == 2
    assert "<untrusted_document_text>" in text_of(result)
    assert "INV-2024-001" in text_of(result)


async def test_search_text_structures_an_empty_result(mcp: McpEnv) -> None:
    mcp.retriever.text_results.append([])

    result = await mcp.session.call(mcp.alice_key, "search_text", query="nothing")
    payload = checked(result, SearchChunksOutput)

    assert payload.chunks == []
    assert "No chunk contains the literal text" in text_of(result)


# --- read_document ---------------------------------------------------------


async def test_read_document_structures_a_chunk_window(mcp: McpEnv) -> None:
    document_id = await _seed_processed_document(
        mcp,
        entries=[(f"chunk {index}", ["Section"], index + 1) for index in range(5)],
    )
    await _embed_chunks(mcp, document_id)

    result = await mcp.session.call(
        mcp.alice_key, "read_document", document_id=str(document_id), limit=2
    )
    payload = checked(result, ReadDocumentOutput)

    assert payload.document_id == str(document_id)
    assert payload.workspace_id == str(mcp.entities.legal.id)
    assert payload.filename == "manual.pdf"
    assert payload.total_chunks == 5
    assert payload.next_ordinal == 2
    assert [chunk.ordinal for chunk in payload.chunks] == [0, 1]
    assert [chunk.index for chunk in payload.chunks] == [1, 2]
    assert "<untrusted_document_text>" in text_of(result)
    assert "2 of 5 chunks" in text_of(result)


async def test_read_document_structures_an_empty_window(mcp: McpEnv) -> None:
    document_id = await _seed_processed_document(
        mcp,
        entries=[(f"chunk {index}", ["Section"], index + 1) for index in range(3)],
    )
    await _embed_chunks(mcp, document_id)

    result = await mcp.session.call(
        mcp.alice_key, "read_document", document_id=str(document_id), start_ordinal=5
    )
    payload = checked(result, ReadDocumentOutput)

    assert payload.total_chunks == 3
    assert payload.next_ordinal is None
    assert payload.chunks == []
    assert payload.workspace_id == str(mcp.entities.legal.id)
    assert "No chunks at or after ordinal 3." in text_of(result)


# --- query_rows ------------------------------------------------------------


async def test_query_rows_structures_row_results(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    document_id = uuid4()
    row_data: dict[str, object] = {"name": "a", "amount": "1"}
    mcp.row_query.outcome = RowQueryResult(
        sources=[
            RowResult(
                chunk_id=uuid4(),
                workspace_id=mcp.entities.legal.id,
                document_id=document_id,
                processing_run_id=uuid4(),
                row_number=1,
                data=row_data,
                columns=["name", "amount"],
            )
        ],
        values=[],
        columns=["name", "amount"],
    )

    result = await mcp.session.call(
        mcp.bob_key,
        "query_rows",
        sql=f"select * from document_rows where document_id = '{document_id}'",
    )
    payload = checked(result, QueryRowsOutput)

    assert payload.columns == ["name", "amount"]
    assert payload.rows == [{"name": "a", "amount": "1"}]
    assert payload.row_count == 1
    assert payload.truncated is False
    assert "<untrusted_document_text>" in text_of(result)


async def test_query_rows_serializes_decimal_and_uuid_values(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    aggregate_id = uuid4()
    mcp.row_query.outcome = RowQueryResult(
        sources=[],
        values=[{"total": Decimal("12.50"), "id": aggregate_id}],
        columns=["total", "id"],
    )

    result = await mcp.session.call(
        mcp.bob_key, "query_rows", sql="select count(*) from rows where document_id = 'x'"
    )
    payload = checked(result, QueryRowsOutput)

    assert payload.columns == ["total", "id"]
    assert payload.rows == [{"total": "12.50", "id": str(aggregate_id)}]
    assert payload.row_count == 1
    assert "Result (computed, not citable)" in text_of(result)
    assert "12.50" in text_of(result)


async def test_query_rows_reports_a_truncated_result(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    mcp.row_query.outcome = RowQueryResult(
        sources=[], values=[{"count": 1}], columns=["count"], truncated=True
    )

    result = await mcp.session.call(
        mcp.bob_key, "query_rows", sql="select count(*) from rows where document_id = 'x'"
    )
    payload = checked(result, QueryRowsOutput)

    assert payload.truncated is True
    assert payload.row_count == 1


async def test_query_rows_structures_an_empty_result(mcp: McpEnv) -> None:
    assert mcp.row_query is not None
    mcp.row_query.outcome = RowQueryResult(sources=[], values=[], columns=[])

    result = await mcp.session.call(
        mcp.bob_key, "query_rows", sql="select * from rows where document_id = 'x'"
    )
    payload = checked(result, QueryRowsOutput)

    assert payload.columns == []
    assert payload.rows == []
    assert payload.row_count == 0
    assert payload.truncated is False
    assert "No rows matched" in text_of(result)


# --- RBAC & safety invariants ----------------------------------------------


async def test_bob_only_sees_his_workspace_in_structured_payloads(mcp: McpEnv) -> None:
    legal_doc = await _seed_document(mcp, filename="legal-only.pdf", workspace="legal")
    finance_doc = await _seed_document(mcp, filename="finance-only.pdf", workspace="finance")
    legal_csv = await _seed_queryable_csv(mcp, filename="legal.csv", workspace="legal")
    finance_csv = await _seed_queryable_csv(mcp, filename="finance.csv", workspace="finance")

    workspaces = checked(
        await mcp.session.call(mcp.bob_key, "list_workspaces"), ListWorkspacesOutput
    )
    assert {workspace.workspace_id for workspace in workspaces.workspaces} == {
        str(mcp.entities.legal.id)
    }

    documents = checked(await mcp.session.call(mcp.bob_key, "find_documents"), FindDocumentsOutput)
    document_ids = {item.document_id for item in documents.documents}
    assert str(legal_doc.document_id) in document_ids
    assert str(legal_csv.document_id) in document_ids
    assert str(finance_doc.document_id) not in document_ids
    assert str(finance_csv.document_id) not in document_ids
    assert all(item.workspace_id == str(mcp.entities.legal.id) for item in documents.documents)

    queryable = checked(
        await mcp.session.call(mcp.bob_key, "list_queryable_files"),
        ListQueryableFilesOutput,
    )
    assert {entry.filename for entry in queryable.files} == {"legal.csv"}
    assert all(entry.workspace_id == str(mcp.entities.legal.id) for entry in queryable.files)


async def test_a_viewer_gets_no_structured_link(mcp: McpEnv) -> None:
    seeded = await _seed_document(mcp, filename="contract.pdf", workspace="legal")

    result = await mcp.session.call(
        mcp.bob_key,
        "get_document_link",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(seeded.document_id),
    )

    assert_no_structured(result)
    assert "permission" in text_of(result).lower()
    assert mcp.storage.presigned == []


async def test_an_out_of_scope_workspace_is_refused_without_structured_content(
    mcp: McpEnv,
) -> None:
    await _seed_document(mcp, filename="finance.pdf", workspace="finance")

    result = await mcp.session.call(
        mcp.bob_key, "find_documents", workspace_id=str(mcp.entities.finance.id)
    )

    assert_no_structured(result)
    assert "not in scope" in text_of(result)


async def test_an_unknown_document_is_refused_without_structured_content(mcp: McpEnv) -> None:
    result = await mcp.session.call(
        mcp.alice_key,
        "describe_document",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(uuid4()),
    )

    assert_no_structured(result)
    assert "No such document" in text_of(result)


# --- Binary/Image tools stay content-only -----------------------------------


async def test_get_image_stays_a_content_only_result(mcp: McpEnv) -> None:
    document_id, workspace_id, ref = await _seed_picture(mcp)

    result = await mcp.session.call(
        mcp.alice_key,
        "get_image",
        workspace_id=str(workspace_id),
        document_id=str(document_id),
        ref=ref,
    )

    assert result["isError"] is False
    assert result.get("structuredContent") is None
    blocks = result["content"]
    assert [block["type"] for block in blocks] == ["image", "text"]
    assert blocks[0]["mimeType"] == "image/png"
    assert f"ref={ref}" in text_of(result)
