from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.db.models import (
    PROFILE_STATUS_ENRICHED,
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    VERSION_SUGGESTION_CONFIRMED,
    VERSION_SUGGESTION_DISMISSED,
    VERSION_SUGGESTION_PENDING,
    Document,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentVersionSuggestion,
    DocumentWorkspace,
)
from app.documents.versions import (
    _CandidateDoc,
    _parse_period_key,
    _pick_newer_document,
    _stripped_filename_stem,
    cleanup_document_versions_on_unlink,
    confirm_suggestion,
    detect_version_suggestions_for_document,
    dismiss_suggestion,
    document_chronology_key,
    link_document_versions,
    load_document_version_detail,
    load_document_version_signals_for_workspace,
    load_pending_suggestion_counts,
    normalize_effective_date,
    parse_as_of_date,
    parse_effective_date,
    refresh_document_version_validity,
    resolve_member_valid_from,
    temporal_status_at,
    unlink_document_version,
    update_version_group,
)
from tests.conftest import SeededEntities


async def _seed_doc_with_profile(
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
) -> UUID:
    doc_id = uuid4()
    doc = Document(
        id=doc_id,
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type="application/pdf",
        size_bytes=2048,
        sha256=uuid4().hex + uuid4().hex,
        bucket="raw",
        object_key=f"raw/{doc_id}",
        created_by_user_id=uploader_id,
    )
    link = DocumentWorkspace(
        workspace_id=workspace_id,
        document_id=doc_id,
        filename=filename,
        created_by_user_id=uploader_id,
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
    await session.commit()
    return doc_id


async def test_detects_same_company_filings_and_ignores_other_company(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as session:
        apple_2024 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="10-K-2024-As-Filed.pdf",
            title="Apple Inc. Form 10-K Annual Report",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[
                {
                    "name": "Apple Inc.",
                    "normalized": "apple",
                    "type": "company",
                    "aliases": ["AAPL"],
                }
            ],
            period_label="FY2024",
            effective_date="2024-09-28",
        )
        msft_2024 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="10-K-2024-MSFT.pdf",
            title="Microsoft Corporation Form 10-K Annual Report",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[
                {
                    "name": "Microsoft Corporation",
                    "normalized": "microsoft",
                    "type": "company",
                    "aliases": ["MSFT"],
                }
            ],
            period_label="FY2024",
            effective_date="2024-06-30",
        )
        apple_2025 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="10-K-2025-As-Filed.pdf",
            title="Apple Inc. Form 10-K Annual Report",
            doc_category="financial_report",
            doc_subtype="Form 10-K",
            primary_entities=[
                {
                    "name": "Apple Inc.",
                    "normalized": "apple",
                    "type": "company",
                    "aliases": ["AAPL"],
                }
            ],
            period_label="FY2025",
            effective_date="2025-09-27",
        )

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=entities.finance.id, document_id=apple_2025
        )
        assert len(suggestions) == 1
        suggestion = suggestions[0]
        assert {suggestion.document_a_id, suggestion.document_b_id} == {apple_2024, apple_2025}
        assert suggestion.suggested_newer_document_id == apple_2025
        assert suggestion.suggested_relation == VERSION_RELATION_PERIODIC_SERIES
        assert suggestion.status == VERSION_SUGGESTION_PENDING
        assert msft_2024 not in {suggestion.document_a_id, suggestion.document_b_id}

        counts = await load_pending_suggestion_counts(
            session,
            workspace_id=entities.finance.id,
            document_ids=[apple_2024, apple_2025, msft_2024],
        )
        assert counts == {apple_2024: 1, apple_2025: 1}


