"""Detection and persistence of version suggestions for one document."""

import logging
import math
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import bindparam, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.chat import ChatProvider
from app.agents.model_settings import AgentModelConfig, load_agent_model_config
from app.db.models import (
    VERSION_RELATION_SUPERSEDES,
    VERSION_SUGGESTION_CONFIRMED,
    VERSION_SUGGESTION_DISMISSED,
    VERSION_SUGGESTION_PENDING,
    Document,
    DocumentProfile,
    DocumentRelation,
    DocumentVersionMember,
    DocumentVersionSuggestion,
    DocumentWorkspace,
)
from app.documents.version_judge import (
    DocumentTextEvidence,
    JudgeCandidate,
    compute_text_overlap,
    judge_version_candidates,
    load_document_text_evidence,
)
from app.documents.version_scoring import (
    _MAX_SUGGESTIONS_PER_DOC,
    _SUGGESTION_THRESHOLD,
    _ordered_pair,
    _pick_newer_document,
    _score_candidate_pair,
)
from app.documents.version_types import _CandidateDoc, _PairRelationSignal

logger = logging.getLogger(__name__)

_MAX_JUDGE_CANDIDATES = 5
_JUDGE_RECALL_HEURISTIC_FLOOR = 0.30
_JUDGE_RECALL_TOP_K_EMBEDDINGS = 3
_JUDGE_RECALL_EMBEDDING_FLOOR = 0.78
_JUDGE_RECALL_OVERLAP_FLOOR = 0.25
_MAX_DIRECT_OVERLAP_DOCS = 20

_VERSION_RELATION_TYPES = ("SUPERSEDES", "AMENDS", "RENEWS")
_VERSION_RELATION_PRIORITY: dict[str, int] = {
    "SUPERSEDES": 3,
    "AMENDS": 2,
    "RENEWS": 1,
}

_DOC_EMBEDDING_SIMILARITY_SQL = text(
    """
    WITH doc_centroids AS (
        SELECT
            ce.document_id,
            ce.embedding_profile,
            AVG(ce.embedding) AS centroid
        FROM chunk_embeddings ce
        JOIN documents d ON d.id = ce.document_id
        WHERE ce.document_id IN :doc_ids
          AND ce.status = 'indexed'
          AND ce.embedding IS NOT NULL
          AND d.deleted_at IS NULL
          AND d.active_processing_run_id = ce.processing_run_id
        GROUP BY ce.document_id, ce.embedding_profile
    )
    SELECT
        other.document_id,
        MAX(1.0 - (target.centroid <=> other.centroid)) AS similarity
    FROM doc_centroids target
    JOIN doc_centroids other
      ON target.embedding_profile = other.embedding_profile
     AND other.document_id <> target.document_id
    WHERE target.document_id = :target_id
    GROUP BY other.document_id
    """
).bindparams(bindparam("doc_ids", expanding=True))

_RankedMatch = tuple[float, _CandidateDoc, list[str], str, _PairRelationSignal | None]


def _is_higher_priority_relation(
    candidate: _PairRelationSignal,
    current: _PairRelationSignal | None,
) -> bool:
    if current is None:
        return True
    cand_rank = (_VERSION_RELATION_PRIORITY.get(candidate.relation_type, 0), candidate.confidence)
    curr_rank = (_VERSION_RELATION_PRIORITY.get(current.relation_type, 0), current.confidence)
    return cand_rank > curr_rank


def _effective_relation_for_target(
    signal: _PairRelationSignal | None,
    *,
    target_id: UUID,
    other_id: UUID,
) -> _PairRelationSignal | None:
    if signal is None:
        return None
    if {signal.source_document_id, signal.target_document_id} == {target_id, other_id}:
        return signal
    if signal.source_document_id == target_id:
        return _PairRelationSignal(
            relation_type=signal.relation_type,
            source_document_id=target_id,
            target_document_id=other_id,
            confidence=signal.confidence,
        )
    if signal.target_document_id == target_id:
        return _PairRelationSignal(
            relation_type=signal.relation_type,
            source_document_id=other_id,
            target_document_id=target_id,
            confidence=signal.confidence,
        )
    return None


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


