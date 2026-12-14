"""Detection and persistence of version suggestions for one document."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    VERSION_SUGGESTION_CONFIRMED,
    VERSION_SUGGESTION_DISMISSED,
    VERSION_SUGGESTION_PENDING,
    Document,
    DocumentProfile,
    DocumentVersionMember,
    DocumentVersionSuggestion,
    DocumentWorkspace,
)
from app.documents.version_scoring import (
    _MAX_SUGGESTIONS_PER_DOC,
    _SUGGESTION_THRESHOLD,
    _ordered_pair,
    _pick_newer_document,
    _score_candidate_pair,
)
from app.documents.version_types import _CandidateDoc


async def _load_candidate_documents(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
) -> tuple[_CandidateDoc | None, list[_CandidateDoc]]:
    rows = (
        await session.execute(
            select(
                DocumentWorkspace.document_id,
                DocumentWorkspace.filename,
                DocumentWorkspace.created_at,
                DocumentProfile,
            )
            .join(Document, Document.id == DocumentWorkspace.document_id)
            .outerjoin(
                DocumentProfile, DocumentProfile.document_id == DocumentWorkspace.document_id
            )
            .where(
                DocumentWorkspace.workspace_id == workspace_id,
                DocumentWorkspace.deleted_at.is_(None),
                Document.deleted_at.is_(None),
            )
        )
    ).all()

    target: _CandidateDoc | None = None
    others: list[_CandidateDoc] = []
    for doc_id, filename, created_at, profile in rows:
        candidate = _CandidateDoc(
            document_id=doc_id,
            filename=filename,
            created_at=created_at,
            profile=profile,
        )
        if doc_id == document_id:
            target = candidate
        else:
            others.append(candidate)
    return target, others


async def _document_group_memberships(
    session: AsyncSession, *, workspace_id: UUID
) -> dict[UUID, UUID]:
    members = (
        await session.execute(
            select(DocumentVersionMember.document_id, DocumentVersionMember.group_id).where(
                DocumentVersionMember.workspace_id == workspace_id
            )
        )
    ).all()
    return {doc_id: group_id for doc_id, group_id in members}


async def _existing_suggestion_pairs(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
) -> dict[tuple[UUID, UUID], DocumentVersionSuggestion]:
    existing_rows = (
        await session.scalars(
            select(DocumentVersionSuggestion).where(
                DocumentVersionSuggestion.workspace_id == workspace_id,
                or_(
                    DocumentVersionSuggestion.document_a_id == document_id,
                    DocumentVersionSuggestion.document_b_id == document_id,
                ),
            )
        )
    ).all()
    return {(row.document_a_id, row.document_b_id): row for row in existing_rows}


def _rank_candidate_matches(
    target: _CandidateDoc,
    others: list[_CandidateDoc],
    *,
    document_id: UUID,
    target_group: UUID | None,
    doc_to_group: dict[UUID, UUID],
    existing_by_pair: dict[tuple[UUID, UUID], DocumentVersionSuggestion],
) -> list[tuple[float, _CandidateDoc, list[str], str]]:
    scored: list[tuple[float, _CandidateDoc, list[str], str]] = []
    for other in others:
        if target_group is not None and doc_to_group.get(other.document_id) == target_group:
            continue
        pair = _ordered_pair(document_id, other.document_id)
        existing = existing_by_pair.get(pair)
        if existing is not None and existing.status in (
            VERSION_SUGGESTION_DISMISSED,
            VERSION_SUGGESTION_CONFIRMED,
        ):
            continue
        confidence, reasons, relation = _score_candidate_pair(target, other)
        if confidence >= _SUGGESTION_THRESHOLD:
            scored.append((confidence, other, reasons, relation))

    scored.sort(key=lambda item: (-item[0], str(item[1].document_id)))
    return scored[:_MAX_SUGGESTIONS_PER_DOC]


async def _persist_suggestions(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    target: _CandidateDoc,
    top_matches: list[tuple[float, _CandidateDoc, list[str], str]],
    existing_by_pair: dict[tuple[UUID, UUID], DocumentVersionSuggestion],
) -> list[DocumentVersionSuggestion]:
    now = datetime.now(UTC)
    persisted: list[DocumentVersionSuggestion] = []
    for confidence, other, reasons, relation in top_matches:
        pair_a, pair_b = _ordered_pair(document_id, other.document_id)
        newer_id = _pick_newer_document(target, other)
        existing = existing_by_pair.get((pair_a, pair_b))
        if existing is not None:
            existing.confidence = confidence
            existing.reasons = reasons
            existing.suggested_newer_document_id = newer_id
            existing.suggested_relation = relation
            existing.updated_at = now
            persisted.append(existing)
        else:
            suggestion = DocumentVersionSuggestion(
                workspace_id=workspace_id,
                document_a_id=pair_a,
                document_b_id=pair_b,
                suggested_newer_document_id=newer_id,
                suggested_relation=relation,
                confidence=confidence,
                reasons=reasons,
                status=VERSION_SUGGESTION_PENDING,
                created_at=now,
                updated_at=now,
            )
            session.add(suggestion)
            persisted.append(suggestion)
    return persisted


async def detect_version_suggestions_for_document(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    commit: bool = True,
) -> list[DocumentVersionSuggestion]:
    target, others = await _load_candidate_documents(
        session, workspace_id=workspace_id, document_id=document_id
    )
    if target is None or not others:
        return []

    doc_to_group = await _document_group_memberships(session, workspace_id=workspace_id)
    existing_by_pair = await _existing_suggestion_pairs(
        session, workspace_id=workspace_id, document_id=document_id
    )
    top_matches = _rank_candidate_matches(
        target,
        others,
        document_id=document_id,
        target_group=doc_to_group.get(document_id),
        doc_to_group=doc_to_group,
        existing_by_pair=existing_by_pair,
    )
    persisted = await _persist_suggestions(
        session,
        workspace_id=workspace_id,
        document_id=document_id,
        target=target,
        top_matches=top_matches,
        existing_by_pair=existing_by_pair,
    )

    if commit:
        await session.commit()
    else:
        await session.flush()
    return persisted
