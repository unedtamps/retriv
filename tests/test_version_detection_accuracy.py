"""Comprehensive accuracy tests for document version detection."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    PROFILE_STATUS_ENRICHED,
    VERSION_RELATION_PERIODIC_SERIES,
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
from app.documents.version_detection import (
    _load_document_embedding_similarities,
    _load_version_relations,
    detect_version_suggestions_for_document,
)
from app.documents.versions import (
    _SUGGESTION_THRESHOLD,
    _CandidateDoc,
    _ordered_pair,
    _pick_newer_document,
    _score_candidate_pair,
    confirm_suggestion,
    dismiss_suggestion,
    link_document_versions,
    load_document_version_detail,
    update_version_group,
)
from tests.conftest import SeededEntities


def _entity(name: str, normalized: str, aliases: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "normalized": normalized,
        "type": "company",
        "aliases": aliases or [],
    }


async def _seed_doc(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    uploader_id: UUID,
    filename: str,
    title: str,
    doc_category: str = "other",
    doc_subtype: str | None = None,
    primary_entities: list[dict[str, Any]] | None = None,
    period_label: str | None = None,
    effective_date: str | None = None,
    document_number: str | None = None,
    version_label: str | None = None,
    created_at: datetime | None = None,
) -> UUID:
    doc_id = uuid4()
    ts = created_at or datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    doc = Document(
        id=doc_id,
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type="application/pdf",
        size_bytes=4096,
        sha256=uuid4().hex + uuid4().hex,
        bucket="raw",
        object_key=f"raw/{doc_id}",
        created_by_user_id=uploader_id,
        created_at=ts,
    )
    link = DocumentWorkspace(
        workspace_id=workspace_id,
        document_id=doc_id,
        filename=filename,
        created_by_user_id=uploader_id,
        created_at=ts,
    )
    profile = DocumentProfile(
        document_id=doc_id,
        status=PROFILE_STATUS_ENRICHED,
        title=title,
        doc_category=doc_category,
        doc_subtype=doc_subtype,
        primary_entities=primary_entities or [],
        counterparties=[],
        period_label=period_label,
        effective_date=effective_date,
        document_number=document_number,
        version_label=version_label,
        search_text=title.lower(),
    )
    session.add_all([doc, link, profile])
    await session.flush()
    return doc_id


async def _add_relation(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    source_document_id: UUID,
    target_document_id: UUID,
    relation_type: str,
    confidence: float = 0.95,
) -> DocumentRelation:
    rel = DocumentRelation(
        workspace_id=workspace_id,
        source_document_id=source_document_id,
        target_document_id=target_document_id,
        relation_type=relation_type,
        confidence=confidence,
    )
    session.add(rel)
    await session.flush()
    return rel


# ---------------------------------------------------------------------------
# Quick Win #1 — Explicit DocumentRelation edges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relation_type", ["AMENDS", "SUPERSEDES", "RENEWS"])
async def test_explicit_relation_detects_pair_despite_different_names_and_entities(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    relation_type: str,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        msa_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Master_Services_Agreement.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            doc_subtype="MSA",
            document_number="MSA-2025-009",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-15",
            created_at=datetime(2025, 1, 15, tzinfo=UTC),
        )
        amendment_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Amendment_1_2026.pdf",
            title="First Omnibus Addendum",
            doc_category="contract_agreement",
            doc_subtype="Amendment",
            document_number="AMD-001",
            primary_entities=[_entity("Acme Holdings LLC", "acme holdings")],
            effective_date="2026-02-01",
            created_at=datetime(2026, 2, 1, tzinfo=UTC),
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=amendment_id,
            target_document_id=msa_id,
            relation_type=relation_type,
            confidence=0.92,
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=amendment_id
        )
        assert len(suggestions) == 1
        suggestion = suggestions[0]
        assert {suggestion.document_a_id, suggestion.document_b_id} == {msa_id, amendment_id}
        assert suggestion.confidence >= _SUGGESTION_THRESHOLD
        assert suggestion.suggested_relation == VERSION_RELATION_SUPERSEDES
        assert suggestion.suggested_newer_document_id == amendment_id
        assert suggestion.status == VERSION_SUGGESTION_PENDING


async def test_explicit_relation_direction_wins_when_detecting_from_older_document(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        # Give the older MSA a later created_at and effective_date to prove the
        # explicit edge dictates suggested_newer_document_id.
        msa_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Master_Services_Agreement.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            document_number="MSA-2025-009",
            created_at=datetime(2026, 6, 1, tzinfo=UTC),
        )
        amendment_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Amendment_1_2026.pdf",
            title="First Amendment",
            doc_category="contract_agreement",
            document_number="AMD-001",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=amendment_id,
            target_document_id=msa_id,
            relation_type="SUPERSEDES",
            confidence=0.98,
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=msa_id
        )
        assert len(suggestions) == 1
        assert suggestions[0].suggested_newer_document_id == amendment_id
        assert suggestions[0].suggested_relation == VERSION_RELATION_SUPERSEDES


async def test_load_version_relations_prefers_supersedes_then_amends_then_renews(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        doc_a = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="a.pdf",
            title="Doc A",
        )
        doc_b = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="b.pdf",
            title="Doc B",
        )
        doc_c = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="c.pdf",
            title="Doc C",
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=doc_b,
            target_document_id=doc_a,
            relation_type="RENEWS",
            confidence=0.99,
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=doc_b,
            target_document_id=doc_a,
            relation_type="AMENDS",
            confidence=0.70,
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=doc_b,
            target_document_id=doc_a,
            relation_type="SUPERSEDES",
            confidence=0.60,
        )
        # Non-version relation should be ignored.
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=doc_c,
            target_document_id=doc_a,
            relation_type="REFERENCES",
            confidence=1.0,
        )
        await session.commit()

        loaded = await _load_version_relations(session, workspace_id=ws_id, document_id=doc_a)
        assert set(loaded) == {_ordered_pair(doc_a, doc_b)}
        signal = loaded[_ordered_pair(doc_a, doc_b)]
        assert signal.relation_type == "SUPERSEDES"
        assert signal.source_document_id == doc_b
        assert signal.target_document_id == doc_a
        assert signal.confidence == pytest.approx(0.60)


# ---------------------------------------------------------------------------
# Quick Win #2 — Collapse duplicate suggestions per existing version group
# ---------------------------------------------------------------------------


async def test_group_collapse_emits_single_suggestion_against_latest_and_respects_dismiss(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        version_ids: list[UUID] = []
        for idx, year in enumerate((2022, 2023, 2024, 2025), start=1):
            doc_id = await _seed_doc(
                session,
                workspace_id=ws_id,
                uploader_id=entities.user.id,
                filename=f"Annual_Security_Policy_v{idx}.pdf",
                title="Annual Security Policy",
                doc_category="policy_sop",
                doc_subtype="Security Policy",
                primary_entities=[_entity("Acme Corp", "acme")],
                document_number="SEC-POL-001",
                version_label=f"v{idx}",
                effective_date=f"{year}-01-01",
                created_at=datetime(year, 1, 1, tzinfo=UTC),
            )
            version_ids.append(doc_id)
        v1, v2, v3, v4 = version_ids
        await session.commit()

        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v2,
            older_document_id=v1,
            relation_kind=VERSION_RELATION_SUPERSEDES,
            actor_user_id=entities.user.id,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v3,
            older_document_id=v2,
            actor_user_id=entities.user.id,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v4,
            older_document_id=v3,
            actor_user_id=entities.user.id,
        )

        v5 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Annual_Security_Policy_v5.pdf",
            title="Annual Security Policy",
            doc_category="policy_sop",
            doc_subtype="Security Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            document_number="SEC-POL-001",
            version_label="v5",
            effective_date="2026-01-01",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=v5
        )
        assert len(suggestions) == 1
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {v4, v5}
        assert suggestions[0].suggested_newer_document_id == v5

        # Dismissing v5 <-> v4 suppresses re-suggesting v5 <-> v3/v2/v1 too.
        dismissed = await dismiss_suggestion(
            session,
            workspace_id=ws_id,
            suggestion_id=suggestions[0].id,
            actor_user_id=entities.user.id,
        )
        assert dismissed.status == VERSION_SUGGESTION_DISMISSED

        after_dismiss = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=v5
        )
        assert after_dismiss == []


async def test_group_collapse_cleans_stale_pending_and_preserves_non_latest_relation(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        v1 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="MSA_Series_v1.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            doc_subtype="MSA",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2023-01-01",
            created_at=datetime(2023, 1, 1, tzinfo=UTC),
        )
        v2 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="MSA_Series_v2.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            doc_subtype="MSA",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2024-01-01",
            created_at=datetime(2024, 1, 1, tzinfo=UTC),
        )
        v3 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="MSA_Series_v3.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            doc_subtype="MSA",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-01",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v2,
            older_document_id=v1,
            relation_kind=VERSION_RELATION_SUPERSEDES,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v3,
            older_document_id=v2,
        )

        # Create a candidate amendment with an explicit AMENDS edge pointing to v2 (non-latest)
        # and an older created_at than v3 so we verify the preserved relation controls direction.
        amendment = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="MSA_Amendment_2026.pdf",
            title="Omnibus Rider",
            doc_category="contract_agreement",
            doc_subtype="Amendment",
            primary_entities=[_entity("Acme Corp", "acme")],
            created_at=datetime(2024, 6, 1, tzinfo=UTC),
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=amendment,
            target_document_id=v2,
            relation_type="AMENDS",
            confidence=0.95,
        )
        stale_a, stale_b = _ordered_pair(amendment, v2)
        session.add(
            DocumentVersionSuggestion(
                workspace_id=ws_id,
                document_a_id=stale_a,
                document_b_id=stale_b,
                suggested_newer_document_id=amendment,
                suggested_relation=VERSION_RELATION_SUPERSEDES,
                confidence=0.80,
                reasons=["Stale match against non-latest member"],
                status=VERSION_SUGGESTION_PENDING,
            )
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=amendment
        )
        assert len(suggestions) == 1
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {v3, amendment}
        assert suggestions[0].suggested_newer_document_id == amendment

        remaining = (
            await session.scalars(
                select(DocumentVersionSuggestion).where(
                    DocumentVersionSuggestion.workspace_id == ws_id,
                    DocumentVersionSuggestion.status == VERSION_SUGGESTION_PENDING,
                )
            )
        ).all()
        assert len(remaining) == 1
        assert {remaining[0].document_a_id, remaining[0].document_b_id} == {v3, amendment}

        # Confirming v3 <-> amendment suppresses future matches against the group.
        confirmed, _ = await confirm_suggestion(
            session,
            workspace_id=ws_id,
            suggestion_id=suggestions[0].id,
            actor_user_id=entities.user.id,
        )
        assert confirmed.status == VERSION_SUGGESTION_CONFIRMED
        member = await session.get(DocumentVersionMember, (ws_id, amendment))
        assert member is not None


# ---------------------------------------------------------------------------
# Quick Win #3 — supersedes vs periodic_series classification
# ---------------------------------------------------------------------------


async def test_draft_vs_final_same_period_classifies_as_supersedes(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        draft_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q1_FY2027_draft.pdf",
            title="Q1 FY2027 Financial Report Draft",
            doc_category="financial_report",
            doc_subtype="Quarterly Report",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 FY2027",
            version_label="draft",
            created_at=datetime(2026, 4, 10, tzinfo=UTC),
        )
        final_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q1_FY2027_final.pdf",
            title="Q1 FY2027 Financial Report Final",
            doc_category="financial_report",
            doc_subtype="Quarterly Report",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 FY2027",
            version_label="final",
            created_at=datetime(2026, 4, 20, tzinfo=UTC),
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=final_id
        )
        assert len(suggestions) == 1
        assert suggestions[0].suggested_relation == VERSION_RELATION_SUPERSEDES
        assert suggestions[0].suggested_newer_document_id == final_id
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {draft_id, final_id}


async def test_quarterly_board_decks_different_periods_classify_as_periodic_series(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        q1_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q1_2026_Board_Deck.pdf",
            title="Acme Q1 2026 Board Deck",
            doc_category="presentation_deck",
            doc_subtype="Board Deck",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 2026",
            created_at=datetime(2026, 3, 31, tzinfo=UTC),
        )
        q2_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q2_2026_Board_Deck.pdf",
            title="Acme Q2 2026 Board Deck",
            doc_category="presentation_deck",
            doc_subtype="Board Deck",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q2 2026",
            created_at=datetime(2026, 6, 30, tzinfo=UTC),
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=q2_id
        )
        assert len(suggestions) == 1
        assert suggestions[0].suggested_relation == VERSION_RELATION_PERIODIC_SERIES
        assert suggestions[0].suggested_newer_document_id == q2_id
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {q1_id, q2_id}


# ---------------------------------------------------------------------------
# Quick Win #4 — Unified chronology agreement
# ---------------------------------------------------------------------------


async def test_pick_newer_and_chronological_sort_agree_on_mixed_fiscal_and_dated_docs(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        # Deliberately invert created_at timestamps so upload order cannot mask bugs.
        q1_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Earnings_Q1_FY2027.pdf",
            title="Earnings Release Q1 FY2027",
            doc_category="financial_report",
            period_label="Q1 FY2027",
            effective_date=None,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        q2_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Earnings_Q2_FY2027.pdf",
            title="Earnings Release Q2 FY2027",
            doc_category="financial_report",
            period_label="Q2 FY2027",
            effective_date="2026-07-26",
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
        q3_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Earnings_Release_Undated_Label.pdf",
            title="Earnings Release Q3",
            doc_category="financial_report",
            period_label=None,
            effective_date="2026-10-25",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        candidates: dict[UUID, _CandidateDoc] = {}
        for doc_id in (q1_id, q2_id, q3_id):
            link = await session.get(DocumentWorkspace, (ws_id, doc_id))
            profile = await session.get(DocumentProfile, doc_id)
            assert link is not None
            candidates[doc_id] = _CandidateDoc(
                document_id=doc_id,
                filename=link.filename,
                created_at=link.created_at,
                profile=profile,
            )

        assert _pick_newer_document(candidates[q1_id], candidates[q2_id]) == q2_id
        assert _pick_newer_document(candidates[q2_id], candidates[q3_id]) == q3_id

        group = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q2_id,
            older_document_id=q1_id,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q3_id,
            older_document_id=q2_id,
        )
        # Scramble into multiple permutations, then re-sort chronologically;
        # group fiscal-offset calibration keeps shifted fiscal calendars order-independent.
        for scrambled in ([q3_id, q1_id, q2_id], [q2_id, q3_id, q1_id]):
            await update_version_group(
                session,
                workspace_id=ws_id,
                group_id=group.id,
                member_order=scrambled,
            )
            await update_version_group(
                session,
                workspace_id=ws_id,
                group_id=group.id,
                sort_by="chronological",
            )
            detail, _ = await load_document_version_detail(
                session, workspace_id=ws_id, document_id=q2_id
            )
            assert detail is not None
            ordered_ids = [m.document_id for m in detail.members]
            assert ordered_ids == [q1_id, q2_id, q3_id]

        # For calendar-aligned periods, pairwise _pick_newer_document is also
        # strictly transitive across all pairs.
        cal_q1_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Calendar_Q1_2026.pdf",
            title="Calendar Q1 2026",
            doc_category="financial_report",
            period_label="Q1 2026",
            effective_date=None,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        cal_q2_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Calendar_Q2_2026.pdf",
            title="Calendar Q2 2026",
            doc_category="financial_report",
            period_label="Q2 2026",
            effective_date="2026-06-30",
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
        cal_q3_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Calendar_Earnings_Oct.pdf",
            title="Calendar Earnings Oct",
            doc_category="financial_report",
            period_label=None,
            effective_date="2026-10-25",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()
        cal_candidates: dict[UUID, _CandidateDoc] = {}
        for doc_id in (cal_q1_id, cal_q2_id, cal_q3_id):
            link = await session.get(DocumentWorkspace, (ws_id, doc_id))
            profile = await session.get(DocumentProfile, doc_id)
            assert link is not None
            cal_candidates[doc_id] = _CandidateDoc(
                document_id=doc_id,
                filename=link.filename,
                created_at=link.created_at,
                profile=profile,
            )
        cal_ordered = [cal_q1_id, cal_q2_id, cal_q3_id]
        for idx, older_id in enumerate(cal_ordered):
            for newer_id in cal_ordered[idx + 1 :]:
                assert (
                    _pick_newer_document(cal_candidates[older_id], cal_candidates[newer_id])
                    == newer_id
                )


# ---------------------------------------------------------------------------
# Big Accuracy Jump #5 — Embedding similarity & softened entity veto
# ---------------------------------------------------------------------------


async def test_embedding_similarity_catches_renamed_revision(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        old_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Leave_Policy_2025.pdf",
            title="Leave Policy 2025",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-01",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        new_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Employee_Time_Off_Guidelines_2026.pdf",
            title="Employee Time Off Guidelines",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2026-01-01",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=new_id,
            content_similarities={old_id: 0.97},
        )
        assert len(suggestions) == 1
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {old_id, new_id}
        assert suggestions[0].confidence >= _SUGGESTION_THRESHOLD
        assert suggestions[0].suggested_newer_document_id == new_id


async def test_unrelated_same_company_policies_are_rejected(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        travel_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_Travel_Policy_2025.pdf",
            title="Acme Travel Policy",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-01",
        )
        expense_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_Expense_Policy_2026.pdf",
            title="Acme Expense Policy",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2026-01-01",
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=expense_id,
            content_similarities={travel_id: 0.58},
        )
        assert suggestions == []


async def test_inconsistent_entity_label_is_rescued_by_stem_or_high_similarity(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        doc_2025 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="HR_Handbook_2025.pdf",
            title="Employee HR Handbook",
            doc_category="policy_sop",
            doc_subtype="Handbook",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-01",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        doc_2026 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="HR_Handbook_2026.pdf",
            title="Employee HR Handbook",
            doc_category="policy_sop",
            doc_subtype="Handbook",
            primary_entities=[_entity("Acme HR Department", "acme hr department")],
            effective_date="2026-01-01",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        suggestions = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=doc_2026,
            content_similarities={doc_2025: 0.98},
        )
        assert len(suggestions) == 1
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {doc_2025, doc_2026}
        assert suggestions[0].suggested_newer_document_id == doc_2026


async def test_different_companies_remain_hard_vetoed_even_at_high_similarity(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        msft_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Microsoft_10K_2025.pdf",
            title="Microsoft Corporation Form 10-K",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[_entity("Microsoft", "microsoft", ["MSFT"])],
            period_label="FY2025",
            effective_date="2025-06-30",
        )
        nvda_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVDA_10Q_2026.pdf",
            title="NVIDIA Corporation Form 10-Q",
            doc_category="financial_report",
            doc_subtype="Form 10-Q",
            primary_entities=[_entity("NVIDIA", "nvidia", ["NVDA"])],
            period_label="Q1 FY2026",
            effective_date="2026-04-26",
        )
        await session.commit()

        msft_link = await session.get(DocumentWorkspace, (ws_id, msft_id))
        nvda_link = await session.get(DocumentWorkspace, (ws_id, nvda_id))
        msft_prof = await session.get(DocumentProfile, msft_id)
        nvda_prof = await session.get(DocumentProfile, nvda_id)
        assert msft_link is not None and nvda_link is not None
        score, reasons, _ = _score_candidate_pair(
            _CandidateDoc(msft_id, msft_link.filename, msft_link.created_at, msft_prof),
            _CandidateDoc(nvda_id, nvda_link.filename, nvda_link.created_at, nvda_prof),
            content_similarity=0.917,
        )
        assert score == 0.0
        assert reasons == []

        suggestions = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=nvda_id,
            content_similarities={msft_id: 0.917},
        )
        assert suggestions == []


# ---------------------------------------------------------------------------
# PostgreSQL embedding similarity loader behavior & SQLite fallback
# ---------------------------------------------------------------------------


async def test_embedding_similarity_loader_sqlite_noop_and_postgres_handling(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    target_id = uuid4()
    other_a = uuid4()
    other_b = uuid4()

    # SQLite returns {} cleanly without attempting pgvector operators.
    async with db_session_factory() as session:
        assert (
            await _load_document_embedding_similarities(
                session, document_id=target_id, candidate_ids=[other_a]
            )
            == {}
        )
        assert (
            await _load_document_embedding_similarities(
                session, document_id=target_id, candidate_ids=[]
            )
            == {}
        )

    # Simulated PostgreSQL session clamps similarities and drops NaN/None.
    nested_cm = AsyncMock()
    nested_cm.__aenter__.return_value = None
    nested_cm.__aexit__.return_value = None

    fake_result = MagicMock()
    fake_result.all.return_value = [
        (other_a, 1.04),
        (other_b, 0.87),
        (uuid4(), None),
        (uuid4(), float("nan")),
    ]
    pg_session = MagicMock()
    pg_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    pg_session.begin_nested.return_value = nested_cm
    pg_session.execute = AsyncMock(return_value=fake_result)

    sims = await _load_document_embedding_similarities(
        pg_session, document_id=target_id, candidate_ids=[other_a, other_b]
    )
    assert sims == {other_a: 1.0, other_b: pytest.approx(0.87)}

    # SQLAlchemyError on Postgres degrades cleanly to {}.
    pg_session.execute = AsyncMock(
        side_effect=OperationalError("SELECT 1", {}, Exception("pgvector missing"))
    )
    assert (
        await _load_document_embedding_similarities(
            pg_session, document_id=target_id, candidate_ids=[other_a]
        )
        == {}
    )


# ---------------------------------------------------------------------------
# End-to-end synthetic multi-document workspace benchmark (P=1.0, R=1.0)
# ---------------------------------------------------------------------------


async def test_multi_document_workspace_benchmark_perfect_precision_and_recall(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        # Pair 1: Acme 10-K FY2024 vs FY2025 (periodic_series)
        acme_10k_24 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_10K_FY2024.pdf",
            title="Acme Corporation Form 10-K Annual Report",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[_entity("Acme Corp", "acme", ["ACME"])],
            period_label="FY2024",
            effective_date="2024-12-31",
            created_at=datetime(2025, 2, 1, tzinfo=UTC),
        )
        acme_10k_25 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_10K_FY2025.pdf",
            title="Acme Corporation Form 10-K Annual Report",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[_entity("Acme Corp", "acme", ["ACME"])],
            period_label="FY2025",
            effective_date="2025-12-31",
            created_at=datetime(2026, 2, 1, tzinfo=UTC),
        )

        # Pair 2: Q1 vs Q2 Board Deck (periodic_series)
        deck_q1 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q1_2026_Board_Deck.pdf",
            title="Acme Q1 2026 Board Deck",
            doc_category="presentation_deck",
            doc_subtype="Board Deck",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 2026",
            created_at=datetime(2026, 3, 25, tzinfo=UTC),
        )
        deck_q2 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q2_2026_Board_Deck.pdf",
            title="Acme Q2 2026 Board Deck",
            doc_category="presentation_deck",
            doc_subtype="Board Deck",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q2 2026",
            created_at=datetime(2026, 6, 25, tzinfo=UTC),
        )

        # Pair 3: Renamed HR policy revision (supersedes, rescued by embedding sim 0.97)
        leave_25 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Leave_Policy_2025.pdf",
            title="Leave Policy 2025",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-01",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        time_off_26 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Employee_Time_Off_Guidelines_2026.pdf",
            title="Employee Time Off Guidelines",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2026-01-01",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        # Pair 4: MSA + Amendment with explicit AMENDS edge (supersedes)
        msa = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Master_Services_Agreement.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            doc_subtype="MSA",
            document_number="MSA-2025-009",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2025-01-10",
            created_at=datetime(2025, 1, 10, tzinfo=UTC),
        )
        amendment = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Amendment_1_2026.pdf",
            title="First Commercial Amendment",
            doc_category="contract_agreement",
            doc_subtype="Amendment",
            document_number="AMD-001",
            primary_entities=[_entity("Acme Services Inc", "acme services")],
            effective_date="2026-02-15",
            created_at=datetime(2026, 2, 15, tzinfo=UTC),
        )
        await _add_relation(
            session,
            workspace_id=ws_id,
            source_document_id=amendment,
            target_document_id=msa,
            relation_type="AMENDS",
            confidence=0.96,
        )

        # Pair 5: Draft vs final report for same period (supersedes)
        rpt_draft = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q1_FY2027_Earnings_draft.pdf",
            title="Q1 FY2027 Earnings Report Draft",
            doc_category="financial_report",
            doc_subtype="Earnings Report",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 FY2027",
            version_label="draft",
            created_at=datetime(2026, 4, 15, tzinfo=UTC),
        )
        rpt_final = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Q1_FY2027_Earnings_final.pdf",
            title="Q1 FY2027 Earnings Report Final",
            doc_category="financial_report",
            doc_subtype="Earnings Report",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 FY2027",
            version_label="final",
            created_at=datetime(2026, 4, 22, tzinfo=UTC),
        )

        # Distractor 1: Unrelated same-company HR Policy (low semantic similarity)
        expense_policy = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_Expense_Policy_2026.pdf",
            title="Acme Expense Reimbursement Policy",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            effective_date="2026-03-01",
            created_at=datetime(2026, 3, 1, tzinfo=UTC),
        )

        # Distractor 2: Competitor 10-K (high boilerplate similarity, different entity)
        contoso_10k = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Contoso_10K_FY2025.pdf",
            title="Contoso Corporation Form 10-K Annual Report",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[_entity("Contoso", "contoso", ["CTSO"])],
            period_label="FY2025",
            effective_date="2025-12-31",
            created_at=datetime(2026, 2, 10, tzinfo=UTC),
        )
        await session.commit()

        all_docs = [
            acme_10k_24,
            acme_10k_25,
            deck_q1,
            deck_q2,
            leave_25,
            time_off_26,
            msa,
            amendment,
            rpt_draft,
            rpt_final,
            expense_policy,
            contoso_10k,
        ]
        sim_matrix: dict[tuple[UUID, UUID], float] = {
            _ordered_pair(acme_10k_24, acme_10k_25): 0.94,
            _ordered_pair(acme_10k_25, contoso_10k): 0.917,
            _ordered_pair(acme_10k_24, contoso_10k): 0.905,
            _ordered_pair(deck_q1, deck_q2): 0.89,
            _ordered_pair(leave_25, time_off_26): 0.97,
            _ordered_pair(leave_25, expense_policy): 0.58,
            _ordered_pair(time_off_26, expense_policy): 0.57,
            _ordered_pair(msa, amendment): 0.72,
            _ordered_pair(rpt_draft, rpt_final): 0.99,
        }

        for doc_id in all_docs:
            content_similarities = {
                other_id: sim_matrix.get(_ordered_pair(doc_id, other_id), 0.35)
                for other_id in all_docs
                if other_id != doc_id
            }
            await detect_version_suggestions_for_document(
                session,
                workspace_id=ws_id,
                document_id=doc_id,
                content_similarities=content_similarities,
            )

        persisted = (
            await session.scalars(
                select(DocumentVersionSuggestion).where(
                    DocumentVersionSuggestion.workspace_id == ws_id
                )
            )
        ).all()
        detected_pairs = {(row.document_a_id, row.document_b_id) for row in persisted}
        expected_pairs = {
            _ordered_pair(acme_10k_24, acme_10k_25),
            _ordered_pair(deck_q1, deck_q2),
            _ordered_pair(leave_25, time_off_26),
            _ordered_pair(msa, amendment),
            _ordered_pair(rpt_draft, rpt_final),
        }

        true_positives = detected_pairs & expected_pairs
        precision = len(true_positives) / len(detected_pairs) if detected_pairs else 0.0
        recall = len(true_positives) / len(expected_pairs)
        assert precision == 1.0, (
            f"Unexpected false positives: {detected_pairs - expected_pairs}"
        )
        assert recall == 1.0, f"Missed true positives: {expected_pairs - detected_pairs}"

        by_pair = {(row.document_a_id, row.document_b_id): row for row in persisted}
        assert (
            by_pair[_ordered_pair(acme_10k_24, acme_10k_25)].suggested_relation
            == VERSION_RELATION_PERIODIC_SERIES
        )
        assert (
            by_pair[_ordered_pair(deck_q1, deck_q2)].suggested_relation
            == VERSION_RELATION_PERIODIC_SERIES
        )
        assert (
            by_pair[_ordered_pair(leave_25, time_off_26)].suggested_relation
            == VERSION_RELATION_SUPERSEDES
        )
        assert (
            by_pair[_ordered_pair(msa, amendment)].suggested_relation
            == VERSION_RELATION_SUPERSEDES
        )
        assert (
            by_pair[_ordered_pair(rpt_draft, rpt_final)].suggested_relation
            == VERSION_RELATION_SUPERSEDES
        )
        assert by_pair[_ordered_pair(msa, amendment)].suggested_newer_document_id == amendment
        assert by_pair[_ordered_pair(rpt_draft, rpt_final)].suggested_newer_document_id == rpt_final


# ---------------------------------------------------------------------------
# Verifier regression tests (Neon audit findings)
# ---------------------------------------------------------------------------


async def test_chronological_sort_is_permutation_invariant_across_mixed_fiscal_dated_and_undated(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    """All 6 permutations of fiscal+dated+undated and partial-version groups yield one order."""
    from itertools import permutations

    ws_id = entities.finance.id
    async with db_session_factory() as session:
        # Cycle 1: fiscal + dated + undated
        a_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Cycle1_Q2_FY2027.pdf",
            title="Cycle1 Q2 FY2027",
            doc_category="financial_report",
            period_label="Q2 FY2027",
            effective_date="2026-07-26",
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
        b_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Cycle1_Oct.pdf",
            title="Cycle1 Oct",
            doc_category="financial_report",
            period_label=None,
            effective_date="2026-10-25",
            created_at=datetime(2026, 10, 26, tzinfo=UTC),
        )
        c_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Cycle1_Undated.pdf",
            title="Cycle1 Undated",
            doc_category="financial_report",
            period_label=None,
            effective_date=None,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        await session.commit()

        group = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=b_id,
            older_document_id=a_id,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=c_id,
            older_document_id=b_id,
        )
        for perm in permutations([a_id, b_id, c_id]):
            await update_version_group(
                session, workspace_id=ws_id, group_id=group.id, member_order=list(perm)
            )
            await update_version_group(
                session, workspace_id=ws_id, group_id=group.id, sort_by="chronological"
            )
            detail, _ = await load_document_version_detail(
                session, workspace_id=ws_id, document_id=a_id
            )
            assert detail is not None
            assert [m.document_id for m in detail.members] == [a_id, b_id, c_id]

        # Cycle 2: partial version_key across different dates
        p1_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Partial_v2.pdf",
            title="Partial v2",
            doc_category="policy_sop",
            version_label="v2",
            effective_date=None,
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        p2_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Partial_Mid.pdf",
            title="Partial Mid",
            doc_category="policy_sop",
            version_label=None,
            effective_date="2025-06-01",
            created_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        p3_id = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Partial_v1.pdf",
            title="Partial v1",
            doc_category="policy_sop",
            version_label="v1",
            effective_date=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        g2 = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=p2_id,
            older_document_id=p1_id,
            relation_kind=VERSION_RELATION_SUPERSEDES,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=p3_id,
            older_document_id=p2_id,
        )
        seen_orders: set[tuple[UUID, ...]] = set()
        for perm in permutations([p1_id, p2_id, p3_id]):
            await update_version_group(
                session, workspace_id=ws_id, group_id=g2.id, member_order=list(perm)
            )
            await update_version_group(
                session, workspace_id=ws_id, group_id=g2.id, sort_by="chronological"
            )
            detail2, _ = await load_document_version_detail(
                session, workspace_id=ws_id, document_id=p1_id
            )
            assert detail2 is not None
            seen_orders.add(tuple(m.document_id for m in detail2.members))
        assert len(seen_orders) == 1


def test_generic_filename_stem_does_not_bypass_cross_company_entity_veto() -> None:
    """Generic stems like Annual_Report_2025 vs 2026 must still veto across companies."""
    from app.documents.version_scoring import _score_candidate_pair

    msft = _CandidateDoc(
        document_id=uuid4(),
        filename="Annual_Report_2025.pdf",
        created_at=datetime(2025, 7, 1, tzinfo=UTC),
        profile=DocumentProfile(
            document_id=uuid4(),
            title="Annual Report 2025",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[_entity("Microsoft Corporation", "microsoft")],
            period_label="FY2025",
            search_text="",
        ),
    )
    nvda = _CandidateDoc(
        document_id=uuid4(),
        filename="Annual_Report_2026.pdf",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        profile=DocumentProfile(
            document_id=uuid4(),
            title="Annual Report 2026",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[_entity("NVIDIA Corporation", "nvidia")],
            period_label="FY2026",
            search_text="",
        ),
    )

    score_with_sim, _, _ = _score_candidate_pair(msft, nvda, content_similarity=0.91)
    assert score_with_sim == 0.0

    score_no_sim, _, _ = _score_candidate_pair(msft, nvda, content_similarity=None)
    assert score_no_sim == 0.0


def test_presentation_deck_with_asymmetric_version_tag_stays_periodic_series() -> None:
    from app.documents.version_scoring import _score_candidate_pair

    q1 = _CandidateDoc(
        document_id=uuid4(),
        filename="Q1_2026_Board_Deck.pdf",
        created_at=datetime(2026, 4, 1, tzinfo=UTC),
        profile=DocumentProfile(
            document_id=uuid4(),
            title="Q1 2026 Board Deck",
            doc_category="presentation_deck",
            doc_subtype="Board Deck",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q1 2026",
            search_text="",
        ),
    )
    q2 = _CandidateDoc(
        document_id=uuid4(),
        filename="Q2_2026_Board_Deck_Final.pdf",
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        profile=DocumentProfile(
            document_id=uuid4(),
            title="Q2 2026 Board Deck Final",
            doc_category="presentation_deck",
            doc_subtype="Board Deck",
            primary_entities=[_entity("Acme Corp", "acme")],
            period_label="Q2 2026",
            version_label="Final",
            search_text="",
        ),
    )

    score, _, relation = _score_candidate_pair(q1, q2)
    assert score >= 0.55
    assert relation == VERSION_RELATION_PERIODIC_SERIES


async def test_redetecting_non_latest_grouped_member_respects_group_suggestions(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        v1 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Privacy_Policy_v1.pdf",
            title="Privacy Policy",
            doc_category="policy_sop",
            doc_subtype="Privacy Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            document_number="PRIV-001",
            version_label="v1",
            effective_date="2024-01-01",
            created_at=datetime(2024, 1, 1, tzinfo=UTC),
        )
        v2 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Privacy_Policy_v2.pdf",
            title="Privacy Policy",
            doc_category="policy_sop",
            doc_subtype="Privacy Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            document_number="PRIV-001",
            version_label="v2",
            effective_date="2025-01-01",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        v3 = await _seed_doc(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Privacy_Policy_v3.pdf",
            title="Privacy Policy",
            doc_category="policy_sop",
            doc_subtype="Privacy Policy",
            primary_entities=[_entity("Acme Corp", "acme")],
            document_number="PRIV-001",
            version_label="v3",
            effective_date="2026-01-01",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.commit()

        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v2,
            older_document_id=v1,
            relation_kind=VERSION_RELATION_SUPERSEDES,
        )
        # Detection on v3 creates 1 suggestion against v2 (latest).
        v3_sugs = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=v3
        )
        assert len(v3_sugs) == 1
        assert {v3_sugs[0].document_a_id, v3_sugs[0].document_b_id} == {v2, v3}

        # Re-running detection on non-latest v1 must NOT emit a duplicate (v1, v3).
        v1_sugs = await detect_version_suggestions_for_document(
            session, workspace_id=ws_id, document_id=v1
        )
        assert v1_sugs == []
