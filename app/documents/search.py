from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import (
    VERSION_RELATION_SUPERSEDES,
    Document,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentWorkspace,
    ProcessingRun,
    Workspace,
)
from app.documents.filters import build_document_filter, resolve_filtered_document_ids
from app.documents.version_temporal import parse_as_of_date
from app.documents.versions import DocumentVersionSignal, load_workspace_version_signals
from app.processing.service import derived_document_status
from app.retrieval.sql import ROW_STORED_MEDIA_TYPES, escape_like

_MAX_QUERY_TOKENS = 6


@dataclass(frozen=True)
class DocumentSummary:
    document_id: UUID
    workspace_id: UUID
    workspace_name: str
    filename: str
    media_type: str
    size_bytes: int
    status: str
    row_count: int
    created_at: datetime
    title: str | None = None
    doc_category: str | None = None
    doc_subtype: str | None = None
    primary_entities: tuple[str, ...] = ()
    period_label: str | None = None
    effective_date: str | None = None
    document_number: str | None = None
    version_label: str | None = None
    version_signal: DocumentVersionSignal | None = None

    @property
    def is_row_stored(self) -> bool:
        return self.media_type in ROW_STORED_MEDIA_TYPES


def _entity_display_names(profile: DocumentProfile | None) -> tuple[str, ...]:
    if profile is None or not isinstance(profile.primary_entities, list):
        return ()
    names: list[str] = []
    for entry in profile.primary_entities:
        if isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return tuple(names)


def _pattern_clause(pattern: str) -> Any:
    escaped_full = f"%{escape_like(pattern)}%"
    full_match = or_(
        DocumentWorkspace.filename.ilike(escaped_full, escape="\\"),
        DocumentProfile.search_text.ilike(escaped_full, escape="\\"),
    )
    tokens = [tok for tok in pattern.strip().split() if tok][:_MAX_QUERY_TOKENS]
    if len(tokens) <= 1:
        return full_match
    token_clauses = [
        or_(
            DocumentWorkspace.filename.ilike(f"%{escape_like(tok)}%", escape="\\"),
            DocumentProfile.search_text.ilike(f"%{escape_like(tok)}%", escape="\\"),
        )
        for tok in tokens
    ]
    return or_(full_match, and_(*token_clauses))


def _as_of_document_clause(as_of: date) -> Any:
    """Keep only documents whose version was current on ``as_of``.

    Mirrors the retrieval predicate: a document in a ``supersedes`` group is
    kept while ``[valid_from, valid_to)`` covers the day, and a document outside
    one is kept unless its ISO ``effective_date`` is later. Aliases are used so
    the subqueries never correlate to the outer version joins.
    """
    member = aliased(DocumentVersionMember)
    group = aliased(DocumentVersionGroup)
    profile = aliased(DocumentProfile)
    as_of_iso = as_of.isoformat()

    in_supersedes_group = exists().where(
        member.workspace_id == DocumentWorkspace.workspace_id,
        member.document_id == DocumentWorkspace.document_id,
        group.id == member.group_id,
        group.relation_kind == VERSION_RELATION_SUPERSEDES,
    )
    invalid_interval = exists().where(
        member.workspace_id == DocumentWorkspace.workspace_id,
        member.document_id == DocumentWorkspace.document_id,
        group.id == member.group_id,
        group.relation_kind == VERSION_RELATION_SUPERSEDES,
        or_(
            member.valid_from.is_(None),
            member.valid_from > as_of,
            and_(member.valid_to.is_not(None), member.valid_to <= as_of),
        ),
    )
    effective_date_in_future = exists().where(
        profile.document_id == DocumentWorkspace.document_id,
        profile.effective_date.is_not(None),
        func.length(profile.effective_date) >= 10,
        func.substr(profile.effective_date, 5, 1) == "-",
        func.substr(profile.effective_date, 8, 1) == "-",
        func.substr(profile.effective_date, 1, 4).between("0001", "9999"),
        func.substr(profile.effective_date, 6, 2).between("01", "12"),
        func.substr(profile.effective_date, 9, 2).between("01", "31"),
        func.substr(profile.effective_date, 1, 10) > as_of_iso,
    )
    return and_(
        ~invalid_interval,
        or_(in_supersedes_group, ~effective_date_in_future),
    )