async def _load_version_relations(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
) -> dict[tuple[UUID, UUID], _PairRelationSignal]:
    rows = (
        await session.scalars(
            select(DocumentRelation).where(
                DocumentRelation.workspace_id == workspace_id,
                DocumentRelation.relation_type.in_(_VERSION_RELATION_TYPES),
                or_(
                    DocumentRelation.source_document_id == document_id,
                    DocumentRelation.target_document_id == document_id,
                ),
            )
        )
    ).all()

    relations_by_pair: dict[tuple[UUID, UUID], _PairRelationSignal] = {}
    for row in rows:
        pair = _ordered_pair(row.source_document_id, row.target_document_id)
        candidate = _PairRelationSignal(
            relation_type=row.relation_type,
            source_document_id=row.source_document_id,
            target_document_id=row.target_document_id,
            confidence=float(row.confidence),
        )
        if _is_higher_priority_relation(candidate, relations_by_pair.get(pair)):
            relations_by_pair[pair] = candidate
    return relations_by_pair


async def _load_document_embedding_similarities(
    session: AsyncSession,
    *,
    document_id: UUID,
    candidate_ids: Sequence[UUID],
) -> dict[UUID, float]:
    if not candidate_ids:
        return {}
    bind = session.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name != "postgresql":
        return {}

    doc_ids = list(dict.fromkeys([document_id, *candidate_ids]))
    try:
        async with session.begin_nested():
            rows = (
                await session.execute(
                    _DOC_EMBEDDING_SIMILARITY_SQL,
                    {"doc_ids": doc_ids, "target_id": document_id},
                )
            ).all()
    except SQLAlchemyError:
        logger.warning(
            "Failed to compute document-level embedding similarities for document_id=%s",
            document_id,
            exc_info=True,
        )
        return {}

    similarities: dict[UUID, float] = {}
    for other_doc_id, raw_similarity in rows:
        if raw_similarity is None:
            continue
        try:
            sim = float(raw_similarity)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(sim):
            continue
        similarities[other_doc_id] = max(0.0, min(1.0, sim))
    return similarities


async def _document_group_memberships(
    session: AsyncSession, *, workspace_id: UUID
) -> tuple[dict[UUID, UUID], dict[UUID, UUID]]:
    members = (
        await session.execute(
            select(
                DocumentVersionMember.document_id,
                DocumentVersionMember.group_id,
                DocumentVersionMember.is_latest,
                DocumentVersionMember.version_rank,
            ).where(DocumentVersionMember.workspace_id == workspace_id)
        )
    ).all()
    doc_to_group: dict[UUID, UUID] = {}
    best_latest: dict[UUID, tuple[tuple[bool, int, str], UUID]] = {}
    for doc_id, group_id, is_latest, version_rank in members:
        doc_to_group[doc_id] = group_id
        rank_key = (bool(is_latest), int(version_rank), str(doc_id))
        current = best_latest.get(group_id)
        if current is None or rank_key > current[0]:
            best_latest[group_id] = (rank_key, doc_id)
    group_latest_doc_id = {group_id: doc_id for group_id, (_, doc_id) in best_latest.items()}
    return doc_to_group, group_latest_doc_id


async def _existing_suggestion_pairs(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    group_member_ids: Sequence[UUID] = (),
) -> tuple[
    dict[tuple[UUID, UUID], DocumentVersionSuggestion],
    list[DocumentVersionSuggestion],
]:
    tracked_ids = list({document_id, *group_member_ids})
    existing_rows = list(
        (
            await session.scalars(
                select(DocumentVersionSuggestion).where(
                    DocumentVersionSuggestion.workspace_id == workspace_id,
                    or_(
                        DocumentVersionSuggestion.document_a_id.in_(tracked_ids),
                        DocumentVersionSuggestion.document_b_id.in_(tracked_ids),
                    ),
                )
            )
        ).all()
    )
    direct = {
        (row.document_a_id, row.document_b_id): row
        for row in existing_rows
        if row.document_a_id == document_id or row.document_b_id == document_id
    }
    return direct, existing_rows