async def test_confirm_and_dismiss_suggestions_and_version_signals(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as session:
        policy_v1 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.legal.id,
            uploader_id=entities.user.id,
            filename="HR_Leave_Policy_v1.pdf",
            title="HR Leave Policy",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            document_number="SOP-HR-014",
            version_label="v1.0",
            effective_date="2024-01-01",
        )
        policy_v2 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.legal.id,
            uploader_id=entities.user.id,
            filename="HR_Leave_Policy_v2.pdf",
            title="HR Leave Policy",
            doc_category="policy_sop",
            doc_subtype="HR Policy",
            document_number="SOP-HR-014",
            version_label="v2.0",
            effective_date="2025-01-01",
        )

        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=entities.legal.id, document_id=policy_v2
        )
        assert len(suggestions) == 1
        suggestion = suggestions[0]
        assert suggestion.suggested_relation == VERSION_RELATION_SUPERSEDES
        assert suggestion.suggested_newer_document_id == policy_v2

        confirmed, group = await confirm_suggestion(
            session,
            workspace_id=entities.legal.id,
            suggestion_id=suggestion.id,
            actor_user_id=entities.user.id,
        )
        assert confirmed.status == VERSION_SUGGESTION_CONFIRMED
        assert group.relation_kind == VERSION_RELATION_SUPERSEDES

        signals = await load_document_version_signals_for_workspace(
            session, workspace_id=entities.legal.id, document_ids=[policy_v1, policy_v2]
        )
        assert signals[policy_v1].is_superseded is True
        assert signals[policy_v1].is_latest is False
        assert signals[policy_v1].latest_document_id == policy_v2
        assert signals[policy_v1].latest_filename == "HR_Leave_Policy_v2.pdf"
        assert signals[policy_v2].is_latest is True
        assert signals[policy_v2].is_superseded is False
        assert signals[policy_v2].version_count == 2

        again = await detect_version_suggestions_for_document(
            session, workspace_id=entities.legal.id, document_id=policy_v2
        )
        assert again == []

        policy_v3 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.legal.id,
            uploader_id=entities.user.id,
            filename="HR_Leave_Policy_v3.pdf",
            title="HR Leave Policy",
            doc_category="policy_sop",
            document_number="SOP-HR-014",
            version_label="v3.0",
            effective_date="2026-01-01",
        )
        v3_suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=entities.legal.id, document_id=policy_v3
        )
        assert len(v3_suggestions) >= 1
        for item in v3_suggestions:
            dismissed = await dismiss_suggestion(
                session,
                workspace_id=entities.legal.id,
                suggestion_id=item.id,
                actor_user_id=entities.user.id,
            )
            assert dismissed.status == VERSION_SUGGESTION_DISMISSED
        after_dismiss = await detect_version_suggestions_for_document(
            session, workspace_id=entities.legal.id, document_id=policy_v3
        )
        assert after_dismiss == []


async def test_manual_link_reorder_unlink_and_delete_cleanup(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as session:
        d1 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="policy_v1.pdf",
            title="Travel Policy",
        )
        d2 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="policy_v2.pdf",
            title="Travel Policy",
        )
        d3 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="policy_v3.pdf",
            title="Travel Policy",
        )

        group = await link_document_versions(
            session,
            workspace_id=entities.finance.id,
            newer_document_id=d2,
            older_document_id=d1,
            relation_kind=VERSION_RELATION_SUPERSEDES,
            actor_user_id=entities.user.id,
        )
        await link_document_versions(
            session,
            workspace_id=entities.finance.id,
            newer_document_id=d3,
            older_document_id=d2,
            actor_user_id=entities.user.id,
        )

        await update_version_group(
            session,
            workspace_id=entities.finance.id,
            group_id=group.id,
            name="Travel Policy Series",
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
            member_order=[d1, d3, d2],
        )
        detail, _ = await load_document_version_detail(
            session, workspace_id=entities.finance.id, document_id=d2
        )
        assert detail is not None
        assert detail.name == "Travel Policy Series"
        assert detail.relation_kind == VERSION_RELATION_PERIODIC_SERIES
        assert [m.document_id for m in detail.members] == [d1, d3, d2]
        assert detail.members[-1].is_latest is True

        await cleanup_document_versions_on_unlink(
            session, workspace_id=entities.finance.id, document_id=d2
        )
        await session.commit()
        signals = await load_document_version_signals_for_workspace(
            session, workspace_id=entities.finance.id, document_ids=[d1, d3]
        )
        assert signals[d3].is_latest is True
        assert signals[d3].version_count == 2

        assert await unlink_document_version(
            session, workspace_id=entities.finance.id, document_id=d1
        )
        remaining_groups = (
            await session.scalars(
                select(DocumentVersionGroup).where(DocumentVersionGroup.id == group.id)
            )
        ).all()
        remaining_members = (
            await session.scalars(
                select(DocumentVersionMember).where(DocumentVersionMember.group_id == group.id)
            )
        ).all()
        assert remaining_groups == []
        assert remaining_members == []

        with pytest.raises(AppError) as exc:
            await link_document_versions(
                session,
                workspace_id=entities.finance.id,
                newer_document_id=d3,
                older_document_id=d3,
            )
        assert exc.value.status_code == 422


async def test_version_suggestions_are_isolated_per_workspace(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as session:
        await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="MSA_Acme_v1.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            document_number="MSA-2024-001",
            version_label="v1",
        )
        legal_doc = await _seed_doc_with_profile(
            session,
            workspace_id=entities.legal.id,
            uploader_id=entities.user.id,
            filename="MSA_Acme_v2.pdf",
            title="Master Services Agreement",
            doc_category="contract_agreement",
            document_number="MSA-2024-001",
            version_label="v2",
        )
        suggestions = await detect_version_suggestions_for_document(
            session, workspace_id=entities.legal.id, document_id=legal_doc
        )
        assert suggestions == []
        all_suggestions = (await session.scalars(select(DocumentVersionSuggestion))).all()
        assert all_suggestions == []


# ---------------------------------------------------------------------------
# Bitemporal validity (issue #17)
# ---------------------------------------------------------------------------


