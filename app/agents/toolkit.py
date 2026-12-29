import tempfile
from dataclasses import dataclass
from datetime import date
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID

from anyio import to_thread
from pydantic import BaseModel
from pydantic_core import to_jsonable_python
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.databases.executor import DatabaseQueryError
from app.databases.formatter import filter_visible_columns
from app.db.models import (
    Document,
    DocumentChunk,
    DocumentImage,
    DocumentProfile,
    DocumentWorkspace,
    ProcessingRun,
    Workspace,
    WorkspaceMembership,
)
from app.documents.intelligence import DOC_CATEGORIES, DOC_CATEGORY_SET
from app.documents.version_temporal import parse_as_of_date
from app.documents.versions import load_document_version_detail
from app.infrastructure.storage import ObjectNotFoundError, ObjectTooLargeError, StorageError
from app.mcp.auth import McpPrincipal
from app.mcp.documents import DocumentSummary, format_documents
from app.mcp.documents import find_documents as search_documents
from app.mcp.overview import (
    DocumentReport,
    WorkspaceSummary,
    format_document_report,
    format_workspaces,
)
from app.mcp.runtime import McpRuntime
from app.mcp.schemas import (
    ChunkItem,
    ChunkVersionSignal,
    DatabaseConnectionItem,
    DatabaseTableSummaryItem,
    DescribeDatabaseSchemaOutput,
    DescribeDocumentOutput,
    DocumentImageItem,
    DocumentItem,
    DocumentLinkOutput,
    DocumentOutlineOutput,
    EvidenceStatus,
    FindDocumentsOutput,
    FindRelatedDocumentsOutput,
    ListDatabasesOutput,
    ListImagesOutput,
    ListQueryableFilesOutput,
    ListWorkspacesOutput,
    MatchedEntityItem,
    OutlineHeadingItem,
    QueryableFileItem,
    QueryableTableInfo,
    QueryDatabaseOutput,
    QueryRowsOutput,
    ReadDocumentOutput,
    RelatedDocumentItem,
    RelationPathItem,
    RelationStepItem,
    SearchChunksOutput,
    VersionSiblingItem,
    WorkspaceItem,
)
from app.processing.service import derived_document_status
from app.retrieval.catalogue import format_catalogue, format_values, mentions_document_id
from app.retrieval.format import (
    CitationIndex,
    format_context,
    format_outline,
    navigation_footer,
    navigation_hint,
    version_hint,
)
from app.retrieval.navigation import DocumentNotFound, DocumentNotNavigable
from app.retrieval.relations import (
    RelatedDocumentInfo,
    RelatedDocumentsResult,
)
from app.retrieval.relations import (
    find_related_documents as traverse_related_documents,
)
from app.retrieval.schemas import ContextSource
from app.retrieval.sql import (
    ROW_STORED_MEDIA_TYPES,
    Catalogue,
    RowQueryError,
    RowQueryResult,
    catalogue_entries,
)
from app.security.authorization import (
    ROLE_PERMISSIONS,
    WorkspacePermission,
    insufficient_workspace_permission_error,
)
from app.visuals import (
    VisualValidationError,
    render_visual_png,
    summarize_visual,
    validate_visual_spec,
)

if TYPE_CHECKING:
    from app.db.models import User
    from app.infrastructure.storage import ArtifactStorage


class ToolRejection(RuntimeError):
    """A failure the calling model could correct, message addressed to it."""


@dataclass(frozen=True)
class ImagePayload:
    data: bytes
    media_type: str
    text: str


@dataclass(frozen=True)
class StructuredResult[T: BaseModel]:
    """A tool's text for the model alongside its structured payload.

    ``text`` is byte-for-byte what the text tool already returned; the
    structured side is what the MCP server publishes as ``structuredContent``,
    so the harness keeps reading only ``text``.
    """

    text: str
    structured: T


@dataclass(frozen=True)
class ServedSource:
    """One citable source a tool actually handed the model in this turn.

    ``index`` is the label the model sees (``[1]``); the harness renumbers
    across tool calls so a citation in the answer can only mean one row.
    """

    index: int
    chunk_id: UUID
    document_id: UUID
    workspace_id: UUID
    filename: str | None
    ordinal: int
    section_path: list[str]
    page_numbers: list[int]


@dataclass(frozen=True)
class ToolOutcome:
    """A tool's text for the model, plus the sources that text cites.

    Tools that return no citable evidence (metadata, computed aggregates,
    listings) carry an empty tuple; the harness uses that to decide whether
    an answer can be grounded at all.
    """

    text: str
    sources: tuple[ServedSource, ...] = ()
    visuals: tuple[dict[str, Any], ...] = ()
    structured: BaseModel | None = None


def _served_sources(
    sources: list[ContextSource], indices: dict[UUID, int]
) -> tuple[ServedSource, ...]:
    return tuple(
        ServedSource(
            index=indices[source.chunk_id],
            chunk_id=source.chunk_id,
            document_id=source.document_id,
            workspace_id=source.workspace_id,
            filename=source.filename,
            ordinal=source.ordinal,
            section_path=list(source.section_path),
            page_numbers=list(source.page_numbers),
        )
        for source in sources
    )


def _chunk_items(sources: list[ContextSource], indices: dict[UUID, int]) -> list[ChunkItem]:
    """The structured counterpart of the sources a text tool just rendered.

    ``text`` is the unescaped chunk body; :func:`format_context` escapes it
    only inside the ``<untrusted_document_text>`` envelope of the text output.
    """
    items: list[ChunkItem] = []
    for source in sources:
        kind: Literal["text", "heading"] = "text"
        if source.is_heading_only:
            kind = "heading"
        signal: ChunkVersionSignal | None = None
        if source.version_status is not None:
            signal = ChunkVersionSignal(
                status=source.version_status,
                group_name=source.version_group_name,
                version_rank=source.version_rank,
                version_count=source.version_count,
                latest_document_id=(
                    str(source.latest_document_id)
                    if source.latest_document_id is not None
                    else None
                ),
                latest_filename=source.latest_filename,
                valid_from=(
                    source.valid_from.isoformat() if source.valid_from is not None else None
                ),
                valid_to=source.valid_to.isoformat() if source.valid_to is not None else None,
                temporal_status=source.temporal_status,
            )
        items.append(
            ChunkItem(
                index=indices[source.chunk_id],
                chunk_id=str(source.chunk_id),
                document_id=str(source.document_id),
                workspace_id=str(source.workspace_id),
                filename=source.filename,
                ordinal=source.ordinal,
                kind=kind,
                score=float(source.score),
                page_numbers=list(source.page_numbers),
                section_path=list(source.section_path),
                version_signal=signal,
                text=source.text,
            )
        )
    return items


def _row_query_output(outcome: RowQueryResult) -> QueryRowsOutput:
    """The JSON-safe rows a query returned, whether cited or computed."""
    columns: list[str] = []
    rows: list[dict[str, Any]] = []
    if outcome.sources:
        for result in outcome.sources:
            for column in result.columns or list(result.data.keys()):
                if column not in columns:
                    columns.append(column)
        rows = [to_jsonable_python(dict(result.data), fallback=str) for result in outcome.sources]
    elif outcome.values:
        columns = list(outcome.columns) or list(outcome.values[0].keys())
        rows = [to_jsonable_python(dict(value), fallback=str) for value in outcome.values]
    else:
        columns = list(outcome.columns)
    return QueryRowsOutput(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=outcome.truncated,
    )


_EVIDENCE_STATUSES = frozenset({"grounded", "low_confidence_only", "no_qualifying_evidence"})


def _evidence_status(raw: Any, *, has_sources: bool) -> EvidenceStatus:
    """Trust a retriever's status when it is one of ours, else derive it."""
    if raw in _EVIDENCE_STATUSES:
        return cast(EvidenceStatus, raw)
    return "grounded" if has_sources else "no_qualifying_evidence"


def _clean_filter_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _validated_filters(
    *,
    doc_category: str | None = None,
    entity: str | None = None,
    document_number: str | None = None,
    effective_from: date | None = None,
    effective_to: date | None = None,
) -> dict[str, Any]:
    """Normalize the typed document filters, or reject them for the model.

    The messages are addressed to the calling model so a bad category or an
    inverted date range produces a retry with corrected arguments instead of a
    failed run. ``app.documents.filters`` repeats these checks where it builds
    the SQL predicate; doing them here keeps the MCP and harness surfaces
    consistent even when a retriever stub does not go through it.
    """
    category = _clean_filter_text(doc_category)
    if category is not None and category not in DOC_CATEGORY_SET:
        raise ToolRejection(
            f"Unknown doc_category {category!r}. Valid categories: {', '.join(DOC_CATEGORIES)}."
        )
    try:
        start = parse_as_of_date(effective_from)
        end = parse_as_of_date(effective_to)
    except ValueError as exc:
        raise ToolRejection(
            "effective_from and effective_to must be ISO dates in YYYY-MM-DD format."
        ) from exc
    if start is not None and end is not None and start > end:
        raise ToolRejection("effective_from must be on or before effective_to.")
    return {
        "doc_category": category,
        "entity": _clean_filter_text(entity),
        "document_number": _clean_filter_text(document_number),
        "effective_from": start,
        "effective_to": end,
    }