def _resolved_group_ids(
    *,
    document_id: UUID,
    doc_to_group: dict[UUID, UUID],
    existing_by_pair: dict[tuple[UUID, UUID], DocumentVersionSuggestion],
) -> set[UUID]:
    resolved_groups: set[UUID] = set()
    for (doc_a, doc_b), suggestion in existing_by_pair.items():
        if suggestion.status not in (
            VERSION_SUGGESTION_DISMISSED,
            VERSION_SUGGESTION_CONFIRMED,
        ):
            continue
        other_id = doc_b if doc_a == document_id else doc_a
        other_group = doc_to_group.get(other_id)
        if other_group is not None:
            resolved_groups.add(other_group)
    return resolved_groups


def _rank_candidate_matches(
    target: _CandidateDoc,
    others: list[_CandidateDoc],
    *,
    document_id: UUID,
    target_group: UUID | None,
    doc_to_group: dict[UUID, UUID],
    group_latest_doc_id: dict[UUID, UUID],
    existing_by_pair: dict[tuple[UUID, UUID], DocumentVersionSuggestion],
    relations_by_pair: dict[tuple[UUID, UUID], _PairRelationSignal],
    similarities: dict[UUID, float],
    group_existing_rows: Sequence[DocumentVersionSuggestion] = (),
) -> list[_RankedMatch]:
    others_by_id = {candidate.document_id: candidate for candidate in others}
    resolved_groups = _resolved_group_ids(
        document_id=document_id,
        doc_to_group=doc_to_group,
        existing_by_pair=existing_by_pair,
    )

    # When re-detecting a grouped document, suppress candidates already covered
    # by a pending/confirmed/dismissed suggestion on another member of the same
    # group (for example the group's latest version).
    covered_other_docs: set[UUID] = set()
    covered_other_groups: set[UUID] = set()
    if target_group is not None:
        for row in group_existing_rows:
            if row.document_a_id == document_id or row.document_b_id == document_id:
                continue
            other_side = (
                row.document_b_id
                if doc_to_group.get(row.document_a_id) == target_group
                else row.document_a_id
            )
            if doc_to_group.get(other_side) == target_group:
                continue
            covered_other_docs.add(other_side)
            other_side_group = doc_to_group.get(other_side)
            if other_side_group is not None:
                covered_other_groups.add(other_side_group)

    collapsed: list[_RankedMatch] = []
    group_matches: dict[UUID, list[_RankedMatch]] = defaultdict(list)

    for other in others:
        other_group = doc_to_group.get(other.document_id)
        if target_group is not None and other_group == target_group:
            continue
        if other_group is not None and (
            other_group in resolved_groups or other_group in covered_other_groups
        ):
            continue
        if other_group is None and other.document_id in covered_other_docs:
            continue

        pair = _ordered_pair(document_id, other.document_id)
        existing = existing_by_pair.get(pair)
        if (
            other_group is None
            and existing is not None
            and existing.status
            in (
                VERSION_SUGGESTION_DISMISSED,
                VERSION_SUGGESTION_CONFIRMED,
            )
        ):
            continue

        relation_signal = relations_by_pair.get(pair)
        content_similarity = similarities.get(other.document_id)
        confidence, reasons, relation = _score_candidate_pair(
            target,
            other,
            relation_signal=relation_signal,
            content_similarity=content_similarity,
        )
        if confidence < _SUGGESTION_THRESHOLD:
            continue

        entry: _RankedMatch = (confidence, other, reasons, relation, relation_signal)
        if other_group is None:
            collapsed.append(entry)
        else:
            group_matches[other_group].append(entry)

    for group_id, entries in group_matches.items():
        latest_doc_id = group_latest_doc_id.get(group_id)
        entries.sort(
            key=lambda item: (
                -item[0],
                item[1].document_id != latest_doc_id,
                str(item[1].document_id),
            )
        )
        best_confidence, best_member, best_reasons, best_relation, _ = entries[0]
        latest_candidate = (
            others_by_id.get(latest_doc_id) if latest_doc_id is not None else None
        ) or best_member

        direct_relation = relations_by_pair.get(
            _ordered_pair(document_id, latest_candidate.document_id)
        )
        best_relation_signal = direct_relation
        if best_relation_signal is None:
            for _, _, _, _, candidate_signal in entries:
                if candidate_signal is not None and _is_higher_priority_relation(
                    candidate_signal, best_relation_signal
                ):
                    best_relation_signal = candidate_signal
        effective_signal = _effective_relation_for_target(
            best_relation_signal,
            target_id=document_id,
            other_id=latest_candidate.document_id,
        )
        # Prefer the relation kind computed against the emitted latest_candidate
        # when it qualified, unless an explicit version relation overrides it.
        latest_entry = next(
            (entry for entry in entries if entry[1].document_id == latest_candidate.document_id),
            None,
        )
        emitted_relation = (
            VERSION_RELATION_SUPERSEDES
            if effective_signal is not None
            else (latest_entry[3] if latest_entry is not None else best_relation)
        )
        collapsed.append(
            (best_confidence, latest_candidate, best_reasons, emitted_relation, effective_signal)
        )

    collapsed.sort(key=lambda item: (-item[0], str(item[1].document_id)))
    return collapsed[:_MAX_SUGGESTIONS_PER_DOC]


