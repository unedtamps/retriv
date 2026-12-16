"""Read-only loaders for version signals, suggestions and group details."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.models import (
    VERSION_RELATION_SUPERSEDES,
    VERSION_SUGGESTION_PENDING,
    Document,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentVersionSuggestion,
    DocumentWorkspace,
)
from app.documents.version_temporal import temporal_status_at
from app.documents.version_types import (
    DocumentVersionSignal,
    VersionGroupDetail,
    VersionMemberInfo,
    VersionSuggestionDetail,
    VersionSuggestionDocSummary,
)


async def _require_live_workspace_document(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
) -> tuple[DocumentWorkspace, DocumentProfile | None]:
    row = (
        await session.execute(
            select(DocumentWorkspace, DocumentProfile)
            .join(Document, Document.id == DocumentWorkspace.document_id)
            .outerjoin(
                DocumentProfile, DocumentProfile.document_id == DocumentWorkspace.document_id
            )
            .where(
                DocumentWorkspace.workspace_id == workspace_id,
                DocumentWorkspace.document_id == document_id,
                DocumentWorkspace.deleted_at.is_(None),
                Document.deleted_at.is_(None),
            )
        )
    ).first()
    if row is None:
        raise AppError(
            status_code=404,
            code="document_not_found",
            title="Document not found",
            detail="The requested document does not exist in this workspace.",
        )
    return row[0], row[1]


async def load_workspace_version_signals(
    session: AsyncSession,
    *,
    workspace_ids: Sequence[UUID],
    document_ids: Sequence[UUID],
    as_of: date | None = None,
) -> dict[tuple[UUID, UUID], DocumentVersionSignal]:
    ws_ids = list(dict.fromkeys(workspace_ids))
    doc_ids = list(dict.fromkeys(document_ids))
    if not ws_ids or not doc_ids:
        return {}

    target_rows = (
        await session.execute(
            select(DocumentVersionMember, DocumentVersionGroup)
            .join(DocumentVersionGroup, DocumentVersionGroup.id == DocumentVersionMember.group_id)
            .where(
                DocumentVersionMember.workspace_id.in_(ws_ids),
                DocumentVersionMember.document_id.in_(doc_ids),
            )
        )
    ).all()
    if not target_rows:
        return {}

    group_ids = list({group.id for _, group in target_rows})
    all_members = (
        await session.execute(
            select(
                DocumentVersionMember.group_id,
                DocumentVersionMember.document_id,
                DocumentVersionMember.is_latest,
                DocumentVersionMember.version_rank,
                DocumentWorkspace.filename,
                DocumentProfile.period_label,
            )
            .join(
                DocumentWorkspace,
                (DocumentWorkspace.workspace_id == DocumentVersionMember.workspace_id)
                & (DocumentWorkspace.document_id == DocumentVersionMember.document_id),
            )
            .outerjoin(
                DocumentProfile, DocumentProfile.document_id == DocumentVersionMember.document_id
            )
            .where(DocumentVersionMember.group_id.in_(group_ids))
            .order_by(DocumentVersionMember.version_rank.asc())
        )
    ).all()

    counts: dict[UUID, int] = defaultdict(int)
    latest_by_group: dict[UUID, tuple[UUID, str, str | None]] = {}
    for g_id, d_id, is_latest, _, filename, period_label in all_members:
        counts[g_id] += 1
        if is_latest or g_id not in latest_by_group:
            latest_by_group[g_id] = (d_id, filename, period_label)

    signals: dict[tuple[UUID, UUID], DocumentVersionSignal] = {}
    for member, group in target_rows:
        latest_doc_id, latest_filename, latest_period = latest_by_group.get(
            group.id, (member.document_id, "", None)
        )
        is_superseded = group.relation_kind == VERSION_RELATION_SUPERSEDES and not member.is_latest
        signals[(member.workspace_id, member.document_id)] = DocumentVersionSignal(
            group_id=group.id,
            group_name=group.name,
            relation_kind=group.relation_kind,
            version_rank=member.version_rank,
            version_count=counts.get(group.id, 1),
            is_latest=member.is_latest,
            is_superseded=is_superseded,
            latest_document_id=latest_doc_id,
            latest_filename=latest_filename,
            latest_period_label=latest_period,
            version_note=member.version_note,
            valid_from=member.valid_from,
            valid_to=member.valid_to,
            superseded_at=member.superseded_at,
            temporal_status=(
                temporal_status_at(
                    as_of,
                    valid_from=member.valid_from,
                    valid_to=member.valid_to,
                    relation_kind=group.relation_kind,
                )
                if as_of is not None
                else None
            ),
        )
    return signals


async def load_document_version_signals_for_workspace(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_ids: Sequence[UUID],
    as_of: date | None = None,
) -> dict[UUID, DocumentVersionSignal]:
    by_pair = await load_workspace_version_signals(
        session,
        workspace_ids=[workspace_id],
        document_ids=document_ids,
        as_of=as_of,
    )
    return {doc_id: sig for (_, doc_id), sig in by_pair.items()}


async def load_pending_suggestion_counts(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_ids: Sequence[UUID] | None = None,
) -> dict[UUID, int]:
    statement = select(
        DocumentVersionSuggestion.document_a_id,
        DocumentVersionSuggestion.document_b_id,
    ).where(
        DocumentVersionSuggestion.workspace_id == workspace_id,
        DocumentVersionSuggestion.status == VERSION_SUGGESTION_PENDING,
    )
    if document_ids is not None:
        doc_set = list(dict.fromkeys(document_ids))
        if not doc_set:
            return {}
        statement = statement.where(
            or_(
                DocumentVersionSuggestion.document_a_id.in_(doc_set),
                DocumentVersionSuggestion.document_b_id.in_(doc_set),
            )
        )
    rows = (await session.execute(statement)).all()
    counts: dict[UUID, int] = defaultdict(int)
    filter_set = set(document_ids) if document_ids is not None else None
    for doc_a, doc_b in rows:
        if filter_set is None or doc_a in filter_set:
            counts[doc_a] += 1
        if filter_set is None or doc_b in filter_set:
            counts[doc_b] += 1
    return dict(counts)


def _suggestion_doc_summary(
    link: DocumentWorkspace,
    profile: DocumentProfile | None,
) -> VersionSuggestionDocSummary:
    entities: list[str] = []
    if profile is not None and isinstance(profile.primary_entities, list):
        for entry in profile.primary_entities:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                entities.append(entry["name"])
    return VersionSuggestionDocSummary(
        document_id=link.document_id,
        filename=link.filename,
        title=profile.title if profile else None,
        doc_category=profile.doc_category if profile else None,
        doc_subtype=profile.doc_subtype if profile else None,
        period_label=profile.period_label if profile else None,
        effective_date=profile.effective_date if profile else None,
        version_label=profile.version_label if profile else None,
        primary_entities=entities,
        created_at=link.created_at,
    )


async def list_workspace_suggestions(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    status: str = VERSION_SUGGESTION_PENDING,
    document_id: UUID | None = None,
) -> list[VersionSuggestionDetail]:
    statement = (
        select(DocumentVersionSuggestion)
        .where(
            DocumentVersionSuggestion.workspace_id == workspace_id,
            DocumentVersionSuggestion.status == status,
        )
        .order_by(
            DocumentVersionSuggestion.confidence.desc(),
            DocumentVersionSuggestion.created_at.desc(),
        )
    )
    if document_id is not None:
        statement = statement.where(
            or_(
                DocumentVersionSuggestion.document_a_id == document_id,
                DocumentVersionSuggestion.document_b_id == document_id,
            )
        )
    suggestions = list((await session.scalars(statement)).all())
    if not suggestions:
        return []

    doc_ids = list({s.document_a_id for s in suggestions} | {s.document_b_id for s in suggestions})
    rows = (
        await session.execute(
            select(DocumentWorkspace, DocumentProfile)
            .join(Document, Document.id == DocumentWorkspace.document_id)
            .outerjoin(
                DocumentProfile, DocumentProfile.document_id == DocumentWorkspace.document_id
            )
            .where(
                DocumentWorkspace.workspace_id == workspace_id,
                DocumentWorkspace.document_id.in_(doc_ids),
                DocumentWorkspace.deleted_at.is_(None),
                Document.deleted_at.is_(None),
            )
        )
    ).all()
    summaries = {link.document_id: _suggestion_doc_summary(link, profile) for link, profile in rows}

    details: list[VersionSuggestionDetail] = []
    for s in suggestions:
        doc_a = summaries.get(s.document_a_id)
        doc_b = summaries.get(s.document_b_id)
        if doc_a is None or doc_b is None:
            continue
        details.append(
            VersionSuggestionDetail(
                id=s.id,
                workspace_id=s.workspace_id,
                document_a=doc_a,
                document_b=doc_b,
                suggested_newer_document_id=s.suggested_newer_document_id,
                suggested_relation=s.suggested_relation,
                confidence=s.confidence,
                reasons=list(s.reasons or []),
                status=s.status,
                created_at=s.created_at,
                resolved_at=s.resolved_at,
            )
        )
    return details


async def load_document_version_detail(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    as_of: date | None = None,
) -> tuple[VersionGroupDetail | None, list[VersionSuggestionDetail]]:
    await _require_live_workspace_document(
        session, workspace_id=workspace_id, document_id=document_id
    )
    member = await session.get(DocumentVersionMember, (workspace_id, document_id))
    group_detail: VersionGroupDetail | None = None
    if member is not None:
        group = await session.get(DocumentVersionGroup, member.group_id)
        if group is not None:
            rows = (
                await session.execute(
                    select(DocumentVersionMember, DocumentWorkspace, DocumentProfile)
                    .join(
                        DocumentWorkspace,
                        (DocumentWorkspace.workspace_id == DocumentVersionMember.workspace_id)
                        & (DocumentWorkspace.document_id == DocumentVersionMember.document_id),
                    )
                    .outerjoin(
                        DocumentProfile,
                        DocumentProfile.document_id == DocumentVersionMember.document_id,
                    )
                    .where(
                        DocumentVersionMember.group_id == group.id,
                        DocumentWorkspace.deleted_at.is_(None),
                    )
                    .order_by(DocumentVersionMember.version_rank.asc())
                )
            ).all()
            members = [
                VersionMemberInfo(
                    document_id=m.document_id,
                    filename=link.filename,
                    title=profile.title if profile else None,
                    period_label=profile.period_label if profile else None,
                    effective_date=profile.effective_date if profile else None,
                    version_label=profile.version_label if profile else None,
                    version_rank=m.version_rank,
                    is_latest=m.is_latest,
                    version_note=m.version_note,
                    linked_at=m.linked_at,
                    created_at=link.created_at,
                    valid_from=m.valid_from,
                    valid_to=m.valid_to,
                    superseded_at=m.superseded_at,
                    temporal_status=(
                        temporal_status_at(
                            as_of,
                            valid_from=m.valid_from,
                            valid_to=m.valid_to,
                            relation_kind=group.relation_kind,
                        )
                        if as_of is not None
                        else None
                    ),
                )
                for m, link, profile in rows
            ]
            group_detail = VersionGroupDetail(
                group_id=group.id,
                name=group.name,
                relation_kind=group.relation_kind,
                members=members,
            )

    suggestions = await list_workspace_suggestions(
        session,
        workspace_id=workspace_id,
        status=VERSION_SUGGESTION_PENDING,
        document_id=document_id,
    )
    return group_detail, suggestions