async def _load_group_members(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    group_id: UUID,
) -> dict[UUID, DocumentVersionMember]:
    rows = (
        await session.scalars(
            select(DocumentVersionMember).where(
                DocumentVersionMember.workspace_id == workspace_id,
                DocumentVersionMember.group_id == group_id,
            )
        )
    ).all()
    return {member.document_id: member for member in rows}


def test_effective_date_parsing_accepts_iso_and_rejects_free_text() -> None:
    assert parse_effective_date(None) is None
    assert parse_effective_date("") is None
    assert parse_effective_date("   ") is None
    assert parse_effective_date(" 2024-03-31 ") == date(2024, 3, 31)
    assert parse_effective_date("2024-03-31T23:59:59Z") == date(2024, 3, 31)
    assert parse_effective_date("2024-03-31 08:00") == date(2024, 3, 31)
    assert parse_effective_date("2024-3-31") is None
    assert parse_effective_date("Q1 2026") is None
    assert parse_effective_date("2026-02-30") is None
    assert parse_effective_date("2024-03-31extra") is None


def test_effective_date_normalization_trims_and_keeps_free_text() -> None:
    assert normalize_effective_date(None) is None
    assert normalize_effective_date("   ") is None
    assert normalize_effective_date(" 2024-03-31T23:59:59Z ") == "2024-03-31"
    assert normalize_effective_date("2024-03-31") == "2024-03-31"
    assert normalize_effective_date(" Q1 2026 ") == "Q1 2026"
    assert normalize_effective_date("2026-02-30") == "2026-02-30"


def test_parse_as_of_date_only_accepts_plain_calendar_days() -> None:
    assert parse_as_of_date(None) is None
    assert parse_as_of_date(date(2024, 3, 31)) == date(2024, 3, 31)
    assert parse_as_of_date(" 2024-03-31 ") == date(2024, 3, 31)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        parse_as_of_date(datetime(2024, 3, 31, 12, tzinfo=UTC))
    for invalid in ("2024-3-31", "Q1 2026", "2026-02-30", "", "2024-03-31T00:00:00"):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_as_of_date(invalid)


def test_resolve_member_valid_from_prefers_document_dates_over_link_times() -> None:
    created = datetime(2024, 1, 10, 10, tzinfo=UTC)
    linked = datetime(2024, 1, 20, 10, tzinfo=UTC)
    assert resolve_member_valid_from(
        effective_date="2023-12-31", created_at=created, linked_at=linked
    ) == date(2023, 12, 31)
    assert resolve_member_valid_from(
        effective_date="Q1 2026", created_at=created, linked_at=linked
    ) == date(2024, 1, 10)
    assert resolve_member_valid_from(
        effective_date=None, created_at=None, linked_at=linked
    ) == date(2024, 1, 20)
    before = datetime.now(UTC).date()
    fallback = resolve_member_valid_from(effective_date=None, created_at=None, linked_at=None)
    after = datetime.now(UTC).date()
    assert before <= fallback <= after


def test_temporal_status_boundaries_match_the_contract() -> None:
    valid_from = date(2025, 1, 1)
    valid_to = date(2025, 6, 1)
    assert (
        temporal_status_at(date(2024, 12, 31), valid_from=valid_from, valid_to=valid_to) == "FUTURE"
    )
    assert (
        temporal_status_at(date(2025, 1, 1), valid_from=valid_from, valid_to=valid_to)
        == "ACTIVE @ 2025-01-01"
    )
    assert (
        temporal_status_at(date(2025, 5, 31), valid_from=valid_from, valid_to=valid_to)
        == "ACTIVE @ 2025-05-31"
    )
    assert (
        temporal_status_at(date(2025, 6, 1), valid_from=valid_from, valid_to=valid_to) == "RETIRED"
    )
    assert (
        temporal_status_at(
            date(2025, 6, 1),
            valid_from=valid_from,
            valid_to=valid_to,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
        )
        == "ACTIVE @ 2025-06-01"
    )
    assert (
        temporal_status_at(date(2025, 6, 1), valid_from=None, valid_to=None)
        == "ACTIVE @ 2025-06-01"
    )


