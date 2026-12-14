"""Unit tests for the MCP structured output schemas."""

import json
from collections.abc import Awaitable, Callable
from typing import Annotated

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.func_metadata import StrictJsonSchema
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.mcp.schemas import (
    ChunkItem,
    ChunkVersionSignal,
    DescribeDocumentOutput,
    DocumentImageItem,
    DocumentItem,
    DocumentLinkOutput,
    DocumentOutlineOutput,
    FindDocumentsOutput,
    ListImagesOutput,
    ListQueryableFilesOutput,
    ListWorkspacesOutput,
    OutlineHeadingItem,
    QueryableFileItem,
    QueryableTableInfo,
    QueryRowsOutput,
    ReadDocumentOutput,
    SearchChunksOutput,
    VersionSiblingItem,
    WorkspaceItem,
)

MINIMAL: dict[type[BaseModel], BaseModel] = {
    WorkspaceItem: WorkspaceItem(
        workspace_id="ws-1", slug="legal", name="Legal", role="viewer", document_count=0
    ),
    ListWorkspacesOutput: ListWorkspacesOutput(),
    DocumentItem: DocumentItem(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract.pdf",
        status="ready",
        size_bytes=0,
    ),
    FindDocumentsOutput: FindDocumentsOutput(),
    VersionSiblingItem: VersionSiblingItem(document_id="doc-1", filename="contract.pdf"),
    QueryableTableInfo: QueryableTableInfo(sheet="Sheet1"),
    DescribeDocumentOutput: DescribeDocumentOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        workspace_name="Legal",
        filename="contract.pdf",
        media_type="application/pdf",
        size_bytes=0,
        status="ready",
    ),
    OutlineHeadingItem: OutlineHeadingItem(ordinal=0, title="Introduction"),
    DocumentOutlineOutput: DocumentOutlineOutput(document_id="doc-1", filename="contract.pdf"),
    QueryableFileItem: QueryableFileItem(
        document_id="doc-1", workspace_id="ws-1", filename="ledger.csv"
    ),
    ListQueryableFilesOutput: ListQueryableFilesOutput(),
    DocumentImageItem: DocumentImageItem(
        image_id="img-1",
        ref="page-1-image-1",
        page_number=1,
        media_type="image/png",
        size_bytes=0,
    ),
    ListImagesOutput: ListImagesOutput(
        document_id="doc-1", workspace_id="ws-1", filename="contract.pdf"
    ),
    DocumentLinkOutput: DocumentLinkOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract.pdf",
        media_type="application/pdf",
        size_bytes=0,
        link="https://files.example.test/signed",
        url="/v1/workspaces/ws-1/documents/doc-1/download",
        expires_in_seconds=300,
    ),
    ChunkVersionSignal: ChunkVersionSignal(status="latest"),
    ChunkItem: ChunkItem(
        index=1,
        chunk_id="chunk-1",
        document_id="doc-1",
        workspace_id="ws-1",
        ordinal=0,
        text="The contract begins.",
    ),
    SearchChunksOutput: SearchChunksOutput(query="termination clause"),
    ReadDocumentOutput: ReadDocumentOutput(document_id="doc-1"),
    QueryRowsOutput: QueryRowsOutput(),
}

