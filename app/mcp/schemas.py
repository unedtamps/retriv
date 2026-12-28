"""Pydantic output schemas for the MCP text and data tools.

Every model here describes the JSON object an MCP tool publishes through
``outputSchema`` and returns in ``structuredContent``. Ids and timestamps are
plain strings on purpose: the schemas are consumed by Code Mode clients that
generate their own types from ``model_json_schema()``, and string keeps those
generated schemas crisp. The text tools in :mod:`app.mcp.server` keep their
human-readable ``TextContent`` alongside the structured object.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

__all__ = [
    "ChunkItem",
    "ChunkVersionSignal",
    "DescribeDocumentOutput",
    "DocumentImageItem",
    "DocumentItem",
    "DocumentLinkOutput",
    "DocumentOutlineOutput",
    "EvidenceStatus",
    "FindDocumentsOutput",
    "FindRelatedDocumentsOutput",
    "ListImagesOutput",
    "ListQueryableFilesOutput",
    "ListWorkspacesOutput",
    "MatchedEntityItem",
    "OutlineHeadingItem",
    "QueryRowsOutput",
    "QueryableFileItem",
    "QueryableTableInfo",
    "ReadDocumentOutput",
    "RelatedDocumentItem",
    "RelationPathItem",
    "RelationStepItem",
    "SearchChunksOutput",
    "VersionSiblingItem",
    "WorkspaceItem",
]

#: How much qualifying evidence a retrieval tool actually found. ``grounded``
#: means at least one source cleared the calibrated grounding floor;
#: ``low_confidence_only`` means sources exist but only below it;
#: ``no_qualifying_evidence`` is a certified 0-match outcome.
EvidenceStatus = Literal["grounded", "low_confidence_only", "no_qualifying_evidence"]


# --- Discovery & metadata ---------------------------------------------------


class WorkspaceItem(BaseModel):
    """One workspace the credential may read."""

    workspace_id: str
    slug: str
    name: str
    role: str
    description: str | None = None
    document_count: int


class ListWorkspacesOutput(BaseModel):
    """The workspaces this API key can read."""

    workspaces: list[WorkspaceItem] = Field(default_factory=list)


class DocumentItem(BaseModel):
    """One document in a catalogue listing."""

    document_id: str
    workspace_id: str
    filename: str
    status: str
    size_bytes: int
    media_type: str | None = None
    title: str | None = None
    entities: list[str] = Field(default_factory=list)
    doc_type: str | None = None
    period: str | None = None
    is_latest: bool | None = None
    is_superseded: bool = False
    latest_document_id: str | None = None
    version_rank: int | None = None
    version_count: int | None = None
    version_relation: str | None = None
    is_row_stored: bool = False
    row_count: int = 0
    valid_from: str | None = None
    valid_to: str | None = None
    temporal_status: str | None = None
    document_number: str | None = None
    effective_date: str | None = None


class FindDocumentsOutput(BaseModel):
    """Documents matching a metadata pattern."""

    pattern: str | None = None
    total: int = 0
    documents: list[DocumentItem] = Field(default_factory=list)
    as_of: str | None = None
    evidence_status: EvidenceStatus = "grounded"
    abstention_reason: str | None = None
    doc_category: str | None = None
    entity: str | None = None
    document_number: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None


class MatchedEntityItem(BaseModel):
    """Canonical workspace entity matched by an entity query."""

    entity_id: str
    workspace_id: str
    canonical_name: str
    entity_type: str
    aliases: list[str] = Field(default_factory=list)


class RelatedDocumentItem(BaseModel):
    """One seed or traversed document returned by find_related_documents."""

    document_id: str
    workspace_id: str
    filename: str
    title: str | None = None
    doc_category: str | None = None
    document_number: str | None = None
    effective_date: str | None = None
    hop: int = 0
    roles: list[str] = Field(default_factory=list)


class RelationStepItem(BaseModel):
    """One directed cross-document edge along a traversal path."""

    edge_id: str
    source_document_id: str
    source_label: str
    target_document_id: str
    target_label: str
    relation_type: str
    direction: Literal["outbound", "inbound"]
    confidence: float
    evidence_note: str | None = None


class RelationPathItem(BaseModel):
    """One bounded directed path between a seed document and a related document."""

    workspace_id: str
    hops: int
    start_document_id: str
    end_document_id: str
    steps: list[RelationStepItem] = Field(default_factory=list)


class FindRelatedDocumentsOutput(BaseModel):
    """Multi-hop entity and cross-document relation traversal result."""

    status: Literal["found", "no_qualifying_evidence"]
    max_hops: int = 1
    relation_types: list[str] = Field(default_factory=list)
    as_of: str | None = None
    seed_document_id: str | None = None
    entity_query: str | None = None
    matched_entities: list[MatchedEntityItem] = Field(default_factory=list)
    seed_documents: list[RelatedDocumentItem] = Field(default_factory=list)
    related_documents: list[RelatedDocumentItem] = Field(default_factory=list)
    paths: list[RelationPathItem] = Field(default_factory=list)


class VersionSiblingItem(BaseModel):
    """One member of a document's confirmed version group."""

    document_id: str
    filename: str
    period_label: str | None = None
    version_label: str | None = None
    version_rank: int | None = None
    is_latest: bool = False
    is_current: bool = False
    valid_from: str | None = None
    valid_to: str | None = None
    temporal_status: str | None = None