async def test_linking_versions_stamps_validity_intervals(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        v1 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Travel_Policy_v1.pdf",
            title="Travel Policy",
            effective_date="2024-01-01",
        )
        v2 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Travel_Policy_v2.pdf",
            title="Travel Policy",
            effective_date="2025-01-01",
        )
        v3 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Travel_Policy_v3.pdf",
            title="Travel Policy",
            effective_date="2026-01-01",
        )
        group = await link_document_versions(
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
        group_id = group.id

    async with db_session_factory() as session:
        members = await _load_group_members(session, workspace_id=ws_id, group_id=group_id)

        assert members[v1].valid_from == date(2024, 1, 1)
        assert members[v1].valid_to == date(2025, 1, 1)
        assert members[v1].superseded_at is not None
        assert members[v2].valid_from == date(2025, 1, 1)
        assert members[v2].valid_to == date(2026, 1, 1)
        assert members[v2].superseded_at is not None
        assert members[v3].valid_from == date(2026, 1, 1)
        assert members[v3].valid_to is None
        assert members[v3].superseded_at is None

        signals = await load_document_version_signals_for_workspace(
            session,
            workspace_id=ws_id,
            document_ids=[v1, v2, v3],
            as_of=date(2025, 6, 1),
        )
        assert signals[v1].valid_from == date(2024, 1, 1)
        assert signals[v1].valid_to == date(2025, 1, 1)
        assert signals[v1].superseded_at is not None
        assert signals[v1].temporal_status == "RETIRED"
        assert signals[v2].temporal_status == "ACTIVE @ 2025-06-01"
        assert signals[v3].temporal_status == "FUTURE"

        without_as_of = await load_document_version_signals_for_workspace(
            session, workspace_id=ws_id, document_ids=[v1], as_of=None
        )
        assert without_as_of[v1].temporal_status is None

        detail, _ = await load_document_version_detail(
            session, workspace_id=ws_id, document_id=v2, as_of=date(2025, 6, 1)
        )
        assert detail is not None
        assert [m.temporal_status for m in detail.members] == [
            "RETIRED",
            "ACTIVE @ 2025-06-01",
            "FUTURE",
        ]
        assert detail.members[0].valid_to == date(2025, 1, 1)

        plain_detail, _ = await load_document_version_detail(
            session, workspace_id=ws_id, document_id=v2
        )
        assert plain_detail is not None
        assert all(m.temporal_status is None for m in plain_detail.members)


async def test_unlinking_latest_version_restores_previous_member_validity(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        v1 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Leave_Policy_v1.pdf",
            title="Leave Policy",
            effective_date="2024-01-01",
        )
        v2 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Leave_Policy_v2.pdf",
            title="Leave Policy",
            effective_date="2025-01-01",
        )
        v3 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Leave_Policy_v3.pdf",
            title="Leave Policy",
            effective_date="2026-01-01",
        )
        group = await link_document_versions(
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
        group_id = group.id
        assert await unlink_document_version(session, workspace_id=ws_id, document_id=v3)

    async with db_session_factory() as session:
        members = await _load_group_members(session, workspace_id=ws_id, group_id=group_id)
        assert set(members) == {v1, v2}
        assert members[v1].valid_to == date(2025, 1, 1)
        assert members[v2].valid_from == date(2025, 1, 1)
        assert members[v2].valid_to is None
        assert members[v2].superseded_at is None


async def test_reordering_and_relation_kind_switch_recompute_validity(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        v1 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Handbook_v1.pdf",
            title="Employee Handbook",
            effective_date="2024-01-01",
        )
        v2 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Handbook_v2.pdf",
            title="Employee Handbook",
            effective_date="2025-01-01",
        )
        v3 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Handbook_v3.pdf",
            title="Employee Handbook",
            effective_date="2026-01-01",
        )
        group = await link_document_versions(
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
        group_id = group.id

        await update_version_group(
            session,
            workspace_id=ws_id,
            group_id=group_id,
            member_order=[v1, v3, v2],
        )

    async with db_session_factory() as session:
        members = await _load_group_members(session, workspace_id=ws_id, group_id=group_id)
        ordered = sorted(members.values(), key=lambda m: m.version_rank)
        assert [m.document_id for m in ordered] == [v1, v3, v2]
        # Intervals follow the rank order: each retired member ends the day the
        # next-ranked member starts, and only the latest member stays open.
        for current, following in zip(ordered, ordered[1:], strict=False):
            assert current.valid_to == following.valid_from
            assert current.superseded_at is not None
        assert ordered[-1].valid_to is None
        assert ordered[-1].superseded_at is None

        await update_version_group(
            session,
            workspace_id=ws_id,
            group_id=group_id,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
        )

    async with db_session_factory() as session:
        members = await _load_group_members(session, workspace_id=ws_id, group_id=group_id)
        assert all(m.valid_from is not None for m in members.values())
        assert all(m.valid_to is None for m in members.values())
        assert all(m.superseded_at is None for m in members.values())


async def test_refresh_validity_after_effective_date_changes(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    async with db_session_factory() as session:
        v1 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="SOP_v1.pdf",
            title="Safety SOP",
            effective_date="2024-01-01",
        )
        v2 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="SOP_v2.pdf",
            title="Safety SOP",
        )
        group = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v2,
            older_document_id=v1,
            relation_kind=VERSION_RELATION_SUPERSEDES,
            actor_user_id=entities.user.id,
        )
        group_id = group.id

        profile = await session.get(DocumentProfile, v2)
        assert profile is not None
        assert profile.effective_date is None
        profile.effective_date = "2025-03-01"
        await session.flush()
        await refresh_document_version_validity(session, document_id=v2)
        await session.commit()

    async with db_session_factory() as session:
        members = await _load_group_members(session, workspace_id=ws_id, group_id=group_id)
        assert members[v2].valid_from == date(2025, 3, 1)
        assert members[v1].valid_to == date(2025, 3, 1)
        assert members[v2].valid_to is None
        assert members[v2].superseded_at is None