def _filter_kwargs(filters: dict[str, Any]) -> dict[str, Any]:
    """Only the filters actually set, so legacy retriever stubs still accept the call."""
    return {name: value for name, value in filters.items() if value is not None}


def _filter_output(filters: dict[str, Any]) -> dict[str, Any]:
    """The applied filters as the JSON-safe fields both output schemas share."""
    start = filters["effective_from"]
    end = filters["effective_to"]
    return {
        "doc_category": filters["doc_category"],
        "entity": filters["entity"],
        "document_number": filters["document_number"],
        "effective_from": start.isoformat() if start is not None else None,
        "effective_to": end.isoformat() if end is not None else None,
    }


def _criteria_text(
    filters: dict[str, Any],
    *,
    as_of: date | None = None,
    pattern: str | None = None,
) -> str | None:
    """A compact, human-readable list of what a query was narrowed by."""
    parts: list[str] = []
    if pattern:
        parts.append(f"pattern={pattern!r}")
    if filters["doc_category"]:
        parts.append(f"doc_category={filters['doc_category']}")
    if filters["entity"]:
        parts.append(f"entity={filters['entity']!r}")
    if filters["document_number"]:
        parts.append(f"document_number={filters['document_number']!r}")
    if filters["effective_from"] is not None:
        parts.append(f"effective_from={filters['effective_from'].isoformat()}")
    if filters["effective_to"] is not None:
        parts.append(f"effective_to={filters['effective_to'].isoformat()}")
    if as_of is not None:
        parts.append(f"as_of={as_of.isoformat()}")
    return ", ".join(parts) if parts else None


def _score_text(
    *,
    top_score: float | None,
    min_score_applied: float | None,
    grounded_score_threshold: float | None,
) -> str | None:
    parts: list[str] = []
    if top_score is not None:
        parts.append(f"top_score={top_score:.3f}")
    if min_score_applied is not None:
        parts.append(f"min_score_applied={min_score_applied:.3f}")
    if grounded_score_threshold is not None:
        parts.append(f"grounded_score_threshold={grounded_score_threshold:.3f}")
    return " ".join(parts) if parts else None


def _low_confidence_banner(
    *,
    top_score: float | None,
    grounded_score_threshold: float | None,
    reason: str | None,
) -> str:
    scores = _score_text(
        top_score=top_score,
        min_score_applied=None,
        grounded_score_threshold=grounded_score_threshold,
    )
    detail = f" ({scores})" if scores else ""
    why = reason or "the matches are below the calibrated grounding floor"
    return (
        f"[evidence_status=low_confidence_only] Weak evidence: {why}{detail}. "
        "These passages are for locating text only: verify every claim inside the "
        "cited source, and do not overclaim or extrapolate beyond it."
    )


def _outcome_method(retriever: Any, outcome_name: str, legacy_name: str) -> Any:
    """The outcome-returning method when it is safe to call, else ``None``.

    Test stubs subclass the real retriever but override only the legacy method
    and skip ``__init__``; after the outcome method lands on the base class an
    inherited copy would run against an uninitialized instance. When the class
    overrides the legacy method but not the outcome one, the stub speaks the
    legacy protocol, so the caller falls back to it.
    """
    method = getattr(retriever, outcome_name, None)
    if method is None:
        return None
    own = type(retriever).__dict__
    if legacy_name in own and outcome_name not in own:
        return None
    return method


def _format_served_context(
    sources: list[ContextSource],
    *,
    start_index: int,
    citations: CitationIndex | None,
) -> tuple[str, dict[UUID, int]]:
    if citations is not None:
        seen_docs: set[tuple[UUID, UUID]] | None = citations.seen_docs
        indices, already_seen = citations.assign(sources)
    else:
        seen_docs = None
        indices = CitationIndex(start_index).indices_for(sources)
        already_seen = None
    body = format_context(
        sources,
        indices,
        already_seen=already_seen,
        already_seen_docs=seen_docs,
    )
    return body, indices


async def _scoped_document(
    session: AsyncSession,
    *,
    user: "User",
    workspace_ids: list[UUID],
    document_id: UUID,
    permission: WorkspacePermission,
) -> tuple[Document, DocumentWorkspace]:
    """The document a tool may touch, and the workspace it was found in.

    The caller's scope says where to look; the role permission says what may
    be done there. Both are in the query, so naming no workspace cannot widen
    what a role may do -- a viewer finds a document through ``read`` and still
    cannot download it -- and a document linked into several workspaces
    resolves through the one that grants the permission.

    The failure is the same for "not yours" and "does not exist".
    """
    rows = (
        await session.execute(
            select(Document, DocumentWorkspace, WorkspaceMembership.role)
            .join(
                DocumentWorkspace,
                DocumentWorkspace.document_id == Document.id,
            )
            .join(
                WorkspaceMembership,
                WorkspaceMembership.workspace_id == DocumentWorkspace.workspace_id,
            )
            .where(
                Document.id == document_id,
                DocumentWorkspace.workspace_id.in_(workspace_ids),
                WorkspaceMembership.user_id == user.id,
            )
            .order_by(DocumentWorkspace.workspace_id.asc())
        )
    ).all()
    if not rows:
        raise ToolRejection("No such document in the workspaces this key can read.")
    allowed = [row for row in rows if permission in ROLE_PERMISSIONS.get(row[2], frozenset())]
    if not allowed:
        # Found, but the role here does not reach that far. Saying so is safe:
        # the workspace is already inside this key's scope.
        raise ToolRejection(insufficient_workspace_permission_error().detail or "Forbidden.")
    document, document_link, _role = allowed[0]
    if document.deleted_at is not None or document_link.deleted_at is not None:
        raise ToolRejection("That document is being deleted and can no longer be read.")
    return document, document_link


def _artifact_bytes(storage: "ArtifactStorage", bucket: str, key: str, max_bytes: int) -> bytes:
    with tempfile.TemporaryDirectory(prefix="mcp-image-") as folder:
        path = Path(folder) / "artifact"
        storage.download_file(path, bucket=bucket, key=key, max_bytes=max_bytes)
        return path.read_bytes()


_STRUCTURED_SEMANTIC_COL_KEYS = frozenset(
    {"description", "unit", "enum_values", "semantic_role"}
)


def _project_structured_columns(
    columns: list[dict[str, Any]],
    *,
    include_semantic_docs: bool,
    include_samples: bool,
) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for col in columns:
        item = dict(col)
        if not include_samples:
            item.pop("sample_values", None)
        if not include_semantic_docs:
            for key in _STRUCTURED_SEMANTIC_COL_KEYS:
                item.pop(key, None)
        projected.append(item)
    return projected


