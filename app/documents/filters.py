"""Typed metadata filters shared by document search and retrieval.

The same filter vocabulary is accepted by ``find_documents``,
``search_context`` and ``search_text`` so a caller can narrow by category,
entity, document number or effective-date range without hand-writing SQL.
Everything here resolves to a ``set[UUID]`` of eligible document IDs, which
both the ORM queries and the raw vector SQL can consume as one ``IN`` clause.
That keeps the filtering identical on PostgreSQL and SQLite, where JSON and
date functions differ.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Document,
    DocumentEntity,
    DocumentProfile,
    DocumentWorkspace,
    WorkspaceEntity,
)
from app.documents.intelligence import DOC_CATEGORIES, DOC_CATEGORY_SET, normalize_entity_name
from app.documents.version_temporal import parse_as_of_date

_DOCUMENT_NUMBER_SEPARATORS_RE = re.compile(r"[\s\-_/]+")
_ENTITY_ROLES = ("primary", "counterparty")


def normalize_document_number(value: str) -> str:
    """Collapse the punctuation that document numbers are formatted with.

    ``SOP-HR-014``, ``sop hr 014`` and ``SOP_HR_014`` are the same identifier;
    ``SOP-HR-01`` is not, because the digits are part of the number rather than
    a separator.
    """
    return _DOCUMENT_NUMBER_SEPARATORS_RE.sub("", value).lower()


def _parse_filter_date(value: date | str, field_name: str) -> date:
    try:
        parsed = parse_as_of_date(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO date in YYYY-MM-DD format") from exc
    if parsed is None:  # pragma: no cover - parse_as_of_date only returns None for None
        raise ValueError(f"{field_name} must be an ISO date in YYYY-MM-DD format")
    return parsed


@dataclass(frozen=True)
class DocumentMetadataFilter:
    """The structured metadata constraints one search may carry."""

    doc_category: str | None = None
    entity: str | None = None
    document_number: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None

    @property
    def is_active(self) -> bool:
        return any(
            value is not None
            for value in (
                self.doc_category,
                self.entity,
                self.document_number,
                self.effective_from,
                self.effective_to,
            )
        )

    def to_summary_dict(self) -> dict[str, str]:
        summary: dict[str, str] = {}
        if self.doc_category is not None:
            summary["doc_category"] = self.doc_category
        if self.entity is not None:
            summary["entity"] = self.entity
        if self.document_number is not None:
            summary["document_number"] = self.document_number
        if self.effective_from is not None:
            summary["effective_from"] = self.effective_from.isoformat()
        if self.effective_to is not None:
            summary["effective_to"] = self.effective_to.isoformat()
        return summary

    def describe(self) -> str:
        summary = self.to_summary_dict()
        if not summary:
            return "no filters"
        return ", ".join(f"{key}={value}" for key, value in summary.items())


def build_document_filter(
    *,
    doc_category: str | None = None,
    entity: str | None = None,
    document_number: str | None = None,
    effective_from: date | str | None = None,
    effective_to: date | str | None = None,
) -> DocumentMetadataFilter:
    """Validate and normalize caller-supplied filters.

    Bad input raises ``ValueError`` here, before any query runs, so a tool
    caller gets a clear rejection instead of a silently empty result.
    """
    normalized_category: str | None = None
    if doc_category is not None:
        candidate = doc_category.strip().lower()
        if candidate:
            if candidate not in DOC_CATEGORY_SET:
                allowed = ", ".join(DOC_CATEGORIES)
                raise ValueError(f"doc_category must be one of: {allowed}")
            normalized_category = candidate

    normalized_entity: str | None = None
    if entity is not None:
        normalized_entity = entity.strip() or None

    normalized_number: str | None = None
    if document_number is not None:
        normalized_number = document_number.strip() or None

    parsed_from = (
        _parse_filter_date(effective_from, "effective_from") if effective_from is not None else None
    )
    parsed_to = (
        _parse_filter_date(effective_to, "effective_to") if effective_to is not None else None
    )
    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise ValueError("effective_from must be on or before effective_to")

    return DocumentMetadataFilter(
        doc_category=normalized_category,
        entity=normalized_entity,
        document_number=normalized_number,
        effective_from=parsed_from,
        effective_to=parsed_to,
    )


def _name_matches_query(name: str, normalized_query: str, query_cf: str) -> bool:
    if not name.strip():
        return False
    if normalize_entity_name(name) == normalized_query:
        return True
    return bool(query_cf) and query_cf in name.casefold()


def _entity_record_matches(entity: WorkspaceEntity, normalized_query: str, query_cf: str) -> bool:
    if entity.normalized_name == normalized_query:
        return True
    if query_cf and query_cf in entity.canonical_name.casefold():
        return True
    aliases = entity.aliases if isinstance(entity.aliases, list) else []
    return any(
        isinstance(alias, str) and _name_matches_query(alias, normalized_query, query_cf)
        for alias in aliases
    )


def _buckets_mention_entity(
    primary_entities: Any,
    counterparties: Any,
    normalized_query: str,
    query_cf: str,
) -> bool:
    for group in (primary_entities, counterparties):
        if not isinstance(group, list):
            continue
        for entry in group:
            if isinstance(entry, dict):
                name = entry.get("name")
                if isinstance(name, str) and _name_matches_query(name, normalized_query, query_cf):
                    return True
                aliases = entry.get("aliases")
                if isinstance(aliases, list) and any(
                    isinstance(alias, str)
                    and _name_matches_query(alias, normalized_query, query_cf)
                    for alias in aliases
                ):
                    return True
            elif isinstance(entry, str) and _name_matches_query(entry, normalized_query, query_cf):
                return True
    return False


def _profile_mentions_entity(
    profile: DocumentProfile, normalized_query: str, query_cf: str
) -> bool:
    return _buckets_mention_entity(
        profile.primary_entities, profile.counterparties, normalized_query, query_cf
    )


def _parse_iso_effective_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()[:10]
    if len(candidate) != 10:
        return None
    try:
        return parse_as_of_date(candidate)
    except ValueError:
        return None


def _profile_effective_date(profile: DocumentProfile) -> date | None:
    """Parse a stored ``effective_date`` only when it starts with an ISO day.

    This mirrors ``_as_of_document_clause``: a value shorter than ten
    characters, or one whose first ten characters are not a real calendar
    date, never satisfies an effective-date range.
    """
    return _parse_iso_effective_date(profile.effective_date)


def _profile_matches_filters(
    profile: DocumentProfile | None, filters: DocumentMetadataFilter
) -> bool:
    if filters.doc_category is not None and (
        profile is None or profile.doc_category != filters.doc_category
    ):
        return False

    if filters.document_number is not None:
        if profile is None or not profile.document_number:
            return False
        if normalize_document_number(profile.document_number) != normalize_document_number(
            filters.document_number
        ):
            return False

    if filters.effective_from is not None or filters.effective_to is not None:
        if profile is None:
            return False
        effective = _profile_effective_date(profile)
        if effective is None:
            return False
        if filters.effective_from is not None and effective < filters.effective_from:
            return False
        if filters.effective_to is not None and effective > filters.effective_to:
            return False

    return True


async def resolve_filtered_document_ids(
    session: AsyncSession,
    workspace_ids: Sequence[UUID],
    filters: DocumentMetadataFilter,
) -> set[UUID] | None:
    """Return the live documents in scope that satisfy ``filters``.

    ``None`` means "no metadata filter was active, so nothing should be
    narrowed". An empty set means "the filters exclude every document", which
    callers must treat as a certified zero-evidence result rather than a
    reason to fall back to an unfiltered search.
    """
    if not filters.is_active:
        return None
    if not workspace_ids:
        return set()

    stmt = (
        select(
            Document.id,
            DocumentProfile.doc_category,
            DocumentProfile.document_number,
            DocumentProfile.effective_date,
            DocumentProfile.primary_entities,
            DocumentProfile.counterparties,
        )
        .join(DocumentWorkspace, DocumentWorkspace.document_id == Document.id)
        .join(DocumentProfile, DocumentProfile.document_id == Document.id)
        .where(
            DocumentWorkspace.workspace_id.in_(list(workspace_ids)),
            DocumentWorkspace.deleted_at.is_(None),
            Document.deleted_at.is_(None),
        )
    )
    if filters.doc_category is not None:
        stmt = stmt.where(DocumentProfile.doc_category == filters.doc_category)
    if filters.document_number is not None:
        stmt = stmt.where(DocumentProfile.document_number.is_not(None))
    if filters.effective_from is not None or filters.effective_to is not None:
        stmt = stmt.where(DocumentProfile.effective_date.is_not(None))

    rows = (await session.execute(stmt)).all()
    if not rows:
        return set()

    # Pre-filter by non-entity scalar fields before touching entities.
    normalized_target_num = (
        normalize_document_number(filters.document_number)
        if filters.document_number is not None
        else None
    )
    candidate_rows: list[tuple[UUID, Any, Any]] = []
    for doc_id, _cat, doc_num, eff_date, primary_entities, counterparties in rows:
        if normalized_target_num is not None and (
            not doc_num or normalize_document_number(doc_num) != normalized_target_num
        ):
            continue
        if filters.effective_from is not None or filters.effective_to is not None:
            effective = _parse_iso_effective_date(eff_date)
            if effective is None:
                continue
            if filters.effective_from is not None and effective < filters.effective_from:
                continue
            if filters.effective_to is not None and effective > filters.effective_to:
                continue
        candidate_rows.append((doc_id, primary_entities, counterparties))

    if not candidate_rows:
        return set()

    if filters.entity is None:
        return {doc_id for doc_id, _, _ in candidate_rows}

    candidate_ids = {doc_id for doc_id, _, _ in candidate_rows}
    normalized_query = normalize_entity_name(filters.entity)
    if not normalized_query:
        normalized_query = filters.entity.casefold()
    query_cf = filters.entity.casefold()

    matched: set[UUID] = set()
    # Push entity match into SQL on WorkspaceEntity, scoped to candidate_ids only.
    like_norm = f"%{normalized_query}%"
    like_raw = f"%{query_cf}%"
    canonical_rows = (
        await session.execute(
            select(DocumentEntity.document_id, WorkspaceEntity)
            .join(WorkspaceEntity, WorkspaceEntity.id == DocumentEntity.entity_id)
            .where(
                DocumentEntity.workspace_id.in_(list(workspace_ids)),
                DocumentEntity.document_id.in_(list(candidate_ids)),
                DocumentEntity.role.in_(_ENTITY_ROLES),
                or_(
                    WorkspaceEntity.normalized_name == normalized_query,
                    WorkspaceEntity.normalized_name.ilike(like_norm),
                    WorkspaceEntity.canonical_name.ilike(like_raw),
                    cast(WorkspaceEntity.aliases, String).ilike(like_raw),
                ),
            )
        )
    ).all()
    for doc_id, entity in canonical_rows:
        if _entity_record_matches(entity, normalized_query, query_cf):
            matched.add(doc_id)

    for doc_id, primary_entities, counterparties in candidate_rows:
        if doc_id in matched:
            continue
        if _buckets_mention_entity(primary_entities, counterparties, normalized_query, query_cf):
            matched.add(doc_id)
    return matched