class QueryableTableInfo(BaseModel):
    """One sheet or table of a row-stored file."""

    sheet: str
    columns: list[str] = Field(default_factory=list)
    row_count: int = 0


class DescribeDocumentOutput(BaseModel):
    """Extracted intelligence, confirmed versions, and extraction health."""

    document_id: str
    workspace_id: str
    workspace_name: str
    filename: str
    media_type: str
    size_bytes: int
    uploaded_at: str | None = None
    status: str
    pipeline: str | None = None
    last_error: str | None = None
    title: str | None = None
    doc_category: str | None = None
    doc_subtype: str | None = None
    primary_entities: list[str] = Field(default_factory=list)
    counterparties: list[str] = Field(default_factory=list)
    period_label: str | None = None
    effective_date: str | None = None
    document_number: str | None = None
    version_label: str | None = None
    summary: str | None = None
    version_group_name: str | None = None
    version_relation: str | None = None
    version_is_latest: bool | None = None
    version_siblings: list[VersionSiblingItem] = Field(default_factory=list)
    as_of: str | None = None
    version_temporal_status: str | None = None
    row_stored: bool = False
    queryable: bool = False
    chunks: int = 0
    embedded_chunks: int = 0
    pages: int = 0
    sections: int = 0
    images: int = 0
    described_images: int = 0
    rows: int = 0
    columns: list[str] = Field(default_factory=list)
    tables: list[QueryableTableInfo] = Field(default_factory=list)


class OutlineHeadingItem(BaseModel):
    """One heading in a document outline."""

    ordinal: int
    title: str
    section_path: list[str] = Field(default_factory=list)
    page_numbers: list[int] = Field(default_factory=list)
    chunks: int = 0


class DocumentOutlineOutput(BaseModel):
    """A document's headings in reading order, with where each starts."""

    document_id: str
    workspace_id: str | None = None
    filename: str
    total_chunks: int = 0
    page_count: int = 0
    section_count: int = 0
    truncated: bool = False
    headings: list[OutlineHeadingItem] = Field(default_factory=list)


class QueryableFileItem(BaseModel):
    """One row-stored file and its table/column names."""

    document_id: str
    workspace_id: str
    filename: str
    media_type: str | None = None
    sheet: str = ""
    row_count: int = 0
    columns: list[str] = Field(default_factory=list)


class ListQueryableFilesOutput(BaseModel):
    """The row-stored files the key may query."""

    files: list[QueryableFileItem] = Field(default_factory=list)
    offset: int = 0
    hidden: int = 0
    queryable: bool = True


class DocumentImageItem(BaseModel):
    """One picture extracted from a document."""

    image_id: str
    ref: str
    page_number: int
    media_type: str
    size_bytes: int
    caption: str = ""
    described: bool = False
    description: str = ""


