"""Writes that create, reorder, merge and resolve document version groups."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.models import (
    VERSION_RELATION_KINDS,
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    VERSION_SUGGESTION_CONFIRMED,
    VERSION_SUGGESTION_DISMISSED,
    VERSION_SUGGESTION_PENDING,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentVersionSuggestion,
    DocumentWorkspace,
)
from app.documents.version_queries import _require_live_workspace_document
from app.documents.version_scoring import (
    _PERIODIC_CATEGORIES,
    _build_chronology,
    _calibrated_sort_key,
    _Chronology,
)
from app.documents.version_temporal import resolve_member_valid_from


async def _commit_or_flush(session: AsyncSession, *, commit: bool) -> None:
    if commit:
        await session.commit()
    else:
        await session.flush()


def _clean_note(version_note: str | None) -> str | None:
    if version_note and version_note.strip():
        return version_note.strip()[:255]
    return None


def _validate_relation_kind(relation_kind: str) -> None:
    if relation_kind not in VERSION_RELATION_KINDS:
        raise AppError(
            status_code=422,
            code="invalid_relation_kind",
            title="Invalid version relation",
            detail="Relation kind must be 'supersedes' or 'periodic_series'.",
        )


def _validate_link_targets(
    newer_document_id: UUID,
    older_document_id: UUID,
    relation_kind: str | None,
) -> None:
    if newer_document_id == older_document_id:
        raise AppError(
            status_code=422,
            code="invalid_version_link",
            title="Invalid version link",
            detail="A document cannot be linked as a version of itself.",
        )
    if relation_kind is not None:
        _validate_relation_kind(relation_kind)


def _effective_relation(relation_kind: str | None, profile: DocumentProfile | None) -> str:
    return relation_kind or (
        VERSION_RELATION_PERIODIC_SERIES
        if profile is not None and profile.doc_category in _PERIODIC_CATEGORIES
        else VERSION_RELATION_SUPERSEDES
    )


def _default_group_name(
    group_name: str | None,
    profile: DocumentProfile | None,
    link: DocumentWorkspace,
) -> str:
    return (
        (group_name.strip()[:255] if group_name and group_name.strip() else None)
        or (profile.title if profile and profile.title else None)
        or link.filename[:255]
    )


def _new_member(
    *,
    workspace_id: UUID,
    document_id: UUID,
    group_id: UUID,
    version_rank: int,
    is_latest: bool,
    version_note: str | None,
    actor_user_id: UUID | None,
    now: datetime,
) -> DocumentVersionMember:
    return DocumentVersionMember(
        workspace_id=workspace_id,
        document_id=document_id,
        group_id=group_id,
        version_rank=version_rank,
        is_latest=is_latest,
        version_note=version_note,
        linked_by_user_id=actor_user_id,
        linked_at=now,
    )


async def _normalize_group_ranks(
    session: AsyncSession, *, group_id: UUID
) -> list[DocumentVersionMember]:
    members = list(
        (
            await session.scalars(
                select(DocumentVersionMember)
                .where(DocumentVersionMember.group_id == group_id)
                .order_by(
                    DocumentVersionMember.version_rank.asc(),
                    DocumentVersionMember.linked_at.asc(),
                    DocumentVersionMember.document_id.asc(),
                )
            )
        ).all()
    )
    total = len(members)
    for idx, member in enumerate(members, start=1):
        member.version_rank = idx
        member.is_latest = idx == total
    return members


async def _load_group_member_rows(
    session: AsyncSession, *, group_id: UUID
) -> list[tuple[DocumentVersionMember, str, datetime, DocumentProfile | None]]:
    """Members of one group in rank order plus the facts ordering needs."""
    rows = (
        await session.execute(
            select(
                DocumentVersionMember,
                DocumentWorkspace.filename,
                DocumentWorkspace.created_at,
                DocumentProfile,
            )
            .join(
                DocumentWorkspace,
                and_(
                    DocumentWorkspace.workspace_id == DocumentVersionMember.workspace_id,
                    DocumentWorkspace.document_id == DocumentVersionMember.document_id,
                ),
            )
            .outerjoin(
                DocumentProfile,
                DocumentProfile.document_id == DocumentVersionMember.document_id,
            )
            .where(DocumentVersionMember.group_id == group_id)
            .order_by(
                DocumentVersionMember.version_rank.asc(),
                DocumentVersionMember.linked_at.asc(),
                DocumentVersionMember.document_id.asc(),
            )
        )
    ).all()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def _member_chronology(
    member: DocumentVersionMember,
    filename: str,
    created_at: datetime,
    profile: DocumentProfile | None,
) -> _Chronology:
    """Normalized chronology for a group member (oldest first)."""
    return _build_chronology(
        effective_date=profile.effective_date if profile is not None else None,
        period_label=profile.period_label if profile is not None else None,
        version_label=profile.version_label if profile is not None else None,
        filename=filename,
        created_at=created_at,
        document_id=member.document_id,
    )


def _calibrate_group_chronologies(chronologies: Sequence[_Chronology]) -> list[_Chronology]:
    """Align fiscal-period-only members onto the group's calendar timeline.

    A company like NVIDIA has ``Q2 FY2027`` ending ``2026-07-26`` (roughly
    -339 days from calendar ``2027-06-30``). When one group member has both a
    ``period_end`` and an ``effective_date``, that observed offset lets us
    project period-only siblings (such as an undated ``Q1 FY2027``) onto the
    same calendar scale so sorting against undated-label dated docs stays
    transitive and order-independent.
    """
    offsets = sorted(
        (c.effective_date - c.period_end).days
        for c in chronologies
        if c.effective_date is not None and c.period_end is not None
    )
    if not offsets:
        return list(chronologies)
    median_offset = offsets[len(offsets) // 2]
    return [
        replace(c, effective_date=c.period_end + timedelta(days=median_offset))
        if c.effective_date is None and c.period_end is not None
        else c
        for c in chronologies
    ]


async def recompute_group_temporal_validity(
    session: AsyncSession,
    *,
    group_id: UUID,
    now: datetime | None = None,
) -> list[DocumentVersionMember]:
    """Recompute ``valid_from``/``valid_to``/``superseded_at`` for one group.

    Ranks are the source of truth: the highest rank is the current member. For
    ``supersedes`` groups every earlier member is retired on the day the next
    member becomes valid. ``periodic_series`` members stay valid indefinitely.
    """
    group = await session.get(DocumentVersionGroup, group_id)
    if group is None:
        return []

    rows = await _load_group_member_rows(session, group_id=group_id)

    members = [row[0] for row in rows]
    valid_from_days = [
        resolve_member_valid_from(
            effective_date=profile.effective_date if profile is not None else None,
            period_label=profile.period_label if profile is not None else None,
            filename=filename,
            created_at=created_at,
            linked_at=member.linked_at,
        )
        for member, filename, created_at, profile in rows
    ]
    supersedes = group.relation_kind == VERSION_RELATION_SUPERSEDES
    stamp = now or datetime.now(UTC)
    for index, member in enumerate(members):
        member.valid_from = valid_from_days[index]
        if supersedes and index < len(members) - 1:
            member.valid_to = valid_from_days[index + 1]
            member.superseded_at = member.superseded_at or stamp
        else:
            member.valid_to = None
            member.superseded_at = None
    return members


async def refresh_document_version_validity(
    session: AsyncSession,
    *,
    document_id: UUID,
) -> None:
    """Recompute validity for every version group that contains ``document_id``.

    Called after a document's profile changes (for example a late enrichment
    that finally supplies ``effective_date``) so intervals reflect the new date.
    """
    group_ids = (
        await session.scalars(
            select(DocumentVersionMember.group_id)
            .where(DocumentVersionMember.document_id == document_id)
            .distinct()
        )
    ).all()
    for group_id in group_ids:
        await recompute_group_temporal_validity(session, group_id=group_id)


async def _prepare_existing_group(
    session: AsyncSession,
    *,
    group_id: UUID,
    group_name: str | None,
    relation_kind: str | None,
    now: datetime,
) -> DocumentVersionGroup:
    group = await session.get(DocumentVersionGroup, group_id)
    assert group is not None
    if group_name and group_name.strip():
        group.name = group_name.strip()[:255]
    if relation_kind is not None:
        group.relation_kind = relation_kind
    group.updated_at = now
    return group


async def _mark_group_suggestions_confirmed(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    member_doc_ids: Sequence[UUID],
    actor_user_id: UUID | None,
) -> None:
    if len(member_doc_ids) < 2:
        return
    now = datetime.now(UTC)
    pending = (
        await session.scalars(
            select(DocumentVersionSuggestion).where(
                DocumentVersionSuggestion.workspace_id == workspace_id,
                DocumentVersionSuggestion.status == VERSION_SUGGESTION_PENDING,
                DocumentVersionSuggestion.document_a_id.in_(member_doc_ids),
                DocumentVersionSuggestion.document_b_id.in_(member_doc_ids),
            )
        )
    ).all()
    for suggestion in pending:
        suggestion.status = VERSION_SUGGESTION_CONFIRMED
        suggestion.resolved_by_user_id = actor_user_id
        suggestion.resolved_at = now
        suggestion.updated_at = now


async def _create_group_with_pair(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    newer_document_id: UUID,
    older_document_id: UUID,
    newer_link: DocumentWorkspace,
    newer_profile: DocumentProfile | None,
    relation_kind: str | None,
    group_name: str | None,
    version_note: str | None,
    actor_user_id: UUID | None,
    now: datetime,
) -> DocumentVersionGroup:
    group = DocumentVersionGroup(
        workspace_id=workspace_id,
        name=_default_group_name(group_name, newer_profile, newer_link),
        relation_kind=_effective_relation(relation_kind, newer_profile),
        created_by_user_id=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(group)
    await session.flush()
    session.add(
        _new_member(
            workspace_id=workspace_id,
            document_id=older_document_id,
            group_id=group.id,
            version_rank=1,
            is_latest=False,
            version_note=None,
            actor_user_id=actor_user_id,
            now=now,
        )
    )
    session.add(
        _new_member(
            workspace_id=workspace_id,
            document_id=newer_document_id,
            group_id=group.id,
            version_rank=2,
            is_latest=True,
            version_note=_clean_note(version_note),
            actor_user_id=actor_user_id,
            now=now,
        )
    )
    return group


async def _insert_member_chronologically(
    session: AsyncSession,
    *,
    group_id: UUID,
    workspace_id: UUID,
    document_id: UUID,
    version_note: str | None,
    actor_user_id: UUID | None,
    now: datetime,
    must_rank_after: UUID | None = None,
    must_rank_before: UUID | None = None,
) -> DocumentVersionMember:
    """Add ``document_id`` to a group at its chronological position.

    Existing members keep their relative order; only the new document moves.
    ``must_rank_after`` / ``must_rank_before`` carry the user's explicit pair
    constraint (the newer document must outrank the older one) and always win
    over chronology: a user's statement is never overruled by a period label.
    """
    existing = await _load_group_member_rows(session, group_id=group_id)
    link, profile = await _require_live_workspace_document(
        session, workspace_id=workspace_id, document_id=document_id
    )
    new_chronology = _build_chronology(
        effective_date=profile.effective_date if profile is not None else None,
        period_label=profile.period_label if profile is not None else None,
        version_label=profile.version_label if profile is not None else None,
        filename=link.filename,
        created_at=link.created_at,
        document_id=document_id,
    )

    calibrated = _calibrate_group_chronologies(
        [*(_member_chronology(*row) for row in existing), new_chronology]
    )
    existing_keys = [_calibrated_sort_key(c) for c in calibrated[:-1]]
    new_key = _calibrated_sort_key(calibrated[-1])

    index = sum(1 for existing_key in existing_keys if existing_key < new_key)
    positions = {row[0].document_id: offset for offset, row in enumerate(existing)}
    if must_rank_after is not None and must_rank_after in positions:
        index = max(index, positions[must_rank_after] + 1)
    if must_rank_before is not None and must_rank_before in positions:
        index = min(index, positions[must_rank_before])
    index = max(0, min(index, len(existing)))

    total = len(existing) + 1
    for offset, row in enumerate(existing):
        member = row[0]
        member.version_rank = offset + 1 if offset < index else offset + 2
        member.is_latest = member.version_rank == total

    member = _new_member(
        workspace_id=workspace_id,
        document_id=document_id,
        group_id=group_id,
        version_rank=index + 1,
        is_latest=index == len(existing),
        version_note=_clean_note(version_note),
        actor_user_id=actor_user_id,
        now=now,
    )
    session.add(member)
    return member


async def _append_newer_to_group(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    newer_document_id: UUID,
    older_member: DocumentVersionMember,
    group_name: str | None,
    relation_kind: str | None,
    version_note: str | None,
    actor_user_id: UUID | None,
    now: datetime,
) -> DocumentVersionGroup:
    group = await _prepare_existing_group(
        session,
        group_id=older_member.group_id,
        group_name=group_name,
        relation_kind=relation_kind,
        now=now,
    )
    await _normalize_group_ranks(session, group_id=group.id)
    await _insert_member_chronologically(
        session,
        group_id=group.id,
        workspace_id=workspace_id,
        document_id=newer_document_id,
        version_note=version_note,
        actor_user_id=actor_user_id,
        now=now,
        must_rank_after=older_member.document_id,
    )
    await session.flush()
    return group


async def _insert_older_into_group(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    older_document_id: UUID,
    newer_member: DocumentVersionMember,
    group_name: str | None,
    relation_kind: str | None,
    version_note: str | None,
    actor_user_id: UUID | None,
    now: datetime,
) -> DocumentVersionGroup:
    group = await _prepare_existing_group(
        session,
        group_id=newer_member.group_id,
        group_name=group_name,
        relation_kind=relation_kind,
        now=now,
    )
    await _normalize_group_ranks(session, group_id=group.id)
    note = _clean_note(version_note)
    if note:
        newer_member.version_note = note
    await _insert_member_chronologically(
        session,
        group_id=group.id,
        workspace_id=workspace_id,
        document_id=older_document_id,
        version_note=None,
        actor_user_id=actor_user_id,
        now=now,
        must_rank_before=newer_member.document_id,
    )
    await session.flush()
    return group


async def _merge_into_newer_group(
    session: AsyncSession,
    *,
    newer_member: DocumentVersionMember,
    older_member: DocumentVersionMember,
    group_name: str | None,
    relation_kind: str | None,
    version_note: str | None,
    now: datetime,
) -> DocumentVersionGroup:
    group = await _prepare_existing_group(
        session,
        group_id=newer_member.group_id,
        group_name=group_name,
        relation_kind=relation_kind,
        now=now,
    )
    note = _clean_note(version_note)
    if note:
        newer_member.version_note = note

    if newer_member.group_id == older_member.group_id:
        if newer_member.version_rank < older_member.version_rank:
            newer_member.version_rank, older_member.version_rank = (
                older_member.version_rank,
                newer_member.version_rank,
            )
        return group

    old_group_id = older_member.group_id
    old_members = await _normalize_group_ranks(session, group_id=old_group_id)
    new_members = await _normalize_group_ranks(session, group_id=group.id)
    offset = len(old_members)
    for member in new_members:
        member.version_rank += offset
    for idx, member in enumerate(old_members, start=1):
        member.group_id = group.id
        member.version_rank = idx
        member.is_latest = False
    await session.flush()
    await session.execute(
        delete(DocumentVersionGroup).where(DocumentVersionGroup.id == old_group_id)
    )
    return group


async def link_document_versions(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    newer_document_id: UUID,
    older_document_id: UUID,
    relation_kind: str | None = None,
    group_name: str | None = None,
    version_note: str | None = None,
    actor_user_id: UUID | None = None,
    commit: bool = True,
) -> DocumentVersionGroup:
    _validate_link_targets(newer_document_id, older_document_id, relation_kind)

    newer_link, newer_profile = await _require_live_workspace_document(
        session, workspace_id=workspace_id, document_id=newer_document_id
    )
    await _require_live_workspace_document(
        session, workspace_id=workspace_id, document_id=older_document_id
    )

    newer_member = await session.get(DocumentVersionMember, (workspace_id, newer_document_id))
    older_member = await session.get(DocumentVersionMember, (workspace_id, older_document_id))
    now = datetime.now(UTC)

    group: DocumentVersionGroup
    if newer_member is None and older_member is None:
        group = await _create_group_with_pair(
            session,
            workspace_id=workspace_id,
            newer_document_id=newer_document_id,
            older_document_id=older_document_id,
            newer_link=newer_link,
            newer_profile=newer_profile,
            relation_kind=relation_kind,
            group_name=group_name,
            version_note=version_note,
            actor_user_id=actor_user_id,
            now=now,
        )
    elif newer_member is None:
        assert older_member is not None
        group = await _append_newer_to_group(
            session,
            workspace_id=workspace_id,
            newer_document_id=newer_document_id,
            older_member=older_member,
            group_name=group_name,
            relation_kind=relation_kind,
            version_note=version_note,
            actor_user_id=actor_user_id,
            now=now,
        )
    elif older_member is None:
        group = await _insert_older_into_group(
            session,
            workspace_id=workspace_id,
            older_document_id=older_document_id,
            newer_member=newer_member,
            group_name=group_name,
            relation_kind=relation_kind,
            version_note=version_note,
            actor_user_id=actor_user_id,
            now=now,
        )
    else:
        group = await _merge_into_newer_group(
            session,
            newer_member=newer_member,
            older_member=older_member,
            group_name=group_name,
            relation_kind=relation_kind,
            version_note=version_note,
            now=now,
        )

    await session.flush()
    final_members = await _normalize_group_ranks(session, group_id=group.id)
    await session.flush()
    await recompute_group_temporal_validity(session, group_id=group.id, now=now)
    await _mark_group_suggestions_confirmed(
        session,
        workspace_id=workspace_id,
        member_doc_ids=[m.document_id for m in final_members],
        actor_user_id=actor_user_id,
    )

    await _commit_or_flush(session, commit=commit)
    return group


async def _require_workspace_suggestion(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    suggestion_id: UUID,
) -> DocumentVersionSuggestion:
    suggestion = await session.scalar(
        select(DocumentVersionSuggestion).where(
            DocumentVersionSuggestion.id == suggestion_id,
            DocumentVersionSuggestion.workspace_id == workspace_id,
        )
    )
    if suggestion is None:
        raise AppError(
            status_code=404,
            code="version_suggestion_not_found",
            title="Version suggestion not found",
            detail="The requested version suggestion does not exist in this workspace.",
        )
    return suggestion


def _resolve_suggestion_choice(
    suggestion: DocumentVersionSuggestion,
    *,
    newer_document_id: UUID | None,
    relation_kind: str | None,
) -> tuple[UUID, UUID, str]:
    chosen_newer = newer_document_id or suggestion.suggested_newer_document_id
    if chosen_newer not in (suggestion.document_a_id, suggestion.document_b_id):
        raise AppError(
            status_code=422,
            code="invalid_newer_document",
            title="Invalid newer document",
            detail="newer_document_id must be one of the two suggested documents.",
        )
    chosen_older = (
        suggestion.document_b_id
        if chosen_newer == suggestion.document_a_id
        else suggestion.document_a_id
    )
    return chosen_newer, chosen_older, relation_kind or suggestion.suggested_relation


def _mark_suggestion_resolved(
    suggestion: DocumentVersionSuggestion,
    *,
    status: str,
    actor_user_id: UUID | None,
) -> None:
    now = datetime.now(UTC)
    suggestion.status = status
    suggestion.resolved_by_user_id = actor_user_id
    suggestion.resolved_at = now
    suggestion.updated_at = now


async def confirm_suggestion(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    suggestion_id: UUID,
    actor_user_id: UUID | None = None,
    relation_kind: str | None = None,
    newer_document_id: UUID | None = None,
    group_name: str | None = None,
    commit: bool = True,
) -> tuple[DocumentVersionSuggestion, DocumentVersionGroup]:
    suggestion = await _require_workspace_suggestion(
        session, workspace_id=workspace_id, suggestion_id=suggestion_id
    )
    if suggestion.status != VERSION_SUGGESTION_PENDING:
        raise AppError(
            status_code=409,
            code="version_suggestion_already_resolved",
            title="Version suggestion already resolved",
            detail=f"This suggestion is already {suggestion.status}.",
        )

    chosen_newer, chosen_older, chosen_relation = _resolve_suggestion_choice(
        suggestion,
        newer_document_id=newer_document_id,
        relation_kind=relation_kind,
    )
    group = await link_document_versions(
        session,
        workspace_id=workspace_id,
        newer_document_id=chosen_newer,
        older_document_id=chosen_older,
        relation_kind=chosen_relation,
        group_name=group_name,
        actor_user_id=actor_user_id,
        commit=False,
    )
    _mark_suggestion_resolved(
        suggestion,
        status=VERSION_SUGGESTION_CONFIRMED,
        actor_user_id=actor_user_id,
    )
    await _commit_or_flush(session, commit=commit)
    return suggestion, group


async def dismiss_suggestion(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    suggestion_id: UUID,
    actor_user_id: UUID | None = None,
    commit: bool = True,
) -> DocumentVersionSuggestion:
    suggestion = await _require_workspace_suggestion(
        session, workspace_id=workspace_id, suggestion_id=suggestion_id
    )
    _mark_suggestion_resolved(
        suggestion,
        status=VERSION_SUGGESTION_DISMISSED,
        actor_user_id=actor_user_id,
    )
    await _commit_or_flush(session, commit=commit)
    return suggestion


async def unlink_document_version(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    commit: bool = True,
) -> bool:
    member = await session.get(DocumentVersionMember, (workspace_id, document_id))
    if member is None:
        return False
    group_id = member.group_id
    await session.delete(member)
    await session.flush()

    remaining = list(
        (
            await session.scalars(
                select(DocumentVersionMember)
                .where(DocumentVersionMember.group_id == group_id)
                .order_by(
                    DocumentVersionMember.version_rank.asc(),
                    DocumentVersionMember.linked_at.asc(),
                )
            )
        ).all()
    )
    if len(remaining) <= 1:
        for leftover in remaining:
            await session.delete(leftover)
        await session.flush()
        await session.execute(
            delete(DocumentVersionGroup).where(DocumentVersionGroup.id == group_id)
        )
    else:
        await _normalize_group_ranks(session, group_id=group_id)
        await session.flush()
        await recompute_group_temporal_validity(session, group_id=group_id)

    await _commit_or_flush(session, commit=commit)
    return True


async def _apply_member_order(
    session: AsyncSession,
    *,
    group_id: UUID,
    member_order: Sequence[UUID],
) -> None:
    members = list(
        (
            await session.scalars(
                select(DocumentVersionMember).where(DocumentVersionMember.group_id == group_id)
            )
        ).all()
    )
    member_by_doc = {m.document_id: m for m in members}
    if len(member_order) != len(members) or set(member_order) != set(member_by_doc.keys()):
        raise AppError(
            status_code=422,
            code="invalid_member_order",
            title="Invalid member order",
            detail=("member_order must list every document currently in this version group once."),
        )
    total = len(member_order)
    for idx, doc_id in enumerate(member_order, start=1):
        member = member_by_doc[doc_id]
        member.version_rank = idx
        member.is_latest = idx == total


async def _apply_chronological_order(session: AsyncSession, *, group_id: UUID) -> None:
    """Rewrite ranks oldest -> newest using document chronology.

    The sort is stable, so documents that carry no chronological signal keep
    their current relative order instead of being shuffled arbitrarily.
    """
    rows = await _load_group_member_rows(session, group_id=group_id)
    calibrated = _calibrate_group_chronologies([_member_chronology(*row) for row in rows])
    paired = list(zip(rows, calibrated, strict=True))
    paired.sort(key=lambda item: _calibrated_sort_key(item[1]))
    ordered = [row for row, _ in paired]
    total = len(ordered)
    for index, row in enumerate(ordered, start=1):
        member = row[0]
        member.version_rank = index
        member.is_latest = index == total


async def update_version_group(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    group_id: UUID,
    name: str | None = None,
    relation_kind: str | None = None,
    member_order: Sequence[UUID] | None = None,
    sort_by: str | None = None,
    commit: bool = True,
) -> DocumentVersionGroup:
    if member_order is not None and sort_by is not None:
        raise AppError(
            status_code=422,
            code="conflicting_group_order",
            title="Conflicting group order",
            detail="Provide either member_order or sort_by, not both.",
        )
    if sort_by is not None and sort_by != "chronological":
        raise AppError(
            status_code=422,
            code="invalid_sort_by",
            title="Invalid sort order",
            detail="sort_by only supports 'chronological'.",
        )

    group = await session.scalar(
        select(DocumentVersionGroup).where(
            DocumentVersionGroup.id == group_id,
            DocumentVersionGroup.workspace_id == workspace_id,
        )
    )
    if group is None:
        raise AppError(
            status_code=404,
            code="version_group_not_found",
            title="Version group not found",
            detail="The requested version group does not exist in this workspace.",
        )
    if relation_kind is not None:
        _validate_relation_kind(relation_kind)
        group.relation_kind = relation_kind
    if name is not None:
        cleaned_name = name.strip()[:255]
        if not cleaned_name:
            raise AppError(
                status_code=422,
                code="invalid_group_name",
                title="Invalid group name",
                detail="Version group name cannot be blank.",
            )
        group.name = cleaned_name

    if member_order is not None:
        await _apply_member_order(session, group_id=group_id, member_order=member_order)
    elif sort_by == "chronological":
        await _apply_chronological_order(session, group_id=group_id)

    group.updated_at = datetime.now(UTC)
    if member_order is not None or sort_by is not None or relation_kind is not None:
        await session.flush()
        await recompute_group_temporal_validity(session, group_id=group_id, now=group.updated_at)
    await _commit_or_flush(session, commit=commit)
    return group


async def cleanup_document_versions_on_unlink(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
) -> None:
    await session.execute(
        delete(DocumentVersionSuggestion).where(
            DocumentVersionSuggestion.workspace_id == workspace_id,
            or_(
                DocumentVersionSuggestion.document_a_id == document_id,
                DocumentVersionSuggestion.document_b_id == document_id,
            ),
        )
    )
    await unlink_document_version(
        session,
        workspace_id=workspace_id,
        document_id=document_id,
        commit=False,
    )