_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "alembic"
    / "versions"
    / "0014_bitemporal_version_validity.py"
)


def _load_migration_module() -> Any:
    spec = importlib.util.spec_from_file_location("migration_0014", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _legacy_version_schema() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table(
        "document_profiles",
        metadata,
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("effective_date", sa.String(32), nullable=True),
    )
    sa.Table(
        "document_version_groups",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("relation_kind", sa.String(32), nullable=False),
    )
    sa.Table(
        "document_workspaces",
        metadata,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    sa.Table(
        "document_version_members",
        metadata,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("version_rank", sa.Integer(), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
    )
    return metadata


def test_migration_0014_backfills_validity_and_downgrades(tmp_path: Path) -> None:
    migration = _load_migration_module()
    metadata = _legacy_version_schema()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'migration.db'}")

    ws_id = uuid4()
    supersedes_group = uuid4()
    periodic_group = uuid4()
    doc_a, doc_b, doc_c = uuid4(), uuid4(), uuid4()
    periodic_doc = uuid4(), uuid4()

    with engine.begin() as conn:
        metadata.create_all(conn)
        profiles = metadata.tables["document_profiles"]
        groups = metadata.tables["document_version_groups"]
        workspaces = metadata.tables["document_workspaces"]
        members = metadata.tables["document_version_members"]

        conn.execute(
            profiles.insert(),
            [
                {"document_id": doc_a, "effective_date": "2024-01-01T00:00:00Z"},
                {"document_id": doc_b, "effective_date": "Q1 2025"},
                {"document_id": doc_c, "effective_date": None},
                {"document_id": periodic_doc[0], "effective_date": "2023-06-01"},
                {"document_id": periodic_doc[1], "effective_date": None},
            ],
        )
        conn.execute(
            groups.insert(),
            [
                {"id": supersedes_group, "relation_kind": "supersedes"},
                {"id": periodic_group, "relation_kind": "periodic_series"},
            ],
        )
        conn.execute(
            workspaces.insert(),
            [
                {
                    "workspace_id": ws_id,
                    "document_id": doc_a,
                    "created_at": datetime(2024, 1, 2),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": doc_b,
                    "created_at": datetime(2024, 6, 1),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": doc_c,
                    "created_at": datetime(2025, 1, 15),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": periodic_doc[0],
                    "created_at": datetime(2023, 6, 2),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": periodic_doc[1],
                    "created_at": datetime(2023, 12, 1),
                },
            ],
        )
        conn.execute(
            members.insert(),
            [
                {
                    "workspace_id": ws_id,
                    "document_id": doc_a,
                    "group_id": supersedes_group,
                    "version_rank": 1,
                    "linked_at": datetime(2023, 12, 1),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": doc_b,
                    "group_id": supersedes_group,
                    "version_rank": 2,
                    "linked_at": datetime(2024, 2, 1),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": doc_c,
                    "group_id": supersedes_group,
                    "version_rank": 3,
                    "linked_at": datetime(2025, 2, 1),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": periodic_doc[0],
                    "group_id": periodic_group,
                    "version_rank": 1,
                    "linked_at": datetime(2023, 6, 3),
                },
                {
                    "workspace_id": ws_id,
                    "document_id": periodic_doc[1],
                    "group_id": periodic_group,
                    "version_rank": 2,
                    "linked_at": datetime(2023, 12, 2),
                },
            ],
        )

    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            migration.upgrade()

    with engine.connect() as conn:
        columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(document_version_members)")
        }
        assert {"valid_from", "valid_to", "superseded_at"} <= columns
        profile_indexes = {
            row[1] for row in conn.exec_driver_sql("PRAGMA index_list(document_profiles)")
        }
        assert "ix_document_profiles_effective_date" in profile_indexes
        member_indexes = {
            row[1] for row in conn.exec_driver_sql("PRAGMA index_list(document_version_members)")
        }
        assert "ix_document_version_members_workspace_validity" in member_indexes

        rows = conn.exec_driver_sql(
            "SELECT document_id, valid_from, valid_to, superseded_at"
            " FROM document_version_members WHERE group_id = ? ORDER BY version_rank",
            (supersedes_group.hex,),
        ).all()
        assert [row[1] for row in rows] == ["2024-01-01", "2024-06-01", "2025-01-15"]
        assert [row[2] for row in rows] == ["2024-06-01", "2025-01-15", None]
        assert rows[0][3] is not None
        assert rows[1][3] is not None
        assert rows[2][3] is None

        periodic_rows = conn.exec_driver_sql(
            "SELECT document_id, valid_from, valid_to, superseded_at"
            " FROM document_version_members WHERE group_id = ? ORDER BY version_rank",
            (periodic_group.hex,),
        ).all()
        assert [row[1] for row in periodic_rows] == ["2023-06-01", "2023-12-01"]
        assert all(row[2] is None and row[3] is None for row in periodic_rows)

        normalized = conn.exec_driver_sql(
            "SELECT effective_date FROM document_profiles WHERE document_id = ?",
            (doc_a.hex,),
        ).scalar_one()
        assert normalized == "2024-01-01"
        untouched = conn.exec_driver_sql(
            "SELECT effective_date FROM document_profiles WHERE document_id = ?",
            (doc_b.hex,),
        ).scalar_one()
        assert untouched == "Q1 2025"

    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            migration.downgrade()

    with engine.connect() as conn:
        columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(document_version_members)")
        }
        assert not ({"valid_from", "valid_to", "superseded_at"} & columns)
        pointer_indexes = {
            row[1] for row in conn.exec_driver_sql("PRAGMA index_list(document_profiles)")
        }
        assert "ix_document_profiles_effective_date" not in pointer_indexes
        member_indexes = {
            row[1] for row in conn.exec_driver_sql("PRAGMA index_list(document_version_members)")
        }
        assert "ix_document_version_members_workspace_validity" not in member_indexes

    engine.dispose()