async def find_documents(
    session: AsyncSession,
    workspace_ids: list[UUID],
    *,
    pattern: str | None,
    limit: int,
    include_superseded: bool = True,
    as_of: date | None = None,
    doc_category: str | None = None,
    entity: str | None = None,
    document_number: str | None = None,
    effective_from: date | str | None = None,
    effective_to: date | str | None = None,
) -> tuple[list[DocumentSummary], int]:
    if not workspace_ids:
        return [], 0

    as_of = parse_as_of_date(as_of)
    filters = build_document_filter(
        doc_category=doc_category,
        entity=entity,
        document_number=document_number,
        effective_from=effective_from,
        effective_to=effective_to,
    )
    condition = (
        DocumentWorkspace.workspace_id.in_(workspace_ids)
        & DocumentWorkspace.deleted_at.is_(None)
        & Document.deleted_at.is_(None)
    )
    statement = (
        select(
            Document,
            DocumentWorkspace,
            ProcessingRun,
            Workspace.name,
            DocumentProfile,
            func.count().over().label("total"),
        )
        .join(DocumentWorkspace, DocumentWorkspace.document_id == Document.id)
        .join(Workspace, Workspace.id == DocumentWorkspace.workspace_id)
        .outerjoin(ProcessingRun, ProcessingRun.id == Document.active_processing_run_id)
        .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
        .outerjoin(
            DocumentVersionMember,
            and_(
                DocumentVersionMember.workspace_id == DocumentWorkspace.workspace_id,
                DocumentVersionMember.document_id == DocumentWorkspace.document_id,
            ),
        )
        .outerjoin(
            DocumentVersionGroup,
            DocumentVersionGroup.id == DocumentVersionMember.group_id,
        )
        .where(condition)
    )

    if filters.is_active:
        eligible_ids = await resolve_filtered_document_ids(session, workspace_ids, filters)
        if not eligible_ids:
            return [], 0
        statement = statement.where(Document.id.in_(eligible_ids))

    if as_of is not None:
        # Bitemporal point-in-time takes precedence over is_latest and
        # include_superseded.
        statement = statement.where(_as_of_document_clause(as_of))
    elif not include_superseded:
        statement = statement.where(
            or_(
                DocumentVersionGroup.id.is_(None),
                DocumentVersionGroup.relation_kind != VERSION_RELATION_SUPERSEDES,
                DocumentVersionMember.is_latest.is_(True),
            )
        )

    superseded_rank = case(
        (
            and_(
                DocumentVersionGroup.relation_kind == VERSION_RELATION_SUPERSEDES,
                DocumentVersionMember.is_latest.is_(False),
            ),
            1,
        ),
        else_=0,
    )

    if pattern:
        needle = pattern.casefold()
        statement = statement.where(_pattern_clause(pattern))
        rank = case(
            (func.lower(DocumentWorkspace.filename) == needle, 0),
            (
                DocumentWorkspace.filename.ilike(f"{escape_like(needle)}%", escape="\\"),
                1,
            ),
            (
                DocumentWorkspace.filename.ilike(f"%{escape_like(pattern)}%", escape="\\"),
                2,
            ),
            else_=3,
        )
        statement = statement.order_by(
            rank, superseded_rank, DocumentWorkspace.filename, Document.id
        )
    else:
        statement = statement.order_by(
            superseded_rank, DocumentWorkspace.created_at.desc(), Document.id
        )

    result = await session.execute(statement.limit(limit))
    rows = result.all()

    signals = await load_workspace_version_signals(
        session,
        workspace_ids=[link.workspace_id for _, link, _, _, _, _ in rows],
        document_ids=[document.id for document, _, _, _, _, _ in rows],
        as_of=as_of,
    )

    summaries = [
        DocumentSummary(
            document_id=document.id,
            workspace_id=link.workspace_id,
            workspace_name=workspace_name,
            filename=link.filename,
            media_type=document.detected_media_type,
            size_bytes=document.size_bytes,
            status=derived_document_status(document, run),
            row_count=int(run.row_count or 0) if run is not None else 0,
            created_at=link.created_at,
            title=profile.title if profile is not None else None,
            doc_category=profile.doc_category if profile is not None else None,
            doc_subtype=profile.doc_subtype if profile is not None else None,
            primary_entities=_entity_display_names(profile),
            period_label=profile.period_label if profile is not None else None,
            effective_date=profile.effective_date if profile is not None else None,
            document_number=profile.document_number if profile is not None else None,
            version_label=profile.version_label if profile is not None else None,
            version_signal=signals.get((link.workspace_id, document.id)),
        )
        for document, link, run, workspace_name, profile, _ in rows
    ]

    return summaries, int(rows[0].total) if rows else 0