async def _shortlist_judge_candidates(
    session: AsyncSession,
    *,
    target: _CandidateDoc,
    others: list[_CandidateDoc],
    document_id: UUID,
    target_group: UUID | None,
    doc_to_group: dict[UUID, UUID],
    group_latest_doc_id: dict[UUID, UUID],
    existing_by_pair: dict[tuple[UUID, UUID], DocumentVersionSuggestion],
    relations_by_pair: dict[tuple[UUID, UUID], _PairRelationSignal],
    similarities: dict[UUID, float],
    group_existing_rows: Sequence[DocumentVersionSuggestion] = (),
) -> tuple[list[JudgeCandidate], dict[UUID, DocumentTextEvidence]]:
    """Stage 1 model-agnostic candidate recall for the batched LLM judge.

    Collects up to ``_MAX_JUDGE_CANDIDATES`` eligible candidates (at most 1 per
    existing version group, targeting its latest member) that match ANY of:
    explicit relation, loose heuristic score (>= 0.30), top-K embedding
    similarity (>= 0.78), or chunk/shingle text overlap (>= 0.25).
    """
    others_by_id = {candidate.document_id: candidate for candidate in others}
    resolved_groups = _resolved_group_ids(
        document_id=document_id,
        doc_to_group=doc_to_group,
        existing_by_pair=existing_by_pair,
    )
    covered_other_docs: set[UUID] = set()
    covered_other_groups: set[UUID] = set()
    if target_group is not None:
        for row in group_existing_rows:
            if row.document_a_id == document_id or row.document_b_id == document_id:
                continue
            other_side = (
                row.document_b_id
                if doc_to_group.get(row.document_a_id) == target_group
                else row.document_a_id
            )
            if doc_to_group.get(other_side) == target_group:
                continue
            covered_other_docs.add(other_side)
            other_side_group = doc_to_group.get(other_side)
            if other_side_group is not None:
                covered_other_groups.add(other_side_group)

    eligible: list[_CandidateDoc] = []
    for other in others:
        other_group = doc_to_group.get(other.document_id)
        if target_group is not None and other_group == target_group:
            continue
        if other_group is not None and (
            other_group in resolved_groups or other_group in covered_other_groups
        ):
            continue
        if other_group is None and other.document_id in covered_other_docs:
            continue
        pair = _ordered_pair(document_id, other.document_id)
        existing = existing_by_pair.get(pair)
        if (
            other_group is None
            and existing is not None
            and existing.status
            in (
                VERSION_SUGGESTION_DISMISSED,
                VERSION_SUGGESTION_CONFIRMED,
            )
        ):
            continue
        eligible.append(other)

    if not eligible:
        return [], {}

    # Top-K nearest embedding neighbors (model-agnostic recall regardless of category/filename).
    eligible_ids = {c.document_id for c in eligible}
    top_embedding_ids = {
        doc_id
        for doc_id, sim in sorted(
            ((d, s) for d, s in similarities.items() if d in eligible_ids),
            key=lambda item: (-item[1], str(item[0])),
        )[:_JUDGE_RECALL_TOP_K_EMBEDDINGS]
        if sim >= _JUDGE_RECALL_EMBEDDING_FLOOR
    }

    # For small workspaces (or when embeddings are absent), load text evidence
    # upfront so renamed documents with shared paragraphs are recalled directly.
    preloaded_evidence: dict[UUID, DocumentTextEvidence] = {}
    if len(eligible) <= _MAX_DIRECT_OVERLAP_DOCS:
        preloaded_evidence = await load_document_text_evidence(
            session, document_ids=[document_id, *(c.document_id for c in eligible)]
        )
    target_evidence = preloaded_evidence.get(document_id)

    recalled_standalone: list[tuple[float, JudgeCandidate]] = []
    recalled_by_group: dict[UUID, list[tuple[float, JudgeCandidate]]] = defaultdict(list)

    for other in eligible:
        pair = _ordered_pair(document_id, other.document_id)
        rel_signal = relations_by_pair.get(pair)
        sim = similarities.get(other.document_id)
        overlap: float | None = None
        if target_evidence is not None and other.document_id in preloaded_evidence:
            overlap = compute_text_overlap(target_evidence, preloaded_evidence[other.document_id])

        h_score, h_reasons, _ = _score_candidate_pair(
            target,
            other,
            relation_signal=rel_signal,
            content_similarity=sim,
        )
        passes_recall = (
            rel_signal is not None
            or h_score >= _JUDGE_RECALL_HEURISTIC_FLOOR
            or other.document_id in top_embedding_ids
            or (overlap is not None and overlap >= _JUDGE_RECALL_OVERLAP_FLOOR)
        )
        if not passes_recall:
            continue

        priority = max(
            h_score,
            0.95 if rel_signal is not None else 0.0,
            sim if sim is not None else 0.0,
            overlap if overlap is not None else 0.0,
        )
        jc = JudgeCandidate(
            candidate=other,
            heuristic_score=h_score,
            heuristic_reasons=h_reasons,
            embedding_similarity=sim,
            text_overlap=overlap,
            relation_signal=rel_signal,
        )
        other_group = doc_to_group.get(other.document_id)
        if other_group is None:
            recalled_standalone.append((priority, jc))
        else:
            recalled_by_group[other_group].append((priority, jc))

    # Collapse recalled group entries to at most 1 candidate (the group's latest member).
    shortlist_scored: list[tuple[float, JudgeCandidate]] = list(recalled_standalone)
    for group_id, entries in recalled_by_group.items():
        latest_doc_id = group_latest_doc_id.get(group_id)
        entries.sort(
            key=lambda item: (
                -item[0],
                item[1].candidate.document_id != latest_doc_id,
                str(item[1].candidate.document_id),
            )
        )
        best_priority, best_jc = entries[0]
        latest_candidate = (
            others_by_id.get(latest_doc_id) if latest_doc_id is not None else None
        ) or best_jc.candidate

        direct_rel = relations_by_pair.get(_ordered_pair(document_id, latest_candidate.document_id))
        best_rel = direct_rel
        if best_rel is None:
            for _, entry_jc in entries:
                if entry_jc.relation_signal is not None and _is_higher_priority_relation(
                    entry_jc.relation_signal, best_rel
                ):
                    best_rel = entry_jc.relation_signal
        effective_rel = _effective_relation_for_target(
            best_rel,
            target_id=document_id,
            other_id=latest_candidate.document_id,
        )

        latest_sim = similarities.get(latest_candidate.document_id)
        if latest_sim is None:
            latest_sim = best_jc.embedding_similarity
        latest_overlap: float | None = best_jc.text_overlap
        if target_evidence is not None and latest_candidate.document_id in preloaded_evidence:
            latest_overlap = compute_text_overlap(
                target_evidence, preloaded_evidence[latest_candidate.document_id]
            )

        shortlist_scored.append(
            (
                best_priority,
                JudgeCandidate(
                    candidate=latest_candidate,
                    heuristic_score=best_jc.heuristic_score,
                    heuristic_reasons=best_jc.heuristic_reasons,
                    embedding_similarity=latest_sim,
                    text_overlap=latest_overlap,
                    relation_signal=effective_rel,
                ),
            )
        )

    shortlist_scored.sort(key=lambda item: (-item[0], str(item[1].candidate.document_id)))
    shortlist = [jc for _, jc in shortlist_scored[:_MAX_JUDGE_CANDIDATES]]
    if not shortlist:
        return [], preloaded_evidence

    # Ensure we have opening excerpts & chunk overlaps for the shortlisted docs.
    missing_ids = [
        doc_id
        for doc_id in [document_id, *(jc.candidate.document_id for jc in shortlist)]
        if doc_id not in preloaded_evidence
    ]
    if missing_ids:
        loaded = await load_document_text_evidence(session, document_ids=missing_ids)
        preloaded_evidence.update(loaded)

    target_ev = preloaded_evidence.get(document_id)
    enriched_shortlist: list[JudgeCandidate] = []
    for jc in shortlist:
        overlap = jc.text_overlap
        if overlap is None and target_ev is not None:
            cand_ev = preloaded_evidence.get(jc.candidate.document_id)
            if cand_ev is not None:
                overlap = compute_text_overlap(target_ev, cand_ev)
        enriched_shortlist.append(
            JudgeCandidate(
                candidate=jc.candidate,
                heuristic_score=jc.heuristic_score,
                heuristic_reasons=jc.heuristic_reasons,
                embedding_similarity=jc.embedding_similarity,
                text_overlap=overlap,
                relation_signal=jc.relation_signal,
            )
        )
    return enriched_shortlist, preloaded_evidence