# ---------------------------------------------------------------------------
# Chronological ordering of out-of-order uploads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Q1 FY2027", (2027, 3)),
        ("Q2 FY2027", (2027, 6)),
        ("Q3 FY2027", (2027, 9)),
        ("Q4 FY 2027", (2027, 12)),
        ("Q1FY2027", (2027, 3)),
        ("FY2026", (2026, 12)),
        ("FY2027 Q1", (2027, 3)),
        ("FY2028-Q2", (2028, 6)),
        ("2027-Q4", (2027, 12)),
        ("Q2 2027", (2027, 6)),
        ("2027 Q2", (2027, 6)),
        ("H1 FY2027", (2027, 6)),
        ("H2 2027", (2027, 12)),
        ("FY2027 H2", (2027, 12)),
        ("2027-H1", (2027, 6)),
        ("2027-06", (2027, 6)),
        ("June 2027", (2027, 6)),
        ("FY 2027", (2027, 12)),
        ("2027", (2027, 12)),
        ("NVIDIA annual filing", None),
        (None, None),
    ],
)
def test_parse_period_key_recognizes_fiscal_periods(
    text: str | None, expected: tuple[int, int] | None
) -> None:
    assert _parse_period_key(text) == expected


def test_filename_stem_ignores_fiscal_quarter_markers() -> None:
    q1 = _stripped_filename_stem("NVIDIA-10-Q-Q1-FY2027.pdf")
    q3 = _stripped_filename_stem("NVIDIA 10-Q Q3 FY2027.pdf")
    quarter_first = _stripped_filename_stem("NVIDIA-10-Q-2027-Q1.pdf")

    assert q1 == q3 == quarter_first == "nvidia 10 q"


def _candidate(
    *,
    document_id: UUID,
    filename: str,
    created_at: datetime,
    period_label: str | None = None,
    effective_date: str | None = None,
    version_label: str | None = None,
) -> _CandidateDoc:
    return _CandidateDoc(
        document_id=document_id,
        filename=filename,
        created_at=created_at,
        profile=DocumentProfile(
            document_id=document_id,
            doc_category="financial_report",
            period_label=period_label,
            effective_date=effective_date,
            version_label=version_label,
            search_text="",
        ),
    )


def test_pick_newer_document_prefers_period_chronology_over_upload_time() -> None:
    q1_id, q2_id = uuid4(), uuid4()
    q2 = _candidate(
        document_id=q2_id,
        filename="NVIDIA-10-Q-Q2-FY2027.pdf",
        created_at=datetime(2026, 8, 1, tzinfo=UTC),
        period_label="Q2 FY2027",
        effective_date="2026-07-26",
    )
    q1 = _candidate(
        document_id=q1_id,
        filename="NVIDIA-10-Q-Q1-FY2027.pdf",
        created_at=datetime(2026, 11, 2, tzinfo=UTC),
        period_label="Q1 FY2027",
    )

    assert _pick_newer_document(q1, q2) == q2_id
    assert _pick_newer_document(q2, q1) == q2_id