class AgentToolKit:
    def __init__(self, runtime: McpRuntime, principal: McpPrincipal) -> None:
        self._runtime = runtime
        self._principal = principal

    @property
    def row_queries(self) -> bool:
        return self._runtime.row_query is not None

    @property
    def workspace_databases(self) -> bool:
        return self._runtime.database_service is not None

    async def has_workspace_databases(self) -> bool:
        service = self._runtime.database_service
        if service is None or not self._principal.workspace_ids:
            return False
        async with self._runtime.session_factory() as session:
            return await service.has_enabled_connections(session, self._principal.workspace_ids)

    async def connected_databases_hint(self, *, workspace_id: UUID | None = None) -> str:
        service = self._runtime.database_service
        if service is None:
            return ""
        scope = self._scope(workspace_id)
        if not scope:
            return ""
        async with self._runtime.session_factory() as session:
            return await service.format_connection_hint(session, workspace_ids=scope)

    @property
    def default_search_limit(self) -> int:
        return self._runtime.settings.max_context_chunks

    async def search_context(
        self,
        *,
        query: str,
        limit: int,
        workspace_id: UUID | None = None,
        document_id: UUID | None = None,
        min_score: float | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
        doc_category: str | None = None,
        entity: str | None = None,
        document_number: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        start_index: int = 1,
        citations: CitationIndex | None = None,
    ) -> ToolOutcome:
        as_of_text = as_of.isoformat() if as_of is not None else None
        filters = _validated_filters(
            doc_category=doc_category,
            entity=entity,
            document_number=document_number,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        output_filters = _filter_output(filters)
        criteria = _criteria_text(filters, as_of=as_of)
        scope = self._scope(workspace_id)
        if not scope:
            reason = "No searchable workspace is in scope for this API key."
            return ToolOutcome(
                text=reason,
                structured=SearchChunksOutput(
                    query=query,
                    chunks=[],
                    as_of=as_of_text,
                    evidence_status="no_qualifying_evidence",
                    abstention_reason=reason,
                    **output_filters,
                ),
            )
        retriever = self._runtime.retriever
        call_kwargs: dict[str, Any] = {
            "budget": self._runtime.settings.max_context_sources,
            "min_score": min_score,
            "document_id": document_id,
            "include_superseded": include_superseded,
            "as_of": as_of,
            **_filter_kwargs(filters),
        }
        top_score: float | None = None
        min_score_applied: float | None = None
        grounded_threshold: float | None = None
        abstention_reason: str | None = None
        outcome_method = _outcome_method(retriever, "retrieve_with_outcome", "retrieve")
        if outcome_method is not None:
            try:
                outcome = await outcome_method(query, scope, limit, **call_kwargs)
            except ValueError as exc:
                raise ToolRejection(str(exc)) from exc
            sources = list(getattr(outcome, "sources", ()) or ())
            status = _evidence_status(
                getattr(outcome, "evidence_status", None), has_sources=bool(sources)
            )
            abstention_reason = getattr(outcome, "abstention_reason", None)
            top_score = getattr(outcome, "top_score", None)
            min_score_applied = getattr(outcome, "min_score_applied", None)
            grounded_threshold = getattr(outcome, "grounded_score_threshold", None)
        else:
            try:
                sources = list(await retriever.retrieve(query, scope, limit, **call_kwargs))
            except ValueError as exc:
                raise ToolRejection(str(exc)) from exc
            status = "grounded" if sources else "no_qualifying_evidence"
            if sources:
                top_score = max(float(source.score) for source in sources)
            min_score_applied = min_score
        if not sources and status != "no_qualifying_evidence":
            status = "no_qualifying_evidence"
        if status == "no_qualifying_evidence":
            reason = abstention_reason or "No relevant source matched the query."
            base = (
                f"No relevant sources were found as of {as_of_text}."
                if as_of_text is not None
                else "No relevant sources were found."
            )
            details = [f"reason: {reason}"]
            if criteria:
                details.append(f"criteria: {criteria}")
            scores = _score_text(
                top_score=top_score,
                min_score_applied=min_score_applied,
                grounded_score_threshold=grounded_threshold,
            )
            if scores:
                details.append(scores)
            return ToolOutcome(
                text=(
                    f"{base} [evidence_status=no_qualifying_evidence] "
                    + "; ".join(details)
                    + ". This is a verified 0-match result: do not speculate or cite "
                    "unrelated passages."
                ),
                structured=SearchChunksOutput(
                    query=query,
                    chunks=[],
                    as_of=as_of_text,
                    evidence_status="no_qualifying_evidence",
                    abstention_reason=reason,
                    top_score=top_score,
                    min_score_applied=min_score_applied,
                    grounded_score_threshold=grounded_threshold,
                    **output_filters,
                ),
            )
        body, indices = _format_served_context(
            sources, start_index=start_index, citations=citations
        )
        parts = [body]
        for extra_hint in (navigation_hint(sources, indices), version_hint(sources, indices)):
            if extra_hint:
                parts.append(extra_hint)
        if status == "low_confidence_only":
            parts.insert(
                0,
                _low_confidence_banner(
                    top_score=top_score,
                    grounded_score_threshold=grounded_threshold,
                    reason=abstention_reason,
                ),
            )
        return ToolOutcome(
            text="\n\n".join(parts),
            sources=_served_sources(sources, indices),
            structured=SearchChunksOutput(
                query=query,
                chunks=_chunk_items(sources, indices),
                as_of=as_of_text,
                evidence_status=status,
                abstention_reason=abstention_reason,
                top_score=top_score,
                min_score_applied=min_score_applied,
                grounded_score_threshold=grounded_threshold,
                **output_filters,
            ),
        )

    async def search_text(
        self,
        *,
        query: str,
        limit: int,
        workspace_id: UUID | None = None,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
        doc_category: str | None = None,
        entity: str | None = None,
        document_number: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        start_index: int = 1,
        citations: CitationIndex | None = None,
    ) -> ToolOutcome:
        as_of_text = as_of.isoformat() if as_of is not None else None
        filters = _validated_filters(
            doc_category=doc_category,
            entity=entity,
            document_number=document_number,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        output_filters = _filter_output(filters)
        criteria = _criteria_text(filters, as_of=as_of)
        scope = self._scope(workspace_id)
        if not scope:
            reason = "No searchable workspace is in scope for this API key."
            return ToolOutcome(
                text=reason,
                structured=SearchChunksOutput(
                    query=query,
                    chunks=[],
                    as_of=as_of_text,
                    evidence_status="no_qualifying_evidence",
                    abstention_reason=reason,
                    **output_filters,
                ),
            )
        retriever = self._runtime.retriever
        call_kwargs: dict[str, Any] = {
            "document_id": document_id,
            "include_superseded": include_superseded,
            "as_of": as_of,
            **_filter_kwargs(filters),
        }
        abstention_reason: str | None = None
        outcome_method = _outcome_method(retriever, "search_text_with_outcome", "search_text")
        if outcome_method is not None:
            try:
                outcome = await outcome_method(query, scope, limit, **call_kwargs)
            except ValueError as exc:
                raise ToolRejection(str(exc)) from exc
            sources = list(getattr(outcome, "sources", ()) or ())
            status = _evidence_status(
                getattr(outcome, "evidence_status", None), has_sources=bool(sources)
            )
            abstention_reason = getattr(outcome, "abstention_reason", None)
            top_score = getattr(outcome, "top_score", None)
            min_score_applied = getattr(outcome, "min_score_applied", None)
            grounded_threshold = getattr(outcome, "grounded_score_threshold", None)
        else:
            try:
                sources = list(await retriever.search_text(query, scope, limit, **call_kwargs))
            except ValueError as exc:
                raise ToolRejection(str(exc)) from exc
            status = "grounded" if sources else "no_qualifying_evidence"
            top_score = max((float(source.score) for source in sources), default=None)
            min_score_applied = None
            grounded_threshold = None
        if not sources and status != "no_qualifying_evidence":
            status = "no_qualifying_evidence"
        if status == "no_qualifying_evidence":
            as_of_note = f" as of {as_of_text}" if as_of_text is not None else ""
            reason = abstention_reason or "No chunk contains the literal text or its terms."
            details = [f"reason: {reason}"]
            if criteria:
                details.append(f"criteria: {criteria}")
            return ToolOutcome(
                text=(
                    f"No chunk contains the literal text {query!r} or enough "
                    f"of its terms{as_of_note}. This search is lexical; use search_context "
                    f"for a paraphrase. [evidence_status=no_qualifying_evidence] "
                    + "; ".join(details)
                    + "."
                ),
                structured=SearchChunksOutput(
                    query=query,
                    chunks=[],
                    as_of=as_of_text,
                    evidence_status="no_qualifying_evidence",
                    abstention_reason=reason,
                    top_score=top_score,
                    min_score_applied=min_score_applied,
                    grounded_score_threshold=grounded_threshold,
                    **output_filters,
                ),
            )
        body, indices = _format_served_context(
            sources, start_index=start_index, citations=citations
        )
        parts = [body]
        v_hint = version_hint(sources, indices)
        if v_hint:
            parts.append(v_hint)
        if status == "low_confidence_only":
            parts.insert(
                0,
                _low_confidence_banner(
                    top_score=top_score,
                    grounded_score_threshold=grounded_threshold,
                    reason=abstention_reason,
                ),
            )
        return ToolOutcome(
            text="\n\n".join(parts),
            sources=_served_sources(sources, indices),
            structured=SearchChunksOutput(
                query=query,
                chunks=_chunk_items(sources, indices),
                as_of=as_of_text,
                evidence_status=status,
                abstention_reason=abstention_reason,
                top_score=top_score,
                min_score_applied=min_score_applied,
                grounded_score_threshold=grounded_threshold,
                **output_filters,
            ),
        )

    async def read_document(
        self,
        *,
        document_id: UUID,
        workspace_id: UUID | None = None,
        start_ordinal: int = 0,
        limit: int = 20,
        start_index: int = 1,
        citations: CitationIndex | None = None,
    ) -> ToolOutcome:
        scope = self._scope(workspace_id)
        window = await self._runtime.navigator.read_window(
            document_id=document_id,
            workspace_ids=scope,
            start_ordinal=start_ordinal,
            limit=limit,
        )
        window_workspace = window.workspace_id
        if window_workspace is None and window.sources:
            window_workspace = window.sources[0].workspace_id
        window_filename = window.filename
        if window_filename is None and window.sources:
            window_filename = window.sources[0].filename
        structured_workspace = str(window_workspace) if window_workspace is not None else None
        if not window.sources:
            return ToolOutcome(
                text=navigation_footer(window),
                structured=ReadDocumentOutput(
                    document_id=str(document_id),
                    workspace_id=structured_workspace,
                    filename=window_filename,
                    total_chunks=window.total,
                    next_ordinal=window.next_ordinal,
                    chunks=[],
                ),
            )
        body, indices = _format_served_context(
            window.sources, start_index=start_index, citations=citations
        )
        parts = [body]
        v_hint = version_hint(window.sources, indices)
        if v_hint:
            parts.append(v_hint)
        parts.append(navigation_footer(window))
        return ToolOutcome(
            text="\n\n".join(parts),
            sources=_served_sources(window.sources, indices),
            structured=ReadDocumentOutput(
                document_id=str(document_id),
                workspace_id=structured_workspace,
                filename=window_filename,
                total_chunks=window.total,
                next_ordinal=window.next_ordinal,
                chunks=_chunk_items(window.sources, indices),
            ),
        )

    async def get_document_outline(
        self, *, document_id: UUID, workspace_id: UUID | None = None, limit: int = 200
    ) -> str:
        result = await self.get_document_outline_structured(
            document_id=document_id,
            workspace_id=workspace_id,
            limit=limit,
        )
        return result.text

    async def get_document_outline_structured(
        self, *, document_id: UUID, workspace_id: UUID | None = None, limit: int = 200
    ) -> StructuredResult[DocumentOutlineOutput]:
        scope = self._scope(workspace_id)
        try:
            outline = await self._runtime.navigator.outline(
                document_id=document_id,
                workspace_ids=scope,
                limit=limit,
            )
        except (DocumentNotFound, DocumentNotNavigable) as exc:
            raise ToolRejection(str(exc)) from exc
        if outline.workspace_id is not None:
            outline_workspace: str | None = str(outline.workspace_id)
        elif workspace_id is not None:
            outline_workspace = str(workspace_id)
        else:
            outline_workspace = None
        return StructuredResult(
            text=format_outline(outline),
            structured=DocumentOutlineOutput(
                document_id=str(document_id),
                workspace_id=outline_workspace,
                filename=outline.filename,
                total_chunks=outline.total_chunks,
                page_count=outline.page_count,
                section_count=outline.section_count,
                truncated=outline.truncated,
                headings=[
                    OutlineHeadingItem(
                        ordinal=section.ordinal,
                        title=section.section_path[-1] if section.section_path else "",
                        section_path=list(section.section_path),
                        page_numbers=[section.page] if section.page is not None else [],
                        chunks=section.chunks,
                    )
                    for section in outline.sections
                ],
            ),
        )

    async def list_queryable_files(
        self,
        *,
        workspace_id: UUID | None = None,
        offset: int = 0,
        limit: int = 100,
        pattern: str | None = None,
    ) -> str:
        result = await self.list_queryable_files_structured(
            workspace_id=workspace_id, offset=offset, limit=limit, pattern=pattern
        )
        return result.text

    async def list_queryable_files_structured(
        self,
        *,
        workspace_id: UUID | None = None,
        offset: int = 0,
        limit: int = 100,
        pattern: str | None = None,
    ) -> StructuredResult[ListQueryableFilesOutput]:
        runtime = self._runtime
        scope = tuple(self._scope(workspace_id))
        if not scope:
            return StructuredResult(
                text=format_catalogue(
                    Catalogue(entries=[], hidden=0),
                    header="Queryable files:",
                    queryable=runtime.row_query is not None,
                ),
                structured=ListQueryableFilesOutput(
                    files=[],
                    offset=offset,
                    hidden=0,
                    queryable=runtime.row_query is not None,
                ),
            )
        catalogue = await self._catalogue_for(scope, offset=offset, limit=limit, pattern=pattern)
        body = format_catalogue(
            catalogue, header="Queryable files:", queryable=runtime.row_query is not None
        )
        if offset:
            body = f"{body}\n(showing from offset {offset})"
        return StructuredResult(
            text=body,
            structured=ListQueryableFilesOutput(
                files=[
                    QueryableFileItem(
                        document_id=str(entry.document_id),
                        workspace_id=str(entry.workspace_id),
                        filename=entry.filename,
                        media_type=entry.media_type or None,
                        sheet=entry.sheet,
                        row_count=entry.row_count,
                        columns=list(entry.columns),
                    )
                    for entry in catalogue.entries
                ],
                offset=offset,
                hidden=catalogue.hidden,
                queryable=runtime.row_query is not None,
            ),
        )

    async def find_documents(
        self,
        *,
        pattern: str | None = None,
        workspace_id: UUID | None = None,
        limit: int = 20,
        as_of: date | None = None,
        doc_category: str | None = None,
        entity: str | None = None,
        document_number: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> str:
        result = await self.find_documents_structured(
            pattern=pattern,
            workspace_id=workspace_id,
            limit=limit,
            as_of=as_of,
            doc_category=doc_category,
            entity=entity,
            document_number=document_number,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        return result.text

    async def find_documents_structured(
        self,
        *,
        pattern: str | None = None,
        workspace_id: UUID | None = None,
        limit: int = 20,
        as_of: date | None = None,
        doc_category: str | None = None,
        entity: str | None = None,
        document_number: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> StructuredResult[FindDocumentsOutput]:
        as_of_text = as_of.isoformat() if as_of is not None else None
        filters = _validated_filters(
            doc_category=doc_category,
            entity=entity,
            document_number=document_number,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        output_filters = _filter_output(filters)
        scope = self._scope(workspace_id)
        if not scope:
            scope_reason = "No searchable workspace is in scope for this API key."
            return StructuredResult(
                text=scope_reason,
                structured=FindDocumentsOutput(
                    pattern=pattern,
                    total=0,
                    documents=[],
                    as_of=as_of_text,
                    evidence_status="no_qualifying_evidence",
                    abstention_reason=scope_reason,
                    **output_filters,
                ),
            )
        async with self._runtime.session_factory() as session:
            try:
                summaries, total = await search_documents(
                    session,
                    scope,
                    pattern=pattern,
                    limit=limit,
                    as_of=as_of,
                    **_filter_kwargs(filters),
                )
            except ValueError as exc:
                raise ToolRejection(str(exc)) from exc
        criteria = _criteria_text(filters, as_of=as_of, pattern=pattern)
        if summaries:
            abstention: str | None = None
        elif criteria:
            abstention = f"No document matched {criteria}."
        else:
            abstention = "No documents are in scope for this API key."
        return StructuredResult(
            text=format_documents(
                summaries,
                total=total,
                pattern=pattern,
                queryable=self.row_queries,
                as_of=as_of,
                doc_category=filters["doc_category"],
                entity=filters["entity"],
                document_number=filters["document_number"],
                effective_from=filters["effective_from"],
                effective_to=filters["effective_to"],
            ),
            structured=FindDocumentsOutput(
                pattern=pattern,
                total=total,
                documents=[self._document_item(summary) for summary in summaries],
                as_of=as_of_text,
                evidence_status="grounded" if summaries else "no_qualifying_evidence",
                abstention_reason=abstention,
                **output_filters,
            ),
        )

    @staticmethod
    def _document_item(summary: DocumentSummary) -> DocumentItem:
        doc_type = summary.doc_subtype or (
            summary.doc_category.replace("_", " ")
            if summary.doc_category and summary.doc_category != "other"
            else None
        )
        signal = summary.version_signal
        return DocumentItem(
            document_id=str(summary.document_id),
            workspace_id=str(summary.workspace_id),
            filename=summary.filename,
            status=summary.status,
            size_bytes=summary.size_bytes,
            media_type=summary.media_type,
            title=summary.title,
            entities=list(summary.primary_entities),
            doc_type=doc_type,
            period=summary.period_label,
            is_latest=signal.is_latest if signal is not None else None,
            is_superseded=signal.is_superseded if signal is not None else False,
            latest_document_id=(str(signal.latest_document_id) if signal is not None else None),
            version_rank=signal.version_rank if signal is not None else None,
            version_count=signal.version_count if signal is not None else None,
            version_relation=signal.relation_kind if signal is not None else None,
            is_row_stored=summary.is_row_stored,
            row_count=summary.row_count,
            valid_from=(
                signal.valid_from.isoformat()
                if signal is not None and signal.valid_from is not None
                else None
            ),
            valid_to=(
                signal.valid_to.isoformat()
                if signal is not None and signal.valid_to is not None
                else None
            ),
            temporal_status=signal.temporal_status if signal is not None else None,
            document_number=getattr(summary, "document_number", None),
            effective_date=getattr(summary, "effective_date", None),
        )

    async def find_related_documents(
        self,
        *,
        document_id: UUID | None = None,
        entity: str | None = None,
        relation_types: list[str] | None = None,
        max_hops: int = 1,
        as_of: str | None = None,
        include_mentioned: bool = False,
        workspace_id: UUID | None = None,
        limit: int = 25,
    ) -> str:
        result = await self.find_related_documents_structured(
            document_id=document_id,
            entity=entity,
            relation_types=relation_types,
            max_hops=max_hops,
            as_of=as_of,
            include_mentioned=include_mentioned,
            workspace_id=workspace_id,
            limit=limit,
        )
        return result.text

    async def find_related_documents_structured(
        self,
        *,
        document_id: UUID | None = None,
        entity: str | None = None,
        relation_types: list[str] | None = None,
        max_hops: int = 1,
        as_of: str | None = None,
        include_mentioned: bool = False,
        workspace_id: UUID | None = None,
        limit: int = 25,
    ) -> StructuredResult[FindRelatedDocumentsOutput]:
        scope = self._scope(workspace_id)
        if not scope:
            empty = FindRelatedDocumentsOutput(
                status="no_qualifying_evidence",
                max_hops=max_hops,
                relation_types=list(relation_types or []),
                as_of=as_of,
                seed_document_id=str(document_id) if document_id is not None else None,
                entity_query=entity,
            )
            return StructuredResult(
                text="No searchable workspace is in scope for this API key.",
                structured=empty,
            )

        async with self._runtime.session_factory() as session:
            try:
                outcome = await traverse_related_documents(
                    session,
                    workspace_ids=scope,
                    document_id=document_id,
                    entity=entity,
                    relation_types=relation_types,
                    max_hops=max_hops,
                    as_of=as_of,
                    include_mentioned=include_mentioned,
                    limit=limit,
                )
            except ValueError as exc:
                raise ToolRejection(str(exc)) from exc

        return StructuredResult(
            text=self._format_related_documents(outcome),
            structured=self._related_documents_output(outcome),
        )

    @staticmethod
    def _related_doc_item(doc: RelatedDocumentInfo) -> RelatedDocumentItem:
        return RelatedDocumentItem(
            document_id=str(doc.document_id),
            workspace_id=str(doc.workspace_id),
            filename=doc.filename,
            title=doc.title,
            doc_category=doc.doc_category,
            document_number=doc.document_number,
            effective_date=doc.effective_date,
            hop=doc.hop,
            roles=list(doc.roles),
        )

    @classmethod
    def _related_documents_output(
        cls, outcome: RelatedDocumentsResult
    ) -> FindRelatedDocumentsOutput:
        return FindRelatedDocumentsOutput(
            status=outcome.status,
            max_hops=outcome.max_hops,
            relation_types=list(outcome.relation_types),
            as_of=outcome.as_of,
            seed_document_id=(
                str(outcome.seed_document_id) if outcome.seed_document_id is not None else None
            ),
            entity_query=outcome.entity_query,
            matched_entities=[
                MatchedEntityItem(
                    entity_id=str(item.entity_id),
                    workspace_id=str(item.workspace_id),
                    canonical_name=item.canonical_name,
                    entity_type=item.entity_type,
                    aliases=list(item.aliases),
                )
                for item in outcome.matched_entities
            ],
            seed_documents=[cls._related_doc_item(doc) for doc in outcome.seed_documents],
            related_documents=[cls._related_doc_item(doc) for doc in outcome.related_documents],
            paths=[
                RelationPathItem(
                    workspace_id=str(path.workspace_id),
                    hops=path.hops,
                    start_document_id=str(path.start_document_id),
                    end_document_id=str(path.end_document_id),
                    steps=[
                        RelationStepItem(
                            edge_id=str(step.edge_id),
                            source_document_id=str(step.source_document_id),
                            source_label=step.source_label,
                            target_document_id=str(step.target_document_id),
                            target_label=step.target_label,
                            relation_type=step.relation_type,
                            direction=step.direction,
                            confidence=step.confidence,
                            evidence_note=step.evidence_note,
                        )
                        for step in path.steps
                    ],
                )
                for path in outcome.paths
            ],
        )

    @staticmethod
    def _format_related_documents(outcome: RelatedDocumentsResult) -> str:
        if outcome.status == "no_qualifying_evidence":
            details: list[str] = []
            if outcome.entity_query:
                details.append(f"entity={outcome.entity_query!r}")
            if outcome.seed_document_id is not None:
                details.append(f"document_id={outcome.seed_document_id}")
            if outcome.relation_types:
                details.append(f"relation_types={','.join(outcome.relation_types)}")
            if outcome.as_of:
                details.append(f"as_of={outcome.as_of}")
            scope_note = f" ({', '.join(details)})" if details else ""
            return (
                f"No qualifying related documents or relation paths found{scope_note}. "
                "Status: no_qualifying_evidence."
            )

        lines: list[str] = []
        if outcome.matched_entities:
            names = ", ".join(
                f"{ent.canonical_name} [{ent.entity_type}] (id={ent.entity_id})"
                for ent in outcome.matched_entities
            )
            lines.append(f"Matched entities: {names}")

        if outcome.seed_documents:
            lines.append("Seed documents:")
            for doc in outcome.seed_documents:
                meta: list[str] = []
                if doc.document_number:
                    meta.append(doc.document_number)
                if doc.doc_category:
                    meta.append(doc.doc_category)
                if doc.roles:
                    meta.append(f"roles={','.join(doc.roles)}")
                if doc.effective_date:
                    meta.append(f"effective={doc.effective_date}")
                suffix = f" ({'; '.join(meta)})" if meta else ""
                lines.append(
                    f"- {doc.filename}{suffix} | document_id={doc.document_id} "
                    f"workspace_id={doc.workspace_id}"
                )

        if outcome.related_documents:
            lines.append("Related documents:")
            for doc in outcome.related_documents:
                meta = [f"hop={doc.hop}"]
                if doc.document_number:
                    meta.append(doc.document_number)
                if doc.doc_category:
                    meta.append(doc.doc_category)
                if doc.effective_date:
                    meta.append(f"effective={doc.effective_date}")
                lines.append(
                    f"- {doc.filename} ({'; '.join(meta)}) | document_id={doc.document_id} "
                    f"workspace_id={doc.workspace_id}"
                )

        if outcome.paths:
            lines.append("Directed paths:")
            for path in outcome.paths:
                chain = " ; ".join(
                    f"{step.source_label} [{step.source_document_id}] "
                    f"--[{step.relation_type} conf={step.confidence:.2f}]--> "
                    f"{step.target_label} [{step.target_document_id}]"
                    + (f" ({step.evidence_note})" if step.evidence_note else "")
                    for step in path.steps
                )
                lines.append(f"- (hop={path.hops}) {chain}")

        return "\n".join(lines)

    async def list_workspaces(self) -> str:
        result = await self.list_workspaces_structured()
        return result.text

    async def list_workspaces_structured(self) -> StructuredResult[ListWorkspacesOutput]:
        """The workspaces this credential may read, with their sizes.

        The document tools return a workspace_id but never a name, so without
        this a question about "the legal workspace" can only be answered by
        guessing which id belongs to it. Membership is the scope: the same rows
        that decided ``workspace_ids`` decide this list.
        """
        scope = tuple(self._principal.workspace_ids)
        if not scope:
            return StructuredResult(
                text="No workspaces are in scope for this API key.",
                structured=ListWorkspacesOutput(workspaces=[]),
            )
        async with self._runtime.session_factory() as session:
            rows = (
                await session.execute(
                    select(Workspace, WorkspaceMembership.role)
                    .join(
                        WorkspaceMembership,
                        WorkspaceMembership.workspace_id == Workspace.id,
                    )
                    .where(
                        Workspace.id.in_(scope),
                        WorkspaceMembership.user_id == self._principal.user.id,
                    )
                    .order_by(Workspace.slug)
                )
            ).all()
            counts: dict[UUID, int] = {}
            for workspace_id, total in (
                await session.execute(
                    select(DocumentWorkspace.workspace_id, func.count())
                    .join(Document, Document.id == DocumentWorkspace.document_id)
                    .where(
                        DocumentWorkspace.workspace_id.in_(scope),
                        DocumentWorkspace.deleted_at.is_(None),
                        Document.deleted_at.is_(None),
                    )
                    .group_by(DocumentWorkspace.workspace_id)
                )
            ).all():
                counts[workspace_id] = int(total)
        summaries = [
            WorkspaceSummary(
                workspace_id=workspace.id,
                slug=workspace.slug,
                name=workspace.name,
                role=role,
                description=workspace.description,
                documents=int(counts.get(workspace.id, 0)),
            )
            for workspace, role in rows
        ]
        return StructuredResult(
            text=format_workspaces(summaries),
            structured=ListWorkspacesOutput(
                workspaces=[
                    WorkspaceItem(
                        workspace_id=str(summary.workspace_id),
                        slug=summary.slug,
                        name=summary.name,
                        role=summary.role,
                        description=summary.description,
                        document_count=summary.documents,
                    )
                    for summary in summaries
                ]
            ),
        )

    async def describe_document(
        self,
        *,
        document_id: UUID,
        workspace_id: UUID | None = None,
        as_of: date | None = None,
    ) -> str:
        result = await self.describe_document_structured(
            document_id=document_id, workspace_id=workspace_id, as_of=as_of
        )
        return result.text

    async def describe_document_structured(
        self,
        *,
        document_id: UUID,
        workspace_id: UUID | None = None,
        as_of: date | None = None,
    ) -> StructuredResult[DescribeDocumentOutput]:
        """What the pipeline extracted, so absence is not mistaken for silence.

        ``find_documents`` reports whether a document is ready; this reports
        what ready actually contains. A scanned PDF with no text layer is
        ready and yields zero chunks, and a model that only sees "ready" will
        answer "the document does not mention it" to a question the extraction
        never gave it a chance to answer.
        """
        runtime = self._runtime
        scope_ids = self._scope(workspace_id)
        async with runtime.session_factory() as session:
            if hasattr(session, "execute") and scope_ids:
                joined_rows = (
                    await session.execute(
                        select(
                            Document,
                            DocumentWorkspace,
                            WorkspaceMembership.role,
                            Workspace,
                            ProcessingRun,
                            DocumentProfile,
                        )
                        .join(
                            DocumentWorkspace,
                            DocumentWorkspace.document_id == Document.id,
                        )
                        .join(
                            WorkspaceMembership,
                            WorkspaceMembership.workspace_id == DocumentWorkspace.workspace_id,
                        )
                        .outerjoin(Workspace, Workspace.id == DocumentWorkspace.workspace_id)
                        .outerjoin(
                            ProcessingRun,
                            ProcessingRun.id == Document.active_processing_run_id,
                        )
                        .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
                        .where(
                            Document.id == document_id,
                            DocumentWorkspace.workspace_id.in_(scope_ids),
                            WorkspaceMembership.user_id == self._principal.user.id,
                        )
                        .order_by(DocumentWorkspace.workspace_id.asc())
                    )
                ).all()
                if not joined_rows:
                    raise ToolRejection("No such document in the workspaces this key can read.")
                allowed_rows = [
                    r for r in joined_rows if "read" in ROLE_PERMISSIONS.get(r[2], frozenset())
                ]
                if not allowed_rows:
                    raise ToolRejection(
                        insufficient_workspace_permission_error().detail or "Forbidden."
                    )
                document, link, _role, workspace, run, profile = allowed_rows[0]
                if document.deleted_at is not None or link.deleted_at is not None:
                    raise ToolRejection(
                        "That document is being deleted and can no longer be read."
                    )
            else:
                document, link = await _scoped_document(
                    session,
                    user=self._principal.user,
                    workspace_ids=scope_ids,
                    document_id=document_id,
                    permission="read",
                )
                workspace = await session.get(Workspace, link.workspace_id)
                run = (
                    await session.get(ProcessingRun, document.active_processing_run_id)
                    if document.active_processing_run_id is not None
                    else None
                )
                profile = await session.get(DocumentProfile, document.id)
            chunks = 0
            if run is not None:
                if int(run.chunk_count or 0) > 0:
                    chunks = int(run.chunk_count)
                else:
                    chunks = int(
                        await session.scalar(
                            select(func.count())
                            .select_from(DocumentChunk)
                            .where(DocumentChunk.processing_run_id == run.id)
                        )
                        or 0
                    )
            if hasattr(session, "execute"):
                img_row = (
                    await session.execute(
                        select(
                            func.count(),
                            func.coalesce(
                                func.sum(case((DocumentImage.described.is_(True), 1), else_=0)),
                                0,
                            ),
                        ).where(DocumentImage.document_id == document.id)
                    )
                ).one()
                images = int(img_row[0] or 0)
                described = int(img_row[1] or 0)
            else:
                images = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(DocumentImage)
                        .where(DocumentImage.document_id == document.id)
                    )
                    or 0
                )
                described = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(DocumentImage)
                        .where(
                            DocumentImage.document_id == document.id,
                            DocumentImage.described.is_(True),
                        )
                    )
                    or 0
                )
            version_group, _ = await load_document_version_detail(
                session,
                workspace_id=link.workspace_id,
                document_id=document.id,
                as_of=as_of,
            )
            row_stored = document.detected_media_type in ROW_STORED_MEDIA_TYPES
            pages = 0
            sections = 0
            if not row_stored and run is not None:
                if hasattr(session, "execute") and hasattr(
                    runtime.navigator, "document_stats_in_session"
                ):
                    pages, sections = await runtime.navigator.document_stats_in_session(
                        session, run_id=run.id
                    )
                else:
                    outline = await runtime.navigator.outline(
                        document_id=document.id,
                        workspace_ids=[link.workspace_id],
                        limit=1,
                    )
                    pages = outline.page_count
                    sections = outline.section_count

        columns: list[str] = []
        tables: list[tuple[str, list[str], int]] = []
        if run is not None and run.csv_columns:
            tables = catalogue_entries(run.csv_columns, run.row_count)
            for _sheet, sheet_columns, _rows in tables:
                for column in sheet_columns:
                    if column not in columns:
                        columns.append(column)

        primary_entities: list[str] = []
        counterparties: list[str] = []
        if profile is not None:
            primary_entities = [
                str(e["name"])
                for e in (profile.primary_entities or [])
                if isinstance(e, dict) and isinstance(e.get("name"), str)
            ]
            counterparties = [
                str(e["name"])
                for e in (profile.counterparties or [])
                if isinstance(e, dict) and isinstance(e.get("name"), str)
            ]

        version_is_latest: bool | None = None
        version_temporal_status: str | None = None
        version_siblings: list[str] = []
        version_sibling_items: list[VersionSiblingItem] = []
        if version_group is not None:
            for member in version_group.members:
                if member.document_id == document.id:
                    version_is_latest = member.is_latest
                    version_temporal_status = member.temporal_status
                tags: list[str] = []
                if member.temporal_status:
                    tags.append(member.temporal_status)
                if member.period_label:
                    tags.append(member.period_label)
                if member.version_label:
                    tags.append(member.version_label)
                if member.is_latest:
                    tags.append("latest")
                if member.document_id == document.id:
                    tags.append("this document")
                tag_str = f" ({', '.join(tags)})" if tags else ""
                version_siblings.append(f"[{member.document_id}] {member.filename}{tag_str}")
                version_sibling_items.append(
                    VersionSiblingItem(
                        document_id=str(member.document_id),
                        filename=member.filename,
                        period_label=member.period_label,
                        version_label=member.version_label,
                        version_rank=member.version_rank,
                        is_latest=member.is_latest,
                        is_current=member.document_id == document.id,
                        valid_from=(
                            member.valid_from.isoformat() if member.valid_from is not None else None
                        ),
                        valid_to=(
                            member.valid_to.isoformat() if member.valid_to is not None else None
                        ),
                        temporal_status=member.temporal_status,
                    )
                )

        report = DocumentReport(
            filename=link.filename,
            document_id=document.id,
            workspace_name=workspace.name if workspace is not None else "",
            workspace_id=link.workspace_id,
            media_type=document.detected_media_type,
            size_bytes=document.size_bytes,
            uploaded_at=document.created_at,
            status=derived_document_status(document, run),
            pipeline=(f"{run.job_kind} {run.pipeline_version}" if run is not None else None),
            chunks=chunks,
            embedded_chunks=run.embedded_chunk_count if run is not None else 0,
            pages=pages,
            sections=sections,
            images=images,
            described_images=described,
            rows=run.row_count if run is not None else 0,
            columns=columns,
            last_error=run.last_error if run is not None else None,
            queryable=self.row_queries,
            row_stored=row_stored,
            tables=tables,
            title=profile.title if profile is not None else None,
            doc_category=profile.doc_category if profile is not None else None,
            doc_subtype=profile.doc_subtype if profile is not None else None,
            primary_entities=primary_entities,
            counterparties=counterparties,
            period_label=profile.period_label if profile is not None else None,
            effective_date=profile.effective_date if profile is not None else None,
            document_number=profile.document_number if profile is not None else None,
            version_label=profile.version_label if profile is not None else None,
            summary=profile.summary if profile is not None else None,
            version_group_name=version_group.name if version_group is not None else None,
            version_relation=(version_group.relation_kind if version_group is not None else None),
            version_is_latest=version_is_latest,
            version_siblings=version_siblings,
            as_of=as_of,
            version_temporal_status=version_temporal_status,
        )
        return StructuredResult(
            text=format_document_report(report),
            structured=DescribeDocumentOutput(
                document_id=str(report.document_id),
                workspace_id=str(report.workspace_id),
                workspace_name=report.workspace_name,
                filename=report.filename,
                media_type=report.media_type,
                size_bytes=report.size_bytes,
                uploaded_at=(
                    report.uploaded_at.isoformat() if report.uploaded_at is not None else None
                ),
                status=report.status,
                pipeline=report.pipeline,
                last_error=report.last_error,
                title=report.title,
                doc_category=report.doc_category,
                doc_subtype=report.doc_subtype,
                primary_entities=list(report.primary_entities),
                counterparties=list(report.counterparties),
                period_label=report.period_label,
                effective_date=report.effective_date,
                document_number=report.document_number,
                version_label=report.version_label,
                summary=report.summary,
                version_group_name=report.version_group_name,
                version_relation=report.version_relation,
                version_is_latest=report.version_is_latest,
                version_siblings=version_sibling_items,
                as_of=as_of.isoformat() if as_of is not None else None,
                version_temporal_status=report.version_temporal_status,
                row_stored=report.row_stored,
                queryable=report.queryable,
                chunks=report.chunks,
                embedded_chunks=report.embedded_chunks,
                pages=report.pages,
                sections=report.sections,
                images=report.images,
                described_images=report.described_images,
                rows=report.rows,
                columns=list(report.columns),
                tables=[
                    QueryableTableInfo(
                        sheet=name, columns=list(table_columns), row_count=table_rows
                    )
                    for name, table_columns, table_rows in report.tables
                ],
            ),
        )

    async def query_rows(
        self,
        *,
        sql: str,
        start_index: int = 1,
        citations: CitationIndex | None = None,
    ) -> ToolOutcome:
        runtime = self._runtime
        rows = runtime.row_query
        if rows is None:
            raise ToolRejection("Row queries are not enabled on this deployment.")
        scope = tuple(self._principal.workspace_ids)
        if not scope:
            return ToolOutcome(
                text=format_catalogue(Catalogue(entries=[], hidden=0)),
                structured=QueryRowsOutput(columns=[], rows=[], row_count=0, truncated=False),
            )
        if not mentions_document_id(sql):
            prefix = await self._rejection_prefix(scope)
            raise ToolRejection(
                f"{prefix}The query was rejected: it does not name a "
                "document_id, so it could read any file at once. Add "
                "AND document_id = '<uuid from the catalogue>' and run it "
                "once per file."
            )
        try:
            outcome = await rows.run(sql, workspace_ids=scope)
        except RowQueryError as exc:
            prefix = await self._rejection_prefix(scope)
            raise ToolRejection(f"{prefix}The query was rejected: {exc}") from exc

        computed = format_values(outcome.values)
        if outcome.sources:
            needed_ids = {result.document_id for result in outcome.sources}
            filenames = dict(outcome.filenames)
            missing_ids = needed_ids - filenames.keys()
            if missing_ids:
                filenames.update(
                    await runtime.catalogue_reader.filenames(
                        workspace_ids=scope,
                        document_ids=missing_ids,
                    )
                )
            sources = [
                result.as_source(filenames.get(result.document_id)) for result in outcome.sources
            ]
            body, indices = _format_served_context(
                sources, start_index=start_index, citations=citations
            )
            return ToolOutcome(
                text=f"{body}{computed}",
                sources=_served_sources(sources, indices),
                structured=_row_query_output(outcome),
            )
        if computed:
            return ToolOutcome(
                text=(
                    f"{computed}\n"
                    "These values are computed from the rows, so there is no "
                    "single row to cite. Give the number and name the file it "
                    "came from.\n"
                ),
                structured=_row_query_output(outcome),
            )
        return ToolOutcome(
            text=(
                "No rows matched. Check the document_id and column names "
                "against the catalogue from list_queryable_files; a "
                "misspelled column returns nothing."
            ),
            structured=_row_query_output(outcome),
        )

    async def get_document_link(
        self, *, document_id: UUID, workspace_id: UUID | None = None
    ) -> str:
        result = await self.get_document_link_structured(
            document_id=document_id, workspace_id=workspace_id
        )
        return result.text

    async def get_document_link_structured(
        self, *, document_id: UUID, workspace_id: UUID | None = None
    ) -> StructuredResult[DocumentLinkOutput]:
        runtime = self._runtime
        async with runtime.session_factory() as session:
            document, document_link = await _scoped_document(
                session,
                user=self._principal.user,
                workspace_ids=self._scope(workspace_id),
                document_id=document_id,
                permission="download",
            )
            owning_workspace = document_link.workspace_id

        ttl = runtime.settings.mcp_download_link_ttl_seconds
        try:
            link = await to_thread.run_sync(
                partial(
                    runtime.storage.presign_get,
                    bucket=document.bucket,
                    key=document.object_key,
                    expires_in=ttl,
                )
            )
        except StorageError as exc:
            raise ToolRejection(
                "The document could not be signed for download. Its url still "
                "works: "
                f"/v1/workspaces/{owning_workspace}/documents/{document_id}/download"
            ) from exc

        url = f"/v1/workspaces/{owning_workspace}/documents/{document_id}/download"
        text = "\n".join(
            (
                f"link={link}",
                f"link_expires_in_seconds={ttl}",
                f"url={url}",
                f"filename={document_link.filename}",
                f"media_type={document.detected_media_type}",
                f"size_bytes={document.size_bytes}",
            )
        )
        return StructuredResult(
            text=text,
            structured=DocumentLinkOutput(
                document_id=str(document_id),
                workspace_id=str(owning_workspace),
                filename=document_link.filename,
                media_type=document.detected_media_type,
                size_bytes=document.size_bytes,
                link=link,
                url=url,
                expires_in_seconds=ttl,
            ),
        )

    async def list_images(self, *, document_id: UUID, workspace_id: UUID | None = None) -> str:
        result = await self.list_images_structured(
            document_id=document_id, workspace_id=workspace_id
        )
        return result.text

    async def list_images_structured(
        self, *, document_id: UUID, workspace_id: UUID | None = None
    ) -> StructuredResult[ListImagesOutput]:
        async with self._runtime.session_factory() as session:
            document, link = await _scoped_document(
                session,
                user=self._principal.user,
                workspace_ids=self._scope(workspace_id),
                document_id=document_id,
                permission="read",
            )
            images = (
                (
                    await session.execute(
                        select(DocumentImage)
                        .where(DocumentImage.document_id == document.id)
                        .order_by(DocumentImage.page_number, DocumentImage.ref)
                    )
                )
                .scalars()
                .all()
            )
        structured_images = [
            DocumentImageItem(
                image_id=str(image.id),
                ref=image.ref,
                page_number=image.page_number,
                media_type=image.media_type,
                size_bytes=image.size_bytes,
                caption=image.caption,
                described=image.described,
                description=image.description,
            )
            for image in images
        ]
        if not images:
            return StructuredResult(
                text="This document has no extracted pictures.",
                structured=ListImagesOutput(
                    document_id=str(document.id),
                    workspace_id=str(link.workspace_id),
                    filename=link.filename,
                    images=[],
                ),
            )
        lines = [f"{len(images)} picture(s):"]
        for image in images:
            state = "described" if image.described else "undescribed"
            line = (
                f"{image.ref} page={image.page_number} {image.media_type} "
                f"{image.size_bytes}B {state}"
            )
            if image.caption:
                line += f" caption={image.caption}"
            lines.append(line)
        return StructuredResult(
            text="\n".join(lines),
            structured=ListImagesOutput(
                document_id=str(document.id),
                workspace_id=str(link.workspace_id),
                filename=link.filename,
                images=structured_images,
            ),
        )

    async def get_image(
        self,
        *,
        document_id: UUID,
        workspace_id: UUID | None = None,
        ref: str,
        include_bytes: bool = True,
    ) -> ImagePayload:
        runtime = self._runtime
        async with runtime.session_factory() as session:
            document, _link = await _scoped_document(
                session,
                user=self._principal.user,
                workspace_ids=self._scope(workspace_id),
                document_id=document_id,
                permission="read",
            )
            image = await session.scalar(
                select(DocumentImage).where(
                    DocumentImage.document_id == document.id,
                    DocumentImage.ref == ref,
                )
            )
            if image is None:
                raise ToolRejection(
                    "No such picture in that document; list_images names the ones it has."
                )

        if include_bytes:
            key = image.object_key
            try:
                data = await to_thread.run_sync(
                    partial(
                        _artifact_bytes,
                        runtime.artifact_storage,
                        image.bucket,
                        key,
                        runtime.settings.max_image_bytes,
                    )
                )
            except ObjectNotFoundError as exc:
                raise ToolRejection(
                    "That picture's bytes are missing from storage; the document "
                    "may need re-ingesting."
                ) from exc
            except ObjectTooLargeError as exc:
                raise ToolRejection(
                    "That picture exceeds the serving size limit and cannot be sent."
                ) from exc
            except StorageError as exc:
                raise ToolRejection("The picture could not be read from storage.") from exc
            size_bytes = len(data)
        else:
            data = b""
            size_bytes = int(image.size_bytes or 0)

        media_type = image.media_type
        parts = [
            f"ref={image.ref}",
            f"page={image.page_number}",
            f"media_type={media_type}",
            f"size_bytes={size_bytes}",
            f"described={str(image.described).lower()}",
        ]
        if image.caption:
            parts.append(f"caption={image.caption}")
        if image.description:
            parts.append(f"description={image.description}")
        return ImagePayload(data=data, media_type=media_type, text="\n".join(parts))

    async def list_databases(self, *, workspace_id: UUID | None = None) -> str:
        result = await self.list_databases_structured(workspace_id=workspace_id)
        return result.text

    async def list_databases_structured(
        self, *, workspace_id: UUID | None = None
    ) -> StructuredResult[ListDatabasesOutput]:
        service = self._runtime.database_service
        scope = self._scope(workspace_id)
        if service is None or not scope:
            return StructuredResult(
                text="No external databases are connected in your accessible workspaces.",
                structured=ListDatabasesOutput(databases=[]),
            )
        async with self._runtime.session_factory() as session:
            entries, rendered = await service.list_accessible_databases(
                session, workspace_ids=scope
            )
        return StructuredResult(
            text=rendered,
            structured=ListDatabasesOutput(
                databases=[
                    DatabaseConnectionItem(
                        connection_id=str(e.connection.id),
                        workspace_id=str(e.connection.workspace_id),
                        workspace_name=e.workspace_name,
                        name=e.connection.name,
                        slug=e.connection.slug,
                        engine=e.connection.engine,
                        description=e.connection.description,
                        table_count=e.table_count,
                        is_enabled=e.connection.is_enabled,
                    )
                    for e in entries
                ]
            ),
        )

    async def describe_database_schema(
        self,
        *,
        connection_id: str,
        tables: list[str] | None = None,
        workspace_id: UUID | None = None,
        include_semantic_docs: bool = True,
        include_samples: bool = True,
        include_verified_queries: bool = True,
    ) -> str:
        result = await self.describe_database_schema_structured(
            connection_id=connection_id,
            tables=tables,
            workspace_id=workspace_id,
            include_semantic_docs=include_semantic_docs,
            include_samples=include_samples,
            include_verified_queries=include_verified_queries,
        )
        return result.text

    async def describe_database_schema_structured(
        self,
        *,
        connection_id: str,
        tables: list[str] | None = None,
        workspace_id: UUID | None = None,
        include_semantic_docs: bool = True,
        include_samples: bool = True,
        include_verified_queries: bool = True,
    ) -> StructuredResult[DescribeDatabaseSchemaOutput]:
        service = self._runtime.database_service
        if service is None:
            raise ToolRejection("External workspace databases are not enabled on this deployment.")
        scope = self._scope(workspace_id)
        try:
            async with self._runtime.session_factory() as session:
                conn, docs, rendered = await service.describe_schema(
                    session,
                    workspace_ids=scope,
                    connection_ref=connection_id,
                    tables=tables,
                    include_semantic_docs=include_semantic_docs,
                    include_samples=include_samples,
                    include_verified_queries=include_verified_queries,
                )
        except DatabaseQueryError as exc:
            raise ToolRejection(str(exc)) from exc
        return StructuredResult(
            text=rendered,
            structured=DescribeDatabaseSchemaOutput(
                connection_id=str(conn.id),
                name=conn.name,
                slug=conn.slug,
                engine=conn.engine,
                description=conn.description,
                default_rules=conn.default_rules if include_semantic_docs else "",
                business_glossary=list(conn.business_glossary or [])
                if include_semantic_docs
                else [],
                verified_queries=list(conn.verified_queries or [])
                if include_verified_queries
                else [],
                tables=[
                    DatabaseTableSummaryItem(
                        schema_name=doc.schema_name,
                        table_name=doc.table_name,
                        table_type=doc.table_type,
                        row_estimate=doc.row_estimate,
                        business_summary=doc.business_summary if include_semantic_docs else "",
                        grain=doc.grain if include_semantic_docs else "",
                        caveats=doc.caveats if include_semantic_docs else "",
                        columns=_project_structured_columns(
                            filter_visible_columns(
                                doc.table_name, doc.columns_meta or [], conn.denied_columns or []
                            )[0],
                            include_semantic_docs=include_semantic_docs,
                            include_samples=include_samples,
                        ),
                        join_hints=list(doc.join_hints or []) if include_semantic_docs else [],
                    )
                    for doc in docs
                ],
            ),
        )

    async def query_database(
        self,
        *,
        connection_id: str,
        sql: str,
        limit: int | None = None,
        workspace_id: UUID | None = None,
    ) -> ToolOutcome:
        service = self._runtime.database_service
        if service is None:
            raise ToolRejection("External workspace databases are not enabled on this deployment.")
        scope = self._scope(workspace_id)
        try:
            async with self._runtime.session_factory() as session:
                outcome = await service.execute_query(
                    session,
                    workspace_ids=scope,
                    connection_ref=connection_id,
                    sql=sql,
                    limit=limit,
                )
        except DatabaseQueryError as exc:
            raise ToolRejection(str(exc)) from exc
        return ToolOutcome(
            text=outcome.text,
            structured=QueryDatabaseOutput(
                connection_id=str(outcome.connection.id),
                connection_name=outcome.connection.name,
                engine=outcome.connection.engine,
                sql=outcome.sql,
                columns=outcome.result.columns,
                rows=outcome.result.rows,
                row_count=outcome.result.row_count,
                truncated=outcome.result.truncated,
                elapsed_ms=outcome.result.elapsed_ms,
            ),
        )

    def create_visual(
        self,
        raw_spec: dict[str, Any],
        *,
        visual_id: str | None = None,
    ) -> ToolOutcome:
        """Validate a declarative chart, table, or KPI spec for the web agent."""
        try:
            spec = validate_visual_spec(raw_spec, visual_id=visual_id)
        except VisualValidationError as exc:
            raise ToolRejection(f"Invalid visual specification: {exc}") from exc
        payload = spec.model_dump(mode="json", exclude_none=True)
        return ToolOutcome(text=summarize_visual(spec), visuals=(payload,))

    async def render_visual(self, raw_spec: dict[str, Any]) -> ImagePayload:
        """Validate and render a declarative chart, table, or KPI spec to PNG for MCP."""
        try:
            spec = validate_visual_spec(raw_spec)
        except VisualValidationError as exc:
            raise ToolRejection(f"Invalid visual specification: {exc}") from exc
        rendered = await to_thread.run_sync(partial(render_visual_png, spec))
        return ImagePayload(
            data=rendered.png,
            media_type="image/png",
            text=(
                f"{rendered.summary}\n"
                f"rendered_png={rendered.width}x{rendered.height} ({len(rendered.png)} bytes)"
            ),
        )

    def _scope(self, workspace_id: UUID | None) -> list[UUID]:
        """The workspaces one read may span.

        Without an argument it is everything the credential can see; with one
        it is that workspace alone, and only if the credential already saw
        it. Naming a workspace cannot grant access to it, so the failure
        message is the same for "not yours" and "does not exist".
        """
        if workspace_id is None:
            return self._principal.workspace_ids
        if workspace_id not in self._principal.workspace_ids:
            raise ToolRejection("That workspace is not in scope for this API key.")
        return [workspace_id]

    async def _catalogue_for(
        self,
        workspace_ids: tuple[UUID, ...],
        *,
        offset: int = 0,
        limit: int = 100,
        pattern: str | None = None,
    ) -> Catalogue:
        if not workspace_ids:
            return Catalogue(entries=[], hidden=0)
        return await self._runtime.catalogue_reader.queryable_files(
            workspace_ids=workspace_ids, offset=offset, limit=limit, pattern=pattern
        )

    async def _rejection_prefix(self, scope: tuple[UUID, ...]) -> str:
        catalogue = await self._catalogue_for(scope)
        return format_catalogue(catalogue, queryable=True)