POPULATED: dict[type[BaseModel], BaseModel] = {
    WorkspaceItem: WorkspaceItem(
        workspace_id="ws-1",
        slug="legal",
        name="Legal",
        role="admin",
        description="Contracts and filings",
        document_count=42,
    ),
    ListWorkspacesOutput: ListWorkspacesOutput(
        workspaces=[
            WorkspaceItem(
                workspace_id="ws-1", slug="legal", name="Legal", role="admin", document_count=42
            ),
            WorkspaceItem(
                workspace_id="ws-2",
                slug="finance",
                name="Finance",
                role="viewer",
                description="Ledgers",
                document_count=7,
            ),
        ]
    ),
    DocumentItem: DocumentItem(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract-2025.pdf",
        status="ready",
        size_bytes=123_456,
        media_type="application/pdf",
        title="Master Services Agreement",
        entities=["Acme", "Globex"],
        doc_type="agreement",
        period="2025",
        is_latest=True,
        is_superseded=False,
        latest_document_id="doc-1",
        version_rank=2,
        version_count=3,
        version_relation="supersedes",
        is_row_stored=False,
        row_count=0,
    ),
    FindDocumentsOutput: FindDocumentsOutput(
        pattern="contract",
        total=2,
        documents=[
            DocumentItem(
                document_id="doc-1",
                workspace_id="ws-1",
                filename="contract-2025.pdf",
                status="ready",
                size_bytes=123_456,
                media_type="application/pdf",
                title="Master Services Agreement",
                entities=["Acme"],
                doc_type="agreement",
                period="2025",
                is_latest=True,
                version_rank=2,
                version_count=3,
                version_relation="supersedes",
            ),
            DocumentItem(
                document_id="doc-2",
                workspace_id="ws-1",
                filename="ledger.csv",
                status="ready",
                size_bytes=2_048,
                media_type="text/csv",
                is_row_stored=True,
                row_count=500,
            ),
        ],
    ),
    VersionSiblingItem: VersionSiblingItem(
        document_id="doc-1",
        filename="contract-2024.pdf",
        period_label="FY2024",
        version_label="v1",
        version_rank=1,
        is_latest=False,
        is_current=True,
    ),
    QueryableTableInfo: QueryableTableInfo(
        sheet="Sheet1", columns=["date", "amount"], row_count=500
    ),
    DescribeDocumentOutput: DescribeDocumentOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        workspace_name="Legal",
        filename="contract-2025.pdf",
        media_type="application/pdf",
        size_bytes=123_456,
        uploaded_at="2025-01-02T03:04:05Z",
        status="ready",
        pipeline="extract 3.2.1",
        last_error=None,
        title="Master Services Agreement",
        doc_category="legal",
        doc_subtype="agreement",
        primary_entities=["Acme"],
        counterparties=["Globex"],
        period_label="FY2025",
        effective_date="2025-01-01",
        document_number="MSA-2025-001",
        version_label="v2",
        summary="A master services agreement.",
        version_group_name="MSA",
        version_relation="supersedes",
        version_is_latest=True,
        version_siblings=[
            VersionSiblingItem(
                document_id="doc-1",
                filename="contract-2024.pdf",
                period_label="FY2024",
                version_label="v1",
                version_rank=1,
                is_latest=False,
                is_current=True,
            )
        ],
        row_stored=False,
        queryable=True,
        chunks=120,
        embedded_chunks=118,
        pages=14,
        sections=6,
        images=3,
        described_images=2,
        rows=0,
        columns=["party", "amount"],
        tables=[QueryableTableInfo(sheet="Sheet1", columns=["party", "amount"], row_count=42)],
    ),
    OutlineHeadingItem: OutlineHeadingItem(
        ordinal=12,
        title="Termination",
        section_path=["Master Services Agreement", "Termination"],
        page_numbers=[3, 4],
        chunks=8,
    ),
    DocumentOutlineOutput: DocumentOutlineOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract-2025.pdf",
        total_chunks=120,
        page_count=14,
        section_count=6,
        truncated=False,
        headings=[
            OutlineHeadingItem(
                ordinal=0,
                title="Introduction",
                section_path=["Introduction"],
                page_numbers=[1],
                chunks=2,
            )
        ],
    ),
    QueryableFileItem: QueryableFileItem(
        document_id="doc-2",
        workspace_id="ws-1",
        filename="ledger.csv",
        media_type="text/csv",
        sheet="Sheet1",
        row_count=500,
        columns=["date", "amount"],
    ),
    ListQueryableFilesOutput: ListQueryableFilesOutput(
        files=[
            QueryableFileItem(
                document_id="doc-2",
                workspace_id="ws-1",
                filename="ledger.csv",
                media_type="text/csv",
                sheet="Sheet1",
                row_count=500,
                columns=["date", "amount"],
            )
        ],
        offset=100,
        hidden=2,
        queryable=True,
    ),
    DocumentImageItem: DocumentImageItem(
        image_id="img-1",
        ref="page-1-image-1",
        page_number=1,
        media_type="image/png",
        size_bytes=45_678,
        caption="Figure 1: Revenue by quarter",
        described=True,
        description="A bar chart showing quarterly revenue.",
    ),
    ListImagesOutput: ListImagesOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="annual-report.pdf",
        images=[
            DocumentImageItem(
                image_id="img-1",
                ref="page-1-image-1",
                page_number=1,
                media_type="image/png",
                size_bytes=45_678,
                caption="Figure 1: Revenue by quarter",
                described=True,
                description="A bar chart showing quarterly revenue.",
            )
        ],
    ),
    DocumentLinkOutput: DocumentLinkOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract-2025.pdf",
        media_type="application/pdf",
        size_bytes=123_456,
        link="https://files.example.test/signed?expires=1",
        url="/v1/workspaces/ws-1/documents/doc-1/download",
        expires_in_seconds=300,
    ),
    ChunkVersionSignal: ChunkVersionSignal(
        status="superseded",
        group_name="MSA",
        version_rank=1,
        version_count=2,
        latest_document_id="doc-1",
        latest_filename="contract-2025.pdf",
    ),
    ChunkItem: ChunkItem(
        index=2,
        chunk_id="chunk-2",
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract-2025.pdf",
        ordinal=7,
        kind="heading",
        score=0.87,
        page_numbers=[2, 3],
        section_path=["Master Services Agreement", "Termination"],
        version_signal=ChunkVersionSignal(
            status="latest",
            group_name="MSA",
            version_rank=2,
            version_count=2,
            latest_document_id="doc-1",
            latest_filename="contract-2025.pdf",
        ),
        text="Termination",
    ),
    SearchChunksOutput: SearchChunksOutput(
        query="termination for convenience",
        chunks=[
            ChunkItem(
                index=1,
                chunk_id="chunk-1",
                document_id="doc-1",
                workspace_id="ws-1",
                filename="contract-2025.pdf",
                ordinal=7,
                kind="text",
                score=0.91,
                page_numbers=[3],
                section_path=["Master Services Agreement", "Termination"],
                version_signal=ChunkVersionSignal(
                    status="superseded",
                    group_name="MSA",
                    version_rank=1,
                    version_count=2,
                    latest_document_id="doc-2",
                    latest_filename="contract-2026.pdf",
                ),
                text="Either party may terminate for convenience with 30 days notice.",
            )
        ],
    ),
    ReadDocumentOutput: ReadDocumentOutput(
        document_id="doc-1",
        workspace_id="ws-1",
        filename="contract-2025.pdf",
        total_chunks=120,
        next_ordinal=8,
        chunks=[
            ChunkItem(
                index=1,
                chunk_id="chunk-7",
                document_id="doc-1",
                workspace_id="ws-1",
                filename="contract-2025.pdf",
                ordinal=7,
                text="Either party may terminate for convenience with 30 days notice.",
            )
        ],
    ),
    QueryRowsOutput: QueryRowsOutput(
        columns=["label", "count", "ratio", "active", "note", "tags"],
        rows=[
            {
                "label": "widgets",
                "count": 3,
                "ratio": 0.25,
                "active": True,
                "note": None,
                "tags": ["a", "b"],
                "nested": {"currency": "USD", "amount": 12.5},
            },
            {
                "label": None,
                "count": 0,
                "ratio": -1.5,
                "active": False,
                "note": "missing",
                "tags": [],
                "nested": {},
            },
        ],
        row_count=2,
        truncated=False,
    ),
}