class ListImagesOutput(BaseModel):
    """The pictures extracted from one document."""

    document_id: str
    workspace_id: str
    filename: str
    images: list[DocumentImageItem] = Field(default_factory=list)


class DocumentLinkOutput(BaseModel):
    """Two ways to fetch a document's original file, plus its metadata."""

    document_id: str
    workspace_id: str
    filename: str
    media_type: str
    size_bytes: int
    link: str
    url: str
    expires_in_seconds: int


class DatabaseConnectionItem(BaseModel):
    """One external SQL database connected to an accessible workspace."""

    connection_id: str
    workspace_id: str
    workspace_name: str
    name: str
    slug: str
    engine: str
    description: str = ""
    table_count: int = 0
    is_enabled: bool = True


class ListDatabasesOutput(BaseModel):
    """The external SQL databases accessible to this credential."""

    databases: list[DatabaseConnectionItem] = Field(default_factory=list)


class DatabaseTableSummaryItem(BaseModel):
    """One exposed table/view and its curated semantic docs."""

    schema_name: str
    table_name: str
    table_type: str = "table"
    row_estimate: int | None = None
    business_summary: str = ""
    grain: str = ""
    caveats: str = ""
    columns: list[dict[str, Any]] = Field(default_factory=list)
    join_hints: list[dict[str, Any]] = Field(default_factory=list)


class DescribeDatabaseSchemaOutput(BaseModel):
    """Schema overview or detailed table docs for one workspace database."""

    connection_id: str
    name: str
    slug: str
    engine: str
    description: str = ""
    default_rules: str = ""
    business_glossary: list[dict[str, Any]] = Field(default_factory=list)
    verified_queries: list[dict[str, Any]] = Field(default_factory=list)
    tables: list[DatabaseTableSummaryItem] = Field(default_factory=list)


class QueryDatabaseOutput(BaseModel):
    """Read-only SQL query result from a connected workspace database."""

    connection_id: str
    connection_name: str
    engine: str
    sql: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    elapsed_ms: float = 0.0


# --- Retrieval & SQL --------------------------------------------------------


class ChunkVersionSignal(BaseModel):
    """Confirmed version context attached to a retrieved chunk."""

    status: str
    group_name: str | None = None
    version_rank: int | None = None
    version_count: int | None = None
    latest_document_id: str | None = None
    latest_filename: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    temporal_status: str | None = None


class ChunkItem(BaseModel):
    """One retrieved or read chunk."""

    index: int = Field(
        description=(
            "1-based citation label rendered in content[0].text; use ordinal with read_document."
        )
    )
    chunk_id: str
    document_id: str
    workspace_id: str
    filename: str | None = None
    ordinal: int
    kind: Literal["text", "heading"] = "text"
    score: float = 0.0
    page_numbers: list[int] = Field(default_factory=list)
    section_path: list[str] = Field(default_factory=list)
    version_signal: ChunkVersionSignal | None = None
    text: str


class SearchChunksOutput(BaseModel):
    """Passages returned by search_context or search_text."""

    query: str
    chunks: list[ChunkItem] = Field(default_factory=list)
    as_of: str | None = None
    evidence_status: EvidenceStatus = "grounded"
    abstention_reason: str | None = None
    top_score: float | None = None
    min_score_applied: float | None = None
    grounded_score_threshold: float | None = None
    doc_category: str | None = None
    entity: str | None = None
    document_number: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None


class ReadDocumentOutput(BaseModel):
    """A contiguous window of a document's chunks."""

    document_id: str
    workspace_id: str | None = None
    filename: str | None = None
    total_chunks: int = 0
    next_ordinal: int | None = None
    chunks: list[ChunkItem] = Field(default_factory=list)


class QueryRowsOutput(BaseModel):
    """Rows returned by one statement over a row-stored file."""

    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = Field(
        default=0,
        description=(
            "Number of rows returned in this payload; check truncated to see if more rows matched."
        ),
    )
    truncated: bool = False
