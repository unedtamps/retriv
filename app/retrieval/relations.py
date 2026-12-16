"""Fixed, read-only multi-hop traversal over workspace entities and document relations.

Queries ``workspace_entities``, ``document_entities``, and ``document_relations``
directly inside PostgreSQL (and SQLite in unit tests) using a bounded
``WITH RECURSIVE`` CTE (1-2 hops) with cycle prevention, strict workspace
isolation, active-link checks, and optional ``as_of`` date filtering.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import ColumnElement, String, and_, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    DOCUMENT_RELATION_TYPES,
    ENTITY_ROLE_COUNTERPARTY,
    ENTITY_ROLE_MENTIONED,
    ENTITY_ROLE_PRIMARY,
    Document,
    DocumentEntity,
    DocumentProfile,
    DocumentRelation,
    DocumentWorkspace,
    WorkspaceEntity,
)
from app.documents.intelligence import normalize_entity_name

MIN_HOPS = 1
MAX_HOPS = 2
DEFAULT_TRAVERSAL_LIMIT = 25
MAX_TRAVERSAL_LIMIT = 50
_AS_OF_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RELATION_TYPE_SET = frozenset(DOCUMENT_RELATION_TYPES)
_DEFAULT_ENTITY_ROLES: tuple[str, ...] = (ENTITY_ROLE_PRIMARY, ENTITY_ROLE_COUNTERPARTY)
_ALL_ENTITY_ROLES: tuple[str, ...] = (
    ENTITY_ROLE_PRIMARY,
    ENTITY_ROLE_COUNTERPARTY,
    ENTITY_ROLE_MENTIONED,
)


@dataclass(frozen=True)
class MatchedEntity:
    entity_id: UUID
    workspace_id: UUID
    canonical_name: str
    entity_type: str
    aliases: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RelatedDocumentInfo:
    document_id: UUID
    workspace_id: UUID
    filename: str
    title: str | None = None
    doc_category: str | None = None
    document_number: str | None = None
    effective_date: str | None = None
    hop: int = 0
    roles: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TraversalStep:
    edge_id: UUID
    source_document_id: UUID
    source_label: str
    target_document_id: UUID
    target_label: str
    relation_type: str
    direction: Literal["outbound", "inbound"]
    confidence: float
    evidence_note: str | None = None


@dataclass(frozen=True)
class TraversalPath:
    workspace_id: UUID
    hops: int
    start_document_id: UUID
    end_document_id: UUID
    steps: list[TraversalStep] = field(default_factory=list)


@dataclass(frozen=True)
class RelatedDocumentsResult:
    status: Literal["found", "no_qualifying_evidence"]
    max_hops: int
    relation_types: list[str] = field(default_factory=list)
    as_of: str | None = None
    seed_document_id: UUID | None = None
    entity_query: str | None = None
    matched_entities: list[MatchedEntity] = field(default_factory=list)
    seed_documents: list[RelatedDocumentInfo] = field(default_factory=list)
    related_documents: list[RelatedDocumentInfo] = field(default_factory=list)
    paths: list[TraversalPath] = field(default_factory=list)


def parse_as_of(raw: date | str | None) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        trimmed = raw.strip()
        if _AS_OF_RE.match(trimmed):
            try:
                return date.fromisoformat(trimmed)
            except ValueError:
                pass
    raise ValueError("as_of must be an ISO date in YYYY-MM-DD format")


def validate_relation_types(relation_types: Sequence[str] | None) -> list[str]:
    if not relation_types:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in relation_types:
        if not isinstance(raw, str):
            raise ValueError(f"Invalid relation_type: {raw!r}")
        normalized = raw.strip().upper()
        if normalized not in _RELATION_TYPE_SET:
            allowed = ", ".join(DOCUMENT_RELATION_TYPES)
            raise ValueError(f"Unsupported relation_type {raw!r}; expected one of: {allowed}")
        if normalized not in seen:
            seen.add(normalized)
            cleaned.append(normalized)
    return cleaned


def _is_future_effective_date(effective_date: str | None, as_of: date | None) -> bool:
    if as_of is None or not isinstance(effective_date, str):
        return False
    candidate = effective_date.strip()[:10]
    if not _AS_OF_RE.match(candidate):
        return False
    try:
        return date.fromisoformat(candidate) > as_of
    except ValueError:
        return False


def _as_of_sql_filter(as_of_iso: str | None) -> ColumnElement[bool]:
    """Exclude documents whose ISO effective_date is strictly after ``as_of``."""
    if as_of_iso is None:
        return literal(True)
    eff = DocumentProfile.effective_date
    return or_(
        eff.is_(None),
        func.length(eff) < 10,
        func.substr(eff, 5, 1) != "-",
        func.substr(eff, 8, 1) != "-",
        func.substr(eff, 1, 10) <= as_of_iso,
    )


def _doc_label(doc: RelatedDocumentInfo | None, fallback_id: UUID) -> str:
    if doc is None:
        return str(fallback_id)
    if doc.document_number and doc.title:
        return f"{doc.title} ({doc.document_number})"
    return doc.title or doc.document_number or doc.filename


async def _resolve_entities(
    session: AsyncSession,
    *,
    workspace_ids: Sequence[UUID],
    entity_query: str,
) -> list[MatchedEntity]:
    trimmed = entity_query.strip()
    if not trimmed:
        return []

    entity_uuid: UUID | None = None
    try:
        entity_uuid = UUID(trimmed)
    except ValueError:
        entity_uuid = None

    normalized_query = normalize_entity_name(trimmed)
    lowered_query = trimmed.lower()

    candidates = list(
        (
            await session.scalars(
                select(WorkspaceEntity)
                .where(WorkspaceEntity.workspace_id.in_(workspace_ids))
                .order_by(WorkspaceEntity.canonical_name.asc(), WorkspaceEntity.id.asc())
            )
        ).all()
    )

    matched: list[MatchedEntity] = []
    for row in candidates:
        if (
            (entity_uuid is not None and row.id == entity_uuid)
            or (normalized_query and row.normalized_name == normalized_query)
            or row.canonical_name.lower() == lowered_query
        ):
            hit = True
        else:
            hit = any(
                isinstance(alias, str)
                and (
                    alias.strip().lower() == lowered_query
                    or (normalized_query and normalize_entity_name(alias) == normalized_query)
                )
                for alias in (row.aliases or [])
            )
        if hit:
            matched.append(
                MatchedEntity(
                    entity_id=row.id,
                    workspace_id=row.workspace_id,
                    canonical_name=row.canonical_name,
                    entity_type=row.entity_type,
                    aliases=list(row.aliases or []),
                )
            )
    return matched


async def _load_doc_metadata(
    session: AsyncSession,
    *,
    pairs: set[tuple[UUID, UUID]],
    roles_by_pair: dict[tuple[UUID, UUID], list[str]] | None = None,
    hop_by_pair: dict[tuple[UUID, UUID], int] | None = None,
) -> dict[tuple[UUID, UUID], RelatedDocumentInfo]:
    if not pairs:
        return {}
    ws_ids = {ws_id for ws_id, _ in pairs}
    doc_ids = {doc_id for _, doc_id in pairs}
    rows = (
        await session.execute(
            select(
                DocumentWorkspace.workspace_id,
                DocumentWorkspace.document_id,
                DocumentWorkspace.filename,
                DocumentProfile.title,
                DocumentProfile.doc_category,
                DocumentProfile.document_number,
                DocumentProfile.effective_date,
            )
            .join(Document, Document.id == DocumentWorkspace.document_id)
            .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
            .where(
                DocumentWorkspace.workspace_id.in_(ws_ids),
                DocumentWorkspace.document_id.in_(doc_ids),
                DocumentWorkspace.deleted_at.is_(None),
                Document.deleted_at.is_(None),
            )
        )
    ).all()

    result: dict[tuple[UUID, UUID], RelatedDocumentInfo] = {}
    for ws_id, doc_id, filename, title, category, doc_num, eff_date in rows:
        key = (ws_id, doc_id)
        if key not in pairs:
            continue
        result[key] = RelatedDocumentInfo(
            document_id=doc_id,
            workspace_id=ws_id,
            filename=filename,
            title=title,
            doc_category=category,
            document_number=doc_num,
            effective_date=eff_date,
            hop=(hop_by_pair or {}).get(key, 0),
            roles=sorted((roles_by_pair or {}).get(key, [])),
        )
    return result


async def find_related_documents(
    session: AsyncSession,
    *,
    workspace_ids: Sequence[UUID],
    document_id: UUID | None = None,
    entity: str | None = None,
    relation_types: Sequence[str] | None = None,
    max_hops: int = MIN_HOPS,
    as_of: date | str | None = None,
    include_mentioned: bool = False,
    limit: int = DEFAULT_TRAVERSAL_LIMIT,
) -> RelatedDocumentsResult:
    if document_id is None and (entity is None or not entity.strip()):
        raise ValueError("Provide either document_id or entity to traverse related documents.")
    if max_hops < MIN_HOPS or max_hops > MAX_HOPS:
        raise ValueError(f"max_hops must be between {MIN_HOPS} and {MAX_HOPS}.")

    normalized_relations = validate_relation_types(relation_types)
    as_of_date = parse_as_of(as_of)
    as_of_iso = as_of_date.isoformat() if as_of_date is not None else None
    clamped_limit = max(1, min(limit, MAX_TRAVERSAL_LIMIT))

    scoped_ws_ids = list(dict.fromkeys(workspace_ids))
    if not scoped_ws_ids:
        return RelatedDocumentsResult(
            status="no_qualifying_evidence",
            max_hops=max_hops,
            relation_types=normalized_relations,
            as_of=as_of_iso,
            seed_document_id=document_id,
            entity_query=entity.strip() if isinstance(entity, str) and entity.strip() else None,
        )

    matched_entities: list[MatchedEntity] = []
    seed_pairs: set[tuple[UUID, UUID]] = set()
    roles_by_pair: dict[tuple[UUID, UUID], list[str]] = {}

    if document_id is not None:
        doc_rows = (
            await session.execute(
                select(
                    DocumentWorkspace.workspace_id,
                    DocumentWorkspace.document_id,
                    DocumentProfile.effective_date,
                )
                .join(Document, Document.id == DocumentWorkspace.document_id)
                .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
                .where(
                    DocumentWorkspace.workspace_id.in_(scoped_ws_ids),
                    DocumentWorkspace.document_id == document_id,
                    DocumentWorkspace.deleted_at.is_(None),
                    Document.deleted_at.is_(None),
                )
            )
        ).all()
        for ws_id, doc_id, eff_date in doc_rows:
            if not _is_future_effective_date(eff_date, as_of_date):
                seed_pairs.add((ws_id, doc_id))

    entity_query_clean = entity.strip() if isinstance(entity, str) and entity.strip() else None
    if entity_query_clean is not None:
        matched_entities = await _resolve_entities(
            session, workspace_ids=scoped_ws_ids, entity_query=entity_query_clean
        )
        if matched_entities:
            allowed_roles = _ALL_ENTITY_ROLES if include_mentioned else _DEFAULT_ENTITY_ROLES
            entity_ids = [item.entity_id for item in matched_entities]
            link_rows = (
                await session.execute(
                    select(
                        DocumentEntity.workspace_id,
                        DocumentEntity.document_id,
                        DocumentEntity.role,
                        DocumentProfile.effective_date,
                    )
                    .join(
                        DocumentWorkspace,
                        and_(
                            DocumentWorkspace.workspace_id == DocumentEntity.workspace_id,
                            DocumentWorkspace.document_id == DocumentEntity.document_id,
                            DocumentWorkspace.deleted_at.is_(None),
                        ),
                    )
                    .join(
                        Document,
                        and_(
                            Document.id == DocumentEntity.document_id,
                            Document.deleted_at.is_(None),
                        ),
                    )
                    .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
                    .where(
                        DocumentEntity.workspace_id.in_(scoped_ws_ids),
                        DocumentEntity.entity_id.in_(entity_ids),
                        DocumentEntity.role.in_(allowed_roles),
                    )
                )
            ).all()
            entity_seed_pairs: set[tuple[UUID, UUID]] = set()
            for ws_id, doc_id, role, eff_date in link_rows:
                if _is_future_effective_date(eff_date, as_of_date):
                    continue
                pair = (ws_id, doc_id)
                entity_seed_pairs.add(pair)
                roles_by_pair.setdefault(pair, [])
                if role not in roles_by_pair[pair]:
                    roles_by_pair[pair].append(role)
            if document_id is not None:
                seed_pairs &= entity_seed_pairs
            else:
                seed_pairs = entity_seed_pairs

    if not seed_pairs:
        return RelatedDocumentsResult(
            status="no_qualifying_evidence",
            max_hops=max_hops,
            relation_types=normalized_relations,
            as_of=as_of_iso,
            seed_document_id=document_id,
            entity_query=entity_query_clean,
            matched_entities=matched_entities,
        )

    # Build bounded recursive CTE over workspace-scoped active edges.
    seed_filter = or_(
        *[
            and_(
                DocumentWorkspace.workspace_id == ws_id,
                DocumentWorkspace.document_id == doc_id,
            )
            for ws_id, doc_id in seed_pairs
        ]
    )

    seed_select = (
        select(
            DocumentWorkspace.workspace_id.label("workspace_id"),
            DocumentWorkspace.document_id.label("start_doc_id"),
            DocumentWorkspace.document_id.label("curr_doc_id"),
            literal(0).label("hop"),
            (literal("|") + cast(DocumentWorkspace.document_id, String) + literal("|")).label(
                "visited_path"
            ),
            literal("").label("edge_chain"),
        )
        .join(Document, Document.id == DocumentWorkspace.document_id)
        .where(
            seed_filter,
            DocumentWorkspace.deleted_at.is_(None),
            Document.deleted_at.is_(None),
        )
    )

    walk = seed_select.cte(name="relation_walk", recursive=True)

    rel_filter = (
        DocumentRelation.relation_type.in_(normalized_relations)
        if normalized_relations
        else literal(True)
    )
    as_of_clause = _as_of_sql_filter(as_of_iso)

    # Outbound step: curr_doc_id == source_document_id -> target_document_id
    outbound_step = (
        select(
            walk.c.workspace_id,
            walk.c.start_doc_id,
            DocumentRelation.target_document_id.label("curr_doc_id"),
            (walk.c.hop + 1).label("hop"),
            (
                walk.c.visited_path
                + cast(DocumentRelation.target_document_id, String)
                + literal("|")
            ).label("visited_path"),
            (
                walk.c.edge_chain
                + literal(",")
                + cast(DocumentRelation.id, String)
                + literal(":outbound")
            ).label("edge_chain"),
        )
        .join(
            DocumentRelation,
            and_(
                DocumentRelation.workspace_id == walk.c.workspace_id,
                DocumentRelation.source_document_id == walk.c.curr_doc_id,
                rel_filter,
            ),
        )
        .join(
            DocumentWorkspace,
            and_(
                DocumentWorkspace.workspace_id == DocumentRelation.workspace_id,
                DocumentWorkspace.document_id == DocumentRelation.target_document_id,
                DocumentWorkspace.deleted_at.is_(None),
            ),
        )
        .join(
            Document,
            and_(
                Document.id == DocumentRelation.target_document_id,
                Document.deleted_at.is_(None),
            ),
        )
        .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
        .where(
            walk.c.hop < max_hops,
            ~walk.c.visited_path.contains(
                literal("|") + cast(DocumentRelation.target_document_id, String) + literal("|")
            ),
            as_of_clause,
        )
    )

    # Inbound step: curr_doc_id == target_document_id <- source_document_id
    inbound_step = (
        select(
            walk.c.workspace_id,
            walk.c.start_doc_id,
            DocumentRelation.source_document_id.label("curr_doc_id"),
            (walk.c.hop + 1).label("hop"),
            (
                walk.c.visited_path
                + cast(DocumentRelation.source_document_id, String)
                + literal("|")
            ).label("visited_path"),
            (
                walk.c.edge_chain
                + literal(",")
                + cast(DocumentRelation.id, String)
                + literal(":inbound")
            ).label("edge_chain"),
        )
        .join(
            DocumentRelation,
            and_(
                DocumentRelation.workspace_id == walk.c.workspace_id,
                DocumentRelation.target_document_id == walk.c.curr_doc_id,
                rel_filter,
            ),
        )
        .join(
            DocumentWorkspace,
            and_(
                DocumentWorkspace.workspace_id == DocumentRelation.workspace_id,
                DocumentWorkspace.document_id == DocumentRelation.source_document_id,
                DocumentWorkspace.deleted_at.is_(None),
            ),
        )
        .join(
            Document,
            and_(
                Document.id == DocumentRelation.source_document_id,
                Document.deleted_at.is_(None),
            ),
        )
        .outerjoin(DocumentProfile, DocumentProfile.document_id == Document.id)
        .where(
            walk.c.hop < max_hops,
            ~walk.c.visited_path.contains(
                literal("|") + cast(DocumentRelation.source_document_id, String) + literal("|")
            ),
            as_of_clause,
        )
    )

    walk = walk.union_all(outbound_step, inbound_step)

    raw_paths = (
        await session.execute(
            select(
                walk.c.workspace_id,
                walk.c.start_doc_id,
                walk.c.curr_doc_id,
                walk.c.hop,
                walk.c.edge_chain,
            )
            .where(walk.c.hop > 0)
            .order_by(walk.c.hop.asc(), walk.c.curr_doc_id.asc())
            .limit(clamped_limit * 4)
        )
    ).all()

    edge_ids: set[UUID] = set()
    parsed_raw_paths: list[
        tuple[UUID, UUID, UUID, int, list[tuple[UUID, Literal["outbound", "inbound"]]]]
    ] = []
    seen_path_sigs: set[tuple[UUID, tuple[tuple[UUID, str], ...]]] = set()

    for ws_id, start_id, end_id, hop, edge_chain in raw_paths:
        steps_parsed: list[tuple[UUID, Literal["outbound", "inbound"]]] = []
        for token in (edge_chain or "").split(","):
            if not token:
                continue
            raw_eid, direction_str = token.split(":", 1)
            eid = UUID(raw_eid)
            direction: Literal["outbound", "inbound"] = (
                "outbound" if direction_str == "outbound" else "inbound"
            )
            steps_parsed.append((eid, direction))
            edge_ids.add(eid)
        sig = (ws_id, tuple(steps_parsed))
        if sig in seen_path_sigs:
            continue
        seen_path_sigs.add(sig)
        parsed_raw_paths.append((ws_id, start_id, end_id, int(hop), steps_parsed))
        if len(parsed_raw_paths) >= clamped_limit:
            break

    edges_by_id: dict[UUID, DocumentRelation] = {}
    if edge_ids:
        edge_rows = (
            await session.scalars(select(DocumentRelation).where(DocumentRelation.id.in_(edge_ids)))
        ).all()
        edges_by_id = {row.id: row for row in edge_rows}

    all_doc_pairs: set[tuple[UUID, UUID]] = set(seed_pairs)
    min_hop_by_pair: dict[tuple[UUID, UUID], int] = {pair: 0 for pair in seed_pairs}

    for ws_id, start_id, end_id, hop, steps_parsed in parsed_raw_paths:
        all_doc_pairs.add((ws_id, start_id))
        all_doc_pairs.add((ws_id, end_id))
        end_key = (ws_id, end_id)
        if end_key not in min_hop_by_pair or hop < min_hop_by_pair[end_key]:
            min_hop_by_pair[end_key] = hop
        for eid, _ in steps_parsed:
            edge = edges_by_id.get(eid)
            if edge is not None:
                all_doc_pairs.add((ws_id, edge.source_document_id))
                all_doc_pairs.add((ws_id, edge.target_document_id))

    metadata_by_pair = await _load_doc_metadata(
        session,
        pairs=all_doc_pairs,
        roles_by_pair=roles_by_pair,
        hop_by_pair=min_hop_by_pair,
    )

    traversal_paths: list[TraversalPath] = []
    for ws_id, start_id, end_id, hop, steps_parsed in parsed_raw_paths:
        steps: list[TraversalStep] = []
        valid = True
        for eid, direction in steps_parsed:
            edge = edges_by_id.get(eid)
            if edge is None:
                valid = False
                break
            src_info = metadata_by_pair.get((ws_id, edge.source_document_id))
            tgt_info = metadata_by_pair.get((ws_id, edge.target_document_id))
            steps.append(
                TraversalStep(
                    edge_id=edge.id,
                    source_document_id=edge.source_document_id,
                    source_label=_doc_label(src_info, edge.source_document_id),
                    target_document_id=edge.target_document_id,
                    target_label=_doc_label(tgt_info, edge.target_document_id),
                    relation_type=edge.relation_type,
                    direction=direction,
                    confidence=edge.confidence,
                    evidence_note=edge.evidence_note,
                )
            )
        if valid and steps:
            traversal_paths.append(
                TraversalPath(
                    workspace_id=ws_id,
                    hops=hop,
                    start_document_id=start_id,
                    end_document_id=end_id,
                    steps=steps,
                )
            )

    seed_docs = sorted(
        (metadata_by_pair[pair] for pair in seed_pairs if pair in metadata_by_pair),
        key=lambda d: (d.filename.lower(), str(d.document_id)),
    )

    related_docs = sorted(
        (
            info
            for pair, info in metadata_by_pair.items()
            if pair not in seed_pairs and min_hop_by_pair.get(pair, 0) > 0
        ),
        key=lambda d: (d.hop, d.filename.lower(), str(d.document_id)),
    )[:clamped_limit]

    # When seeded by document_id alone, 0 traversed paths means no qualifying
    # related documents were found. When seeded by entity, entity-linked seed
    # documents themselves are valid grounded hits even if 0 cross-doc edges exist.
    has_evidence = bool(traversal_paths) or (entity_query_clean is not None and bool(seed_docs))
    status: Literal["found", "no_qualifying_evidence"] = (
        "found" if has_evidence else "no_qualifying_evidence"
    )

    return RelatedDocumentsResult(
        status=status,
        max_hops=max_hops,
        relation_types=normalized_relations,
        as_of=as_of_iso,
        seed_document_id=document_id,
        entity_query=entity_query_clean,
        matched_entities=matched_entities,
        seed_documents=seed_docs,
        related_documents=related_docs,
        paths=traversal_paths,
    )