OUTPUT_MODELS: list[type[BaseModel]] = list(POPULATED)


def _tool_result(output: BaseModel) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text="structured payload")],
        structured_content=output.model_dump(mode="json"),
    )


async def search_context() -> Annotated[CallToolResult, SearchChunksOutput]:
    return _tool_result(POPULATED[SearchChunksOutput])


async def search_text() -> Annotated[CallToolResult, SearchChunksOutput]:
    return _tool_result(POPULATED[SearchChunksOutput])


async def read_document() -> Annotated[CallToolResult, ReadDocumentOutput]:
    return _tool_result(POPULATED[ReadDocumentOutput])


async def get_document_outline() -> Annotated[CallToolResult, DocumentOutlineOutput]:
    return _tool_result(POPULATED[DocumentOutlineOutput])


async def describe_document() -> Annotated[CallToolResult, DescribeDocumentOutput]:
    return _tool_result(POPULATED[DescribeDocumentOutput])


async def list_queryable_files() -> Annotated[CallToolResult, ListQueryableFilesOutput]:
    return _tool_result(POPULATED[ListQueryableFilesOutput])


async def find_documents() -> Annotated[CallToolResult, FindDocumentsOutput]:
    return _tool_result(POPULATED[FindDocumentsOutput])


async def list_workspaces() -> Annotated[CallToolResult, ListWorkspacesOutput]:
    return _tool_result(POPULATED[ListWorkspacesOutput])


async def query_rows() -> Annotated[CallToolResult, QueryRowsOutput]:
    return _tool_result(POPULATED[QueryRowsOutput])


async def get_document_link() -> Annotated[CallToolResult, DocumentLinkOutput]:
    return _tool_result(POPULATED[DocumentLinkOutput])


async def list_images() -> Annotated[CallToolResult, ListImagesOutput]:
    return _tool_result(POPULATED[ListImagesOutput])


TOOL_FUNCTIONS: list[Callable[[], Awaitable[CallToolResult]]] = [
    search_context,
    search_text,
    read_document,
    get_document_outline,
    describe_document,
    list_queryable_files,
    find_documents,
    list_workspaces,
    query_rows,
    get_document_link,
    list_images,
]