def test_document_chronology_key_orders_fiscal_filings_oldest_first() -> None:
    created = datetime(2026, 11, 2, tzinfo=UTC)
    keys = [
        document_chronology_key(
            effective_date=effective_date,
            period_label=period_label,
            version_label=None,
            filename=filename,
            created_at=created,
            document_id=uuid4(),
        )
        for filename, period_label, effective_date in [
            ("NVIDIA-10-K-FY2026.pdf", "FY2026", None),
            ("NVIDIA-10-Q-Q1-FY2027.pdf", "Q1 FY2027", None),
            ("NVIDIA-10-Q-Q2-FY2027.pdf", "Q2 FY2027", "2026-07-26"),
            ("NVIDIA-10-Q-Q3-FY2027.pdf", "Q3 FY2027", None),
        ]
    ]

    assert keys == sorted(keys)
    assert [key[0] for key in keys] == [
        date(2026, 12, 31),
        date(2027, 3, 31),
        date(2027, 6, 30),
        date(2027, 9, 30),
    ]


async def test_out_of_order_linking_orders_filings_by_chronology(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        fy2026 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-K-FY2026.pdf",
            title="NVIDIA Form 10-K",
            doc_category="financial_report",
            period_label="FY2026",
        )
        q2_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q2-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q2 FY2027",
            effective_date="2026-07-26",
        )
        q1_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q1-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q1 FY2027",
        )
        q3_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q3-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q3 FY2027",
        )
        # Upload order deliberately disagrees with fiscal chronology.
        for offset, document_id in enumerate([q1_fy2027, fy2026, q2_fy2027, q3_fy2027]):
            link = await session.get(DocumentWorkspace, (ws_id, document_id))
            assert link is not None
            link.created_at = datetime(2026, 11, 1 + offset, tzinfo=UTC)
        await session.commit()

        group = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q2_fy2027,
            older_document_id=fy2026,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
            actor_user_id=entities.user.id,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q1_fy2027,
            older_document_id=fy2026,
            actor_user_id=entities.user.id,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q3_fy2027,
            older_document_id=q2_fy2027,
            actor_user_id=entities.user.id,
        )
        group_id = group.id

    async with db_session_factory() as session:
        detail, _ = await load_document_version_detail(
            session, workspace_id=ws_id, document_id=q1_fy2027
        )
        assert detail is not None
        assert [member.document_id for member in detail.members] == [
            fy2026,
            q1_fy2027,
            q2_fy2027,
            q3_fy2027,
        ]
        assert [member.version_rank for member in detail.members] == [1, 2, 3, 4]
        assert detail.members[-1].document_id == q3_fy2027
        assert detail.members[-1].is_latest is True

        members = await _load_group_members(session, workspace_id=ws_id, group_id=group_id)
        # valid_from falls back to the period end when effective_date is absent.
        assert members[fy2026].valid_from == date(2026, 12, 31)
        assert members[q1_fy2027].valid_from == date(2027, 3, 31)
        assert members[q2_fy2027].valid_from == date(2026, 7, 26)
        assert members[q3_fy2027].valid_from == date(2027, 9, 30)


async def test_update_version_group_sorts_members_chronologically(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        fy2026 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-K-FY2026.pdf",
            title="NVIDIA Form 10-K",
            doc_category="financial_report",
            period_label="FY2026",
        )
        q2_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q2-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q2 FY2027",
        )
        q1_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q1-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q1 FY2027",
        )
        group = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q2_fy2027,
            older_document_id=fy2026,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
            actor_user_id=entities.user.id,
        )
        # The user explicitly claims Q1 supersedes Q2; the pair constraint wins
        # over chronology, leaving the group out of chronological order.
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q1_fy2027,
            older_document_id=q2_fy2027,
            actor_user_id=entities.user.id,
        )
        group_id = group.id
        detail, _ = await load_document_version_detail(
            session, workspace_id=ws_id, document_id=fy2026
        )
        assert detail is not None
        assert [member.document_id for member in detail.members] == [
            fy2026,
            q2_fy2027,
            q1_fy2027,
        ]

        await update_version_group(
            session,
            workspace_id=ws_id,
            group_id=group_id,
            sort_by="chronological",
        )

    async with db_session_factory() as session:
        detail, _ = await load_document_version_detail(
            session, workspace_id=ws_id, document_id=fy2026
        )
        assert detail is not None
        assert [member.document_id for member in detail.members] == [
            fy2026,
            q1_fy2027,
            q2_fy2027,
        ]
        assert [member.version_rank for member in detail.members] == [1, 2, 3]
        assert [member.is_latest for member in detail.members] == [False, False, True]

        with pytest.raises(AppError) as conflict:
            await update_version_group(
                session,
                workspace_id=ws_id,
                group_id=group_id,
                member_order=[fy2026, q1_fy2027, q2_fy2027],
                sort_by="chronological",
            )
        assert conflict.value.status_code == 422

        with pytest.raises(AppError) as invalid:
            await update_version_group(
                session,
                workspace_id=ws_id,
                group_id=group_id,
                sort_by="alphabetical",
            )
        assert invalid.value.status_code == 422


# ---------------------------------------------------------------------------
# Editable chronology fields (PATCH /documents/{id}/profile)
# ---------------------------------------------------------------------------


