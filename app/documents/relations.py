"""Workspace-scoped entity canonicalization and cross-document relation syncing.

This module bridges document-level extraction (``document_profiles``) into
workspace-scoped relational graph tables (``workspace_entities``,
``document_entities``, and ``document_relations``):

- Entities are canonicalized strictly within each ``workspace_id`` using
  normalized names and alias matching so colliding or variant spellings
  (e.g. ``"Acme Corp."``, ``"ACME Corporation"``, ``"Acme"``) converge onto one
  canonical ``workspace_entities`` row per workspace without leaking across
  workspace boundaries.
- Cross-document edges (``AMENDS``, ``REFERENCES``, ``SUPERSEDES``,
  ``EXHIBITS_OF``, ``RENEWS``) are resolved against other active documents in
  the same workspace by normalized ``document_number`` or high-confidence title
  match, in both forward and reverse upload order.
- Unlinking a document from a workspace removes its workspace-scoped entity and
  relation links and prunes orphaned ``workspace_entities`` rows without
  affecting other workspaces that share the same ``Document``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    DOCUMENT_RELATION_TYPES,
    ENTITY_ROLE_COUNTERPARTY,
    ENTITY_ROLE_MENTIONED,
    ENTITY_ROLE_PRIMARY,
    ENTITY_TYPE_ORG,
    ENTITY_TYPES,
    Document,
    DocumentEntity,
    DocumentProfile,
    DocumentRelation,
    DocumentWorkspace,
    WorkspaceEntity,
)
from app.documents.intelligence import (
    enrich_document,
    normalize_document_number,
    normalize_entity_name,
    normalize_referenced_documents,
)

logger = logging.getLogger(__name__)

MIN_RELATION_CONFIDENCE = 0.70
_MIN_TITLE_MATCH_LEN = 8
_ENTITY_TYPE_SET = frozenset(ENTITY_TYPES)
_RELATION_TYPE_SET = frozenset(DOCUMENT_RELATION_TYPES)


@dataclass(frozen=True)
class SyncResult:
    workspace_id: UUID
    document_id: UUID
    entities_linked: int = 0
    outbound_relations: int = 0
    inbound_relations: int = 0


@dataclass(frozen=True)
class BackfillStats:
    workspace_id: UUID
    documents_processed: int = 0
    entities_linked: int = 0
    relations_created: int = 0


def _normalize_title_key(title: str | None) -> str:
    if not isinstance(title, str):
        return ""
    cleaned = re.sub(r"[^\w\s]", " ", title.lower(), flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


def _merge_aliases(
    *,
    canonical_name: str,
    normalized_name: str,
    existing_aliases: list[str],
    candidate_name: str,
    candidate_aliases: list[str],
    max_aliases: int = 16,
) -> list[str]:
    merged: list[str] = []
    seen = {canonical_name.lower(), normalized_name}
    for raw in (*existing_aliases, candidate_name, *candidate_aliases):
        if not isinstance(raw, str):
            continue
        trimmed = raw.strip()[:120]
        if not trimmed:
            continue
        key = trimmed.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(trimmed)
        if len(merged) >= max_aliases:
            break
    return merged


def _entity_lookup_keys(entry: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    name = entry.get("name")
    normalized = entry.get("normalized")
    if isinstance(normalized, str) and normalized.strip():
        norm = normalized.strip()
        seen.add(norm)
        keys.append(norm)
    elif isinstance(name, str) and name.strip():
        norm = normalize_entity_name(name)
        if norm:
            seen.add(norm)
            keys.append(norm)
    for alias in entry.get("aliases") or []:
        if not isinstance(alias, str):
            continue
        norm_alias = normalize_entity_name(alias)
        if norm_alias and norm_alias not in seen:
            seen.add(norm_alias)
            keys.append(norm_alias)
    return keys


def _index_workspace_entities(
    entities: list[WorkspaceEntity],
) -> tuple[dict[str, WorkspaceEntity], dict[str, WorkspaceEntity]]:
    by_normalized: dict[str, WorkspaceEntity] = {}
    by_alias: dict[str, WorkspaceEntity] = {}
    for entity in entities:
        if entity.normalized_name:
            by_normalized[entity.normalized_name] = entity
        for alias in entity.aliases or []:
            if not isinstance(alias, str):
                continue
            norm_alias = normalize_entity_name(alias)
            if norm_alias and norm_alias not in by_alias:
                by_alias[norm_alias] = entity
    return by_normalized, by_alias


async def _prune_orphaned_workspace_entities(
    session: AsyncSession,
    *,
    workspace_id: UUID,
) -> None:
    referenced_ids = select(DocumentEntity.entity_id).where(
        DocumentEntity.workspace_id == workspace_id
    )
    await session.execute(
        delete(WorkspaceEntity).where(
            WorkspaceEntity.workspace_id == workspace_id,
            WorkspaceEntity.id.not_in(referenced_ids),
        )
    )


async def _sync_entities_for_document(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    profile: DocumentProfile,
) -> int:
    extracted: list[tuple[str, dict[str, Any]]] = []
    for role, bucket in (
        (ENTITY_ROLE_PRIMARY, profile.primary_entities),
        (ENTITY_ROLE_COUNTERPARTY, profile.counterparties),
        (ENTITY_ROLE_MENTIONED, profile.mentioned_entities),
    ):
        if not isinstance(bucket, list):
            continue
        for entry in bucket:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                extracted.append((role, entry))

    existing_entities = list(
        (
            await session.scalars(
                select(WorkspaceEntity).where(WorkspaceEntity.workspace_id == workspace_id)
            )
        ).all()
    )
    by_normalized, by_alias = _index_workspace_entities(existing_entities)

    desired_links: set[tuple[UUID, str]] = set()
    now = datetime.now(UTC)

    for role, entry in extracted:
        name = entry["name"].strip()[:160]
        if not name:
            continue
        normalized = (
            entry["normalized"].strip()[:160]
            if isinstance(entry.get("normalized"), str) and entry["normalized"].strip()
            else normalize_entity_name(name)[:160]
        )
        if not normalized:
            continue
        raw_type = entry.get("type")
        entity_type = (
            raw_type.strip().lower()
            if isinstance(raw_type, str) and raw_type.strip().lower() in _ENTITY_TYPE_SET
            else ENTITY_TYPE_ORG
        )
        candidate_aliases = [
            a.strip() for a in (entry.get("aliases") or []) if isinstance(a, str) and a.strip()
        ]

        matched: WorkspaceEntity | None = None
        for key in _entity_lookup_keys(entry):
            matched = by_normalized.get(key) or by_alias.get(key)
            if matched is not None:
                break

        if matched is None:
            aliases = _merge_aliases(
                canonical_name=name,
                normalized_name=normalized,
                existing_aliases=[],
                candidate_name=name,
                candidate_aliases=candidate_aliases,
            )
            matched = WorkspaceEntity(
                workspace_id=workspace_id,
                entity_type=entity_type,
                canonical_name=name,
                normalized_name=normalized,
                aliases=aliases,
                created_at=now,
                updated_at=now,
            )
            session.add(matched)
            await session.flush()
            by_normalized[matched.normalized_name] = matched
            for alias in matched.aliases:
                norm_alias = normalize_entity_name(alias)
                if norm_alias and norm_alias not in by_alias:
                    by_alias[norm_alias] = matched
        else:
            updated_aliases = _merge_aliases(
                canonical_name=matched.canonical_name,
                normalized_name=matched.normalized_name,
                existing_aliases=list(matched.aliases or []),
                candidate_name=name,
                candidate_aliases=candidate_aliases,
            )
            changed = False
            if updated_aliases != list(matched.aliases or []):
                matched.aliases = updated_aliases
                changed = True
                for alias in updated_aliases:
                    norm_alias = normalize_entity_name(alias)
                    if norm_alias and norm_alias not in by_alias:
                        by_alias[norm_alias] = matched
            if matched.entity_type == ENTITY_TYPE_ORG and entity_type != ENTITY_TYPE_ORG:
                matched.entity_type = entity_type
                changed = True
            if changed:
                matched.updated_at = now

        desired_links.add((matched.id, role))

    await session.execute(
        delete(DocumentEntity).where(
            DocumentEntity.workspace_id == workspace_id,
            DocumentEntity.document_id == document_id,
        )
    )
    for entity_id, role in desired_links:
        session.add(
            DocumentEntity(
                workspace_id=workspace_id,
                document_id=document_id,
                entity_id=entity_id,
                role=role,
                created_at=now,
            )
        )
    await session.flush()
    await _prune_orphaned_workspace_entities(session, workspace_id=workspace_id)
    return len(desired_links)


def _match_reference_target(
    ref: dict[str, Any],
    *,
    by_number: dict[str, UUID],
    by_title: dict[str, UUID],
    source_document_id: UUID,
) -> tuple[UUID, float] | None:
    raw_conf = ref.get("confidence")
    confidence = float(raw_conf) if isinstance(raw_conf, (int, float)) else 0.85
    if confidence < MIN_RELATION_CONFIDENCE:
        return None

    target_number = normalize_document_number(ref.get("target_document_number"))
    if target_number:
        target_id = by_number.get(target_number)
        if target_id is not None and target_id != source_document_id:
            return target_id, min(round(confidence, 3), 0.99)

    target_title = _normalize_title_key(ref.get("target_title"))
    if len(target_title) >= _MIN_TITLE_MATCH_LEN:
        target_id = by_title.get(target_title)
        if target_id is not None and target_id != source_document_id:
            # Title matches are slightly less certain than exact document_number matches.
            return target_id, min(round(confidence, 3), 0.92)

    return None


async def _sync_relations_for_document(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    profile: DocumentProfile,
) -> tuple[int, int]:
    active_rows = (
        await session.execute(
            select(
                DocumentProfile.document_id,
                DocumentProfile.document_number,
                DocumentProfile.title,
                DocumentProfile.referenced_documents,
            )
            .join(
                DocumentWorkspace,
                DocumentWorkspace.document_id == DocumentProfile.document_id,
            )
            .join(Document, Document.id == DocumentProfile.document_id)
            .where(
                DocumentWorkspace.workspace_id == workspace_id,
                DocumentWorkspace.deleted_at.is_(None),
                Document.deleted_at.is_(None),
            )
        )
    ).all()

    by_number: dict[str, UUID] = {}
    by_title: dict[str, UUID] = {}
    for doc_id, doc_number, title, _ in active_rows:
        norm_num = normalize_document_number(doc_number)
        if norm_num and norm_num not in by_number:
            by_number[norm_num] = doc_id
        norm_title = _normalize_title_key(title)
        if len(norm_title) >= _MIN_TITLE_MATCH_LEN and norm_title not in by_title:
            by_title[norm_title] = doc_id

    # 1. Replace outbound edges from this document.
    await session.execute(
        delete(DocumentRelation).where(
            DocumentRelation.workspace_id == workspace_id,
            DocumentRelation.source_document_id == document_id,
        )
    )

    now = datetime.now(UTC)
    outbound_edges: dict[tuple[UUID, str], tuple[float, str | None]] = {}
    refs = normalize_referenced_documents(
        profile.referenced_documents, own_document_number=profile.document_number
    )
    for ref in refs:
        rel_type = ref["relation_type"]
        if rel_type not in _RELATION_TYPE_SET:
            continue
        matched = _match_reference_target(
            ref,
            by_number=by_number,
            by_title=by_title,
            source_document_id=document_id,
        )
        if matched is None:
            continue
        target_id, confidence = matched
        key = (target_id, rel_type)
        prev = outbound_edges.get(key)
        if prev is None or confidence > prev[0]:
            outbound_edges[key] = (confidence, ref.get("evidence_note"))

    for (target_id, rel_type), (confidence, note) in outbound_edges.items():
        session.add(
            DocumentRelation(
                workspace_id=workspace_id,
                source_document_id=document_id,
                target_document_id=target_id,
                relation_type=rel_type,
                confidence=confidence,
                evidence_note=note,
                created_at=now,
            )
        )

    # 2. Reverse-resolve inbound edges from already-uploaded documents that
    #    referenced this document before it existed in the workspace.
    own_number = normalize_document_number(profile.document_number)
    own_title = _normalize_title_key(profile.title)
    inbound_created = 0
    if own_number or len(own_title) >= _MIN_TITLE_MATCH_LEN:
        existing_inbound: set[tuple[UUID, str]] = {
            (row[0], row[1])
            for row in (
                await session.execute(
                    select(
                        DocumentRelation.source_document_id,
                        DocumentRelation.relation_type,
                    ).where(
                        DocumentRelation.workspace_id == workspace_id,
                        DocumentRelation.target_document_id == document_id,
                    )
                )
            ).all()
        }
        single_number = {own_number: document_id} if own_number else {}
        single_title = {own_title: document_id} if len(own_title) >= _MIN_TITLE_MATCH_LEN else {}
        for other_doc_id, other_doc_num, _, other_refs in active_rows:
            if other_doc_id == document_id or not other_refs:
                continue
            normalized_other_refs = normalize_referenced_documents(
                other_refs, own_document_number=other_doc_num
            )
            for ref in normalized_other_refs:
                rel_type = ref["relation_type"]
                if (other_doc_id, rel_type) in existing_inbound:
                    continue
                matched = _match_reference_target(
                    ref,
                    by_number=single_number,
                    by_title=single_title,
                    source_document_id=other_doc_id,
                )
                if matched is None:
                    continue
                _, confidence = matched
                session.add(
                    DocumentRelation(
                        workspace_id=workspace_id,
                        source_document_id=other_doc_id,
                        target_document_id=document_id,
                        relation_type=rel_type,
                        confidence=confidence,
                        evidence_note=ref.get("evidence_note"),
                        created_at=now,
                    )
                )
                existing_inbound.add((other_doc_id, rel_type))
                inbound_created += 1

    await session.flush()
    return len(outbound_edges), inbound_created


async def sync_document_entities_and_relations(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    commit: bool = False,
) -> SyncResult:
    active_link = await session.scalar(
        select(DocumentWorkspace.document_id)
        .join(Document, Document.id == DocumentWorkspace.document_id)
        .where(
            DocumentWorkspace.workspace_id == workspace_id,
            DocumentWorkspace.document_id == document_id,
            DocumentWorkspace.deleted_at.is_(None),
            Document.deleted_at.is_(None),
        )
    )
    if active_link is None:
        return SyncResult(workspace_id=workspace_id, document_id=document_id)

    profile = await session.get(DocumentProfile, document_id)
    if profile is None:
        return SyncResult(workspace_id=workspace_id, document_id=document_id)

    entities_linked = await _sync_entities_for_document(
        session,
        workspace_id=workspace_id,
        document_id=document_id,
        profile=profile,
    )
    outbound, inbound = await _sync_relations_for_document(
        session,
        workspace_id=workspace_id,
        document_id=document_id,
        profile=profile,
    )
    if commit:
        await session.commit()
    return SyncResult(
        workspace_id=workspace_id,
        document_id=document_id,
        entities_linked=entities_linked,
        outbound_relations=outbound,
        inbound_relations=inbound,
    )


async def cleanup_document_relations_on_unlink(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
) -> None:
    """Remove workspace-scoped entity & relation edges when a document is unlinked."""
    await session.execute(
        delete(DocumentEntity).where(
            DocumentEntity.workspace_id == workspace_id,
            DocumentEntity.document_id == document_id,
        )
    )
    await session.execute(
        delete(DocumentRelation).where(
            DocumentRelation.workspace_id == workspace_id,
            or_(
                DocumentRelation.source_document_id == document_id,
                DocumentRelation.target_document_id == document_id,
            ),
        )
    )
    await session.flush()
    await _prune_orphaned_workspace_entities(session, workspace_id=workspace_id)


async def backfill_workspace_relations(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    re_enrich: bool = False,
) -> BackfillStats:
    """Idempotently populate entity and relation rows for all active docs in a workspace."""
    doc_ids = list(
        (
            await session.scalars(
                select(DocumentWorkspace.document_id)
                .join(Document, Document.id == DocumentWorkspace.document_id)
                .where(
                    DocumentWorkspace.workspace_id == workspace_id,
                    DocumentWorkspace.deleted_at.is_(None),
                    Document.deleted_at.is_(None),
                )
                .order_by(DocumentWorkspace.created_at.asc(), DocumentWorkspace.document_id.asc())
            )
        ).all()
    )

    if re_enrich:
        for doc_id in doc_ids:
            await enrich_document(session, document_id=doc_id, commit=False)
        await session.flush()

    entities_total = 0
    relations_total = 0
    for doc_id in doc_ids:
        result = await sync_document_entities_and_relations(
            session,
            workspace_id=workspace_id,
            document_id=doc_id,
            commit=False,
        )
        entities_total += result.entities_linked
        relations_total += result.outbound_relations + result.inbound_relations

    await session.commit()
    return BackfillStats(
        workspace_id=workspace_id,
        documents_processed=len(doc_ids),
        entities_linked=entities_total,
        relations_created=relations_total,
    )