OUTPUT_BY_TOOL: dict[str, type[BaseModel]] = {
    "search_context": SearchChunksOutput,
    "search_text": SearchChunksOutput,
    "read_document": ReadDocumentOutput,
    "get_document_outline": DocumentOutlineOutput,
    "describe_document": DescribeDocumentOutput,
    "list_queryable_files": ListQueryableFilesOutput,
    "find_documents": FindDocumentsOutput,
    "list_workspaces": ListWorkspacesOutput,
    "query_rows": QueryRowsOutput,
    "get_document_link": DocumentLinkOutput,
    "list_images": ListImagesOutput,
}


def _assert_round_trip(model: type[BaseModel], instance: BaseModel) -> None:
    dumped = instance.model_dump(mode="json")
    # The wire payload must be plain JSON, not pydantic-aware Python objects.
    assert json.loads(json.dumps(dumped)) == dumped
    assert model.model_validate(dumped) == instance


@pytest.mark.parametrize("model", OUTPUT_MODELS, ids=lambda model: model.__name__)
def test_output_model_schema_is_a_clean_object(model: type[BaseModel]) -> None:
    schema = TypeAdapter(model).json_schema(schema_generator=StrictJsonSchema)
    assert schema["type"] == "object"
    assert "$ref" not in schema
    assert set(schema["properties"]) == set(model.model_fields)


@pytest.mark.parametrize("model", OUTPUT_MODELS, ids=lambda model: model.__name__)
def test_output_model_round_trips_minimal_instance(model: type[BaseModel]) -> None:
    _assert_round_trip(model, MINIMAL[model])


@pytest.mark.parametrize("model", OUTPUT_MODELS, ids=lambda model: model.__name__)
def test_output_model_round_trips_populated_instance(model: type[BaseModel]) -> None:
    _assert_round_trip(model, POPULATED[model])


@pytest.mark.parametrize("model", OUTPUT_MODELS, ids=lambda model: model.__name__)
def test_output_model_handles_empty_payload(model: type[BaseModel]) -> None:
    required = {name for name, field in model.model_fields.items() if field.is_required()}
    if required:
        with pytest.raises(ValidationError):
            model.model_validate({})
        return
    _assert_round_trip(model, model.model_validate({}))


def test_query_rows_keeps_mixed_json_value_types() -> None:
    output = POPULATED[QueryRowsOutput]
    assert isinstance(output, QueryRowsOutput)
    dumped = output.model_dump(mode="json")
    assert dumped["rows"][0]["tags"] == ["a", "b"]
    assert dumped["rows"][0]["nested"] == {"currency": "USD", "amount": 12.5}
    assert dumped["rows"][0]["note"] is None
    assert QueryRowsOutput.model_validate(dumped).rows == output.rows


def test_search_chunks_keeps_version_signal() -> None:
    output = POPULATED[SearchChunksOutput]
    assert isinstance(output, SearchChunksOutput)
    signal = output.chunks[0].version_signal
    assert signal is not None
    assert signal.status == "superseded"
    dumped = output.model_dump(mode="json")
    assert dumped["chunks"][0]["version_signal"]["latest_filename"] == "contract-2026.pdf"
    restored = SearchChunksOutput.model_validate(dumped)
    assert restored.chunks[0].version_signal == signal


async def test_tools_advertise_object_output_schema() -> None:
    server = MCPServer(name="test")
    for function in TOOL_FUNCTIONS:
        server.tool(structured_output=True)(function)

    advertised = {tool.name: tool for tool in await server.list_tools()}
    assert set(advertised) == set(OUTPUT_BY_TOOL)
    for name, model in OUTPUT_BY_TOOL.items():
        schema = advertised[name].output_schema
        assert schema is not None, name
        assert schema["type"] == "object", name
        assert set(schema["properties"]) == set(model.model_fields), name


async def test_tools_return_structured_content_that_validates() -> None:
    server = MCPServer(name="test")
    for function in TOOL_FUNCTIONS:
        server.tool(structured_output=True)(function)

    for name, model in OUTPUT_BY_TOOL.items():
        result = await server.call_tool(name, {})
        assert isinstance(result, CallToolResult)
        assert result.is_error is False
        assert result.structured_content is not None
        assert model.model_validate(result.structured_content) == POPULATED[model]


def test_output_models_are_exported() -> None:
    from app.mcp import schemas

    for model in OUTPUT_MODELS:
        assert model.__name__ in schemas.__all__