async def _persist_suggestions(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    document_id: UUID,
    target: _CandidateDoc,
    top_matches: list[_RankedMatch],
    existing_by_pair: dict[tuple[UUID, UUID], DocumentVersionSuggestion],
    relations_by_pair: dict[tuple[UUID, UUID], _PairRelationSignal],
    doc_to_group: dict[UUID, UUID],
    newer_overrides: dict[UUID, UUID] | None = None,
) -> list[DocumentVersionSuggestion]:
    now = datetime.now(UTC)
    kept_pairs = {
        _ordered_pair(document_id, other.document_id) for _, other, _, _, _ in top_matches
    }
    collapsed_groups = {
        doc_to_group[other.document_id]
        for _, other, _, _, _ in top_matches
        if other.document_id in doc_to_group
    }
    resolved_groups = _resolved_group_ids(
        document_id=document_id,
        doc_to_group=doc_to_group,
        existing_by_pair=existing_by_pair,
    )
    stale_groups = collapsed_groups | resolved_groups
    for pair, stale_suggestion in existing_by_pair.items():
        if stale_suggestion.status != VERSION_SUGGESTION_PENDING or pair in kept_pairs:
            continue
        other_id = pair[1] if pair[0] == document_id else pair[0]
        if doc_to_group.get(other_id) in stale_groups:
            await session.delete(stale_suggestion)

    persisted: list[DocumentVersionSuggestion] = []
    for confidence, other, reasons, relation, relation_signal in top_matches:
        pair_a, pair_b = _ordered_pair(document_id, other.document_id)
        effective_signal = relation_signal or relations_by_pair.get((pair_a, pair_b))
        override_newer = (
            newer_overrides.get(other.document_id) if newer_overrides is not None else None
        )
        if override_newer in (target.document_id, other.document_id):
            newer_id = override_newer
        else:
            newer_id = _pick_newer_document(target, other, relation_signal=effective_signal)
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
    content_similarities: dict[UUID, float] | None = None,
    use_llm_judge: bool = True,
    provider_factory: Callable[[AgentModelConfig, str], ChatProvider] | None = None,
    commit: bool = True,
) -> list[DocumentVersionSuggestion]:
    target, others = await _load_candidate_documents(
        session, workspace_id=workspace_id, document_id=document_id
    )
    if target is None or not others:
        return []

    doc_to_group, group_latest_doc_id = await _document_group_memberships(
        session, workspace_id=workspace_id
    )
    target_group = doc_to_group.get(document_id)
    target_group_members = (
        [doc_id for doc_id, gid in doc_to_group.items() if gid == target_group]
        if target_group is not None
        else []
    )
    existing_by_pair, group_existing_rows = await _existing_suggestion_pairs(
        session,
        workspace_id=workspace_id,
        document_id=document_id,
        group_member_ids=target_group_members,
    )
    relations_by_pair = await _load_version_relations(
        session, workspace_id=workspace_id, document_id=document_id
    )
    if content_similarities is None:
        similarities = await _load_document_embedding_similarities(
            session,
            document_id=document_id,
            candidate_ids=[other.document_id for other in others],
        )
    else:
        similarities = content_similarities

    top_matches: list[_RankedMatch] | None = None
    newer_overrides: dict[UUID, UUID] = {}

    if use_llm_judge:
        config = await load_agent_model_config(session)
        if config is not None:
            shortlist, evidence_by_doc = await _shortlist_judge_candidates(
                session,
                target=target,
                others=others,
                document_id=document_id,
                target_group=target_group,
                doc_to_group=doc_to_group,
                group_latest_doc_id=group_latest_doc_id,
                existing_by_pair=existing_by_pair,
                relations_by_pair=relations_by_pair,
                similarities=similarities,
                group_existing_rows=group_existing_rows,
            )
            if not shortlist:
                top_matches = []
            else:
                decisions = await judge_version_candidates(
                    target=target,
                    candidates=shortlist,
                    evidence_by_doc=evidence_by_doc,
                    config=config,
                    provider_factory=provider_factory,
                )
                if decisions is not None:
                    judged: list[_RankedMatch] = []
                    for jc in shortlist:
                        decision = decisions.get(jc.candidate.document_id)
                        if (
                            decision is None
                            or decision.relationship == "unrelated"
                            or decision.confidence < _SUGGESTION_THRESHOLD
                        ):
                            continue
                        reasons = (
                            [decision.reason] if decision.reason else list(jc.heuristic_reasons)
                        )
                        if not reasons:
                            reasons = ["Matched by document version analysis"]
                        if decision.newer_document_id is not None:
                            newer_overrides[jc.candidate.document_id] = decision.newer_document_id
                        judged.append(
                            (
                                decision.confidence,
                                jc.candidate,
                                reasons,
                                decision.relationship,
                                jc.relation_signal,
                            )
                        )
                    judged.sort(key=lambda item: (-item[0], str(item[1].document_id)))
                    top_matches = judged[:_MAX_SUGGESTIONS_PER_DOC]

    if top_matches is None:
        top_matches = _rank_candidate_matches(
            target,
            others,
            document_id=document_id,
            target_group=target_group,
            doc_to_group=doc_to_group,
            group_latest_doc_id=group_latest_doc_id,
            existing_by_pair=existing_by_pair,
            relations_by_pair=relations_by_pair,
            similarities=similarities,
            group_existing_rows=group_existing_rows,
        )

    persisted = await _persist_suggestions(
        session,
        workspace_id=workspace_id,
        document_id=document_id,
        target=target,
        top_matches=top_matches,
        existing_by_pair=existing_by_pair,
        relations_by_pair=relations_by_pair,
        doc_to_group=doc_to_group,
        newer_overrides=newer_overrides or None,
    )

    if commit:
        await session.commit()
    else:
        await session.flush()
    return persisted