async def test_patch_document_profile_updates_dates_and_recomputes_valid_from(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        q2_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q2-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q2 FY2027",
        )
        q3_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q3-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q3 FY2027",
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q3_fy2027,
            older_document_id=q2_fy2027,
            relation_kind=VERSION_RELATION_SUPERSEDES,
            actor_user_id=entities.user.id,
        )

    url = f"/v1/workspaces/{ws_id}/documents/{q2_fy2027}/profile"
    patched = await client.patch(
        url,
        headers=auth_headers,
        json={"effective_date": " 2027-06-30T00:00:00Z ", "period_label": " Q2 FY2027 "},
    )
    assert patched.status_code == 200, patched.text
    payload = patched.json()
    assert payload["profile"]["effective_date"] == "2027-06-30"
    assert payload["profile"]["period_label"] == "Q2 FY2027"
    members = payload["group"]["members"]
    assert [member["document_id"] for member in members] == [str(q2_fy2027), str(q3_fy2027)]
    assert members[0]["valid_from"] == "2027-06-30"
    assert members[0]["valid_to"] == "2027-09-30"
    assert members[1]["valid_from"] == "2027-09-30"

    cleared = await client.patch(
        url,
        headers=auth_headers,
        json={"effective_date": "", "period_label": None},
    )
    assert cleared.status_code == 200, cleared.text
    cleared_payload = cleared.json()
    assert cleared_payload["profile"]["effective_date"] is None
    assert cleared_payload["profile"]["period_label"] is None
    # With both fields cleared, valid_from falls back to the upload day.
    assert cleared_payload["group"]["members"][0]["valid_from"] is not None

    invalid = await client.patch(
        url,
        headers=auth_headers,
        json={"effective_date": "Q1 FY2027"},
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "invalid_effective_date"

    period_only = await client.patch(
        url,
        headers=auth_headers,
        json={"period_label": "Q1 FY2027"},
    )
    assert period_only.status_code == 200, period_only.text
    # period_label drives valid_from even with no effective_date.
    assert period_only.json()["group"]["members"][0]["valid_from"] == "2027-03-31"


async def test_patch_version_group_chronological_sort_endpoint(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    async with db_session_factory() as session:
        fy2026 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-K-FY2026.pdf",
            title="NVIDIA Form 10-K",
            doc_category="financial_report",
            period_label="FY2026",
        )
        q2_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q2-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q2 FY2027",
        )
        q1_fy2027 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVIDIA-10-Q-Q1-FY2027.pdf",
            title="NVIDIA Form 10-Q",
            doc_category="financial_report",
            period_label="Q1 FY2027",
        )
        group = await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q2_fy2027,
            older_document_id=fy2026,
            relation_kind=VERSION_RELATION_PERIODIC_SERIES,
            actor_user_id=entities.user.id,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=q1_fy2027,
            older_document_id=q2_fy2027,
            actor_user_id=entities.user.id,
        )
        group_id = group.id

    url = f"/v1/workspaces/{ws_id}/documents/version-groups/{group_id}"
    sorted_resp = await client.patch(
        url,
        headers=auth_headers,
        json={"sort_by": "chronological"},
    )
    assert sorted_resp.status_code == 200, sorted_resp.text
    members = sorted_resp.json()["members"]
    assert [member["document_id"] for member in members] == [
        str(fy2026),
        str(q1_fy2027),
        str(q2_fy2027),
    ]
    assert [member["is_latest"] for member in members] == [False, False, True]

    conflict = await client.patch(
        url,
        headers=auth_headers,
        json={
            "sort_by": "chronological",
            "member_order": [str(fy2026), str(q1_fy2027), str(q2_fy2027)],
        },
    )
    assert conflict.status_code == 422
    assert conflict.json()["code"] == "conflicting_group_order"


async def test_patch_document_profile_creates_the_profile_row(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.legal.id
    document_id = uuid4()
    async with db_session_factory() as session:
        session.add(
            Document(
                id=document_id,
                origin_workspace_id=ws_id,
                original_filename="Bare_Filing.pdf",
                detected_media_type="application/pdf",
                size_bytes=1024,
                sha256=uuid4().hex + uuid4().hex,
                bucket="raw",
                object_key=f"raw/{document_id}",
                created_by_user_id=entities.user.id,
            )
        )
        session.add(
            DocumentWorkspace(
                workspace_id=ws_id,
                document_id=document_id,
                filename="Bare_Filing.pdf",
                created_by_user_id=entities.user.id,
            )
        )
        await session.commit()
        assert await session.get(DocumentProfile, document_id) is None

    response = await client.patch(
        f"/v1/workspaces/{ws_id}/documents/{document_id}/profile",
        headers=auth_headers,
        json={"effective_date": "2027-01-31", "period_label": "Q4 FY2026"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["profile"]["effective_date"] == "2027-01-31"
    assert payload["profile"]["period_label"] == "Q4 FY2026"
    assert payload["profile"]["status"] == "basic"
