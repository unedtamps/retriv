"""Bitemporal ``as_of`` filtering across retrieval, text search, and document search.

The whole scenario runs against a real SQLite database built from the app
models. The raw SQL visibility fragment that ``SEARCH_VECTORS`` splices in is
also executed directly here, so the PostgreSQL statement's predicate is proven
on SQLite even though the pgvector operator itself cannot run.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Boolean, Date, String, Uuid, bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.db.models import (
    Document,
    DocumentChunk,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentWorkspace,
    ProcessingRun,
)
from app.documents.search import find_documents
from app.documents.version_temporal import resolve_member_valid_from
from app.documents.versions import link_document_versions
from app.retrieval.context import _LINK_VISIBILITY_SQL, ContextRetriever
from tests.conftest import SeededEntities

V1_FROM = date(2026, 6, 28)
V1_TO = date(2026, 7, 2)
V2_FROM = date(2026, 7, 2)
V2_TO = date(2026, 7, 7)
V3_FROM = date(2026, 7, 7)


@dataclass(frozen=True)
class SeededDocument:
    document_id: UUID
    chunk_id: UUID
    run_id: UUID
    filename: str


@dataclass(frozen=True)
class Scenario:
    workspace_id: UUID
    v1: SeededDocument
    v2: SeededDocument
    v3: SeededDocument
    future: SeededDocument
    undated: SeededDocument
    non_iso: SeededDocument


async def _seed_document(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    user_id: UUID,
    filename: str,
    text: str,
    effective_date: str | None = None,
) -> SeededDocument:
    document = Document(
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type="application/pdf",
        size_bytes=10,
        sha256=uuid4().hex * 2,
        bucket="raw-documents",
        object_key=f"raw-documents/{uuid4()}",
        created_by_user_id=user_id,
    )
    session.add(document)
    await session.flush()
    session.add(
        DocumentWorkspace(
            workspace_id=workspace_id,
            document_id=document.id,
            filename=filename,
            created_by_user_id=user_id,
        )
    )
    run = ProcessingRun(
        document_id=document.id,
        origin_workspace_id=workspace_id,
        job_kind="extract",
        pipeline_version="test",
        status="ready",
    )
    session.add(run)
    await session.flush()
    document.active_processing_run_id = run.id
    section_path = ["Bitemporal Clause"]
    chunk = DocumentChunk(
        origin_workspace_id=workspace_id,
        document_id=document.id,
        processing_run_id=run.id,
        ordinal=0,
        text=text,
        token_count=len(text.split()),
        section_path=section_path,
        section_key="bitemporal-clause",
        page_numbers=[1],
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
    )
    session.add(chunk)
    if effective_date is not None:
        session.add(
            DocumentProfile(
                document_id=document.id,
                effective_date=effective_date,
                search_text=f"{filename} {text}",
            )
        )
    await session.flush()
    return SeededDocument(
        document_id=document.id,
        chunk_id=chunk.id,
        run_id=run.id,
        filename=filename,
    )


async def _seed_scenario(session: AsyncSession, entities: SeededEntities) -> Scenario:
    workspace_id = entities.finance.id
    user_id = entities.user.id
    v1 = await _seed_document(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        filename="bitemporal-policy-v1.pdf",
        text="Bitemporal clause: leave entitlement is twelve days.",
    )
    v2 = await _seed_document(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        filename="bitemporal-policy-v2.pdf",
        text="Bitemporal clause: leave entitlement is fifteen days.",
    )
    v3 = await _seed_document(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        filename="bitemporal-policy-v3.pdf",
        text="Bitemporal clause: leave entitlement is eighteen days.",
    )
    future = await _seed_document(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        filename="bitemporal-single-future.pdf",
        text="Bitemporal clause from a single future filing.",
        effective_date="2026-07-10",
    )
    undated = await _seed_document(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        filename="bitemporal-single-undated.pdf",
        text="Bitemporal clause from an undated filing.",
    )
    non_iso = await _seed_document(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        filename="bitemporal-single-quarter.pdf",
        text="Bitemporal clause from a quarterly filing.",
        effective_date="Q1 2026",
    )

    group = DocumentVersionGroup(
        workspace_id=workspace_id,
        name="Bitemporal Leave Policy",
        relation_kind="supersedes",
    )
    session.add(group)
    await session.flush()
    now = datetime.now(UTC)
    session.add_all(
        [
            DocumentVersionMember(
                workspace_id=workspace_id,
                document_id=v1.document_id,
                group_id=group.id,
                version_rank=1,
                is_latest=False,
                valid_from=V1_FROM,
                valid_to=V1_TO,
                linked_at=now,
            ),
            DocumentVersionMember(
                workspace_id=workspace_id,
                document_id=v2.document_id,
                group_id=group.id,
                version_rank=2,
                is_latest=False,
                valid_from=V2_FROM,
                valid_to=V2_TO,
                linked_at=now,
            ),
            DocumentVersionMember(
                workspace_id=workspace_id,
                document_id=v3.document_id,
                group_id=group.id,
                version_rank=3,
                is_latest=True,
                valid_from=V3_FROM,
                valid_to=None,
                linked_at=now,
            ),
        ]
    )
    await session.flush()
    return Scenario(
        workspace_id=workspace_id,
        v1=v1,
        v2=v2,
        v3=v3,
        future=future,
        undated=undated,
        non_iso=non_iso,
    )


@pytest_asyncio.fixture
async def scenario(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> Scenario:
    async with db_session_factory() as session, session.begin():
        return await _seed_scenario(session, entities)


@pytest_asyncio.fixture
async def retriever(settings: Any, db_engine: AsyncEngine) -> Any:
    instance = ContextRetriever(settings, db_engine)
    try:
        yield instance
    finally:
        await instance.aclose()


async def _search(retriever: ContextRetriever, scenario: Scenario, **kwargs: Any) -> list[Any]:
    return await retriever.search_text("Bitemporal clause", [scenario.workspace_id], 20, **kwargs)


def _version_hits(scenario: Scenario, hits: list[Any]) -> list[UUID]:
    version_ids = {
        scenario.v1.document_id,
        scenario.v2.document_id,
        scenario.v3.document_id,
    }
    return [source.document_id for source in hits if source.document_id in version_ids]


async def test_as_of_keeps_only_the_version_active_that_day(
    retriever: ContextRetriever, scenario: Scenario
) -> None:
    hits = await _search(retriever, scenario, as_of=date(2026, 7, 5))

    assert _version_hits(scenario, hits) == [scenario.v2.document_id]
    v2 = next(source for source in hits if source.document_id == scenario.v2.document_id)
    assert v2.temporal_status == "ACTIVE @ 2026-07-05"
    assert v2.valid_from == V2_FROM
    assert v2.valid_to == V2_TO


async def test_as_of_boundary_excludes_a_version_retired_that_day(
    retriever: ContextRetriever, scenario: Scenario
) -> None:
    # V1's half-open interval ends exactly on 2026-07-02, so it is retired.
    hits = await _search(retriever, scenario, as_of=date(2026, 7, 2))

    assert _version_hits(scenario, hits) == [scenario.v2.document_id]


async def test_as_of_after_the_last_transition_returns_v3(
    retriever: ContextRetriever, scenario: Scenario
) -> None:
    hits = await _search(retriever, scenario, as_of=date(2026, 7, 7))

    assert _version_hits(scenario, hits) == [scenario.v3.document_id]
    v3 = next(source for source in hits if source.document_id == scenario.v3.document_id)
    assert v3.temporal_status == "ACTIVE @ 2026-07-07"


async def test_as_of_before_the_first_version_returns_nothing(
    retriever: ContextRetriever, scenario: Scenario
) -> None:
    hits = await _search(retriever, scenario, as_of=date(2026, 6, 1))

    assert _version_hits(scenario, hits) == []


async def test_as_of_beats_include_superseded_and_document_id(
    retriever: ContextRetriever, scenario: Scenario
) -> None:
    widened = await _search(retriever, scenario, as_of=date(2026, 7, 5), include_superseded=True)
    pinned = await _search(
        retriever,
        scenario,
        as_of=date(2026, 7, 5),
        document_id=scenario.v1.document_id,
    )

    assert _version_hits(scenario, widened) == [scenario.v2.document_id]
    assert pinned == [], "a retired version stays hidden even when named directly"


async def test_ungrouped_documents_respect_iso_effective_date_only(
    retriever: ContextRetriever, scenario: Scenario
) -> None:
    at_july_fifth = await _search(retriever, scenario, as_of=date(2026, 7, 5))
    at_july_tenth = await _search(retriever, scenario, as_of=date(2026, 7, 10))
    ids_july_fifth = {source.document_id for source in at_july_fifth}
    ids_july_tenth = {source.document_id for source in at_july_tenth}

    assert scenario.future.document_id not in ids_july_fifth
    assert scenario.future.document_id in ids_july_tenth
    assert scenario.undated.document_id in ids_july_fifth
    assert scenario.non_iso.document_id in ids_july_fifth


async def test_default_calls_are_unchanged(retriever: ContextRetriever, scenario: Scenario) -> None:
    default_hits = await _search(retriever, scenario)
    all_hits = await _search(retriever, scenario, include_superseded=True)

    assert _version_hits(scenario, default_hits) == [scenario.v3.document_id]
    assert set(_version_hits(scenario, all_hits)) == {
        scenario.v1.document_id,
        scenario.v2.document_id,
        scenario.v3.document_id,
    }
    assert all(source.temporal_status is None for source in all_hits)


async def test_find_documents_as_of_filters_and_attaches_temporal_signal(
    db_session_factory: async_sessionmaker[AsyncSession], scenario: Scenario
) -> None:
    async with db_session_factory() as session:
        at_july_fifth, total_fifth = await find_documents(
            session,
            [scenario.workspace_id],
            pattern="bitemporal",
            limit=50,
            as_of=date(2026, 7, 5),
        )
        at_july_tenth, _ = await find_documents(
            session,
            [scenario.workspace_id],
            pattern="bitemporal",
            limit=50,
            as_of=date(2026, 7, 10),
        )
        before_all, total_before = await find_documents(
            session,
            [scenario.workspace_id],
            pattern="bitemporal-policy",
            limit=50,
            as_of=date(2026, 6, 1),
        )

    by_id = {item.document_id: item for item in at_july_fifth}
    assert scenario.v1.document_id not in by_id
    assert scenario.v3.document_id not in by_id
    assert scenario.future.document_id not in by_id
    assert scenario.v2.document_id in by_id
    assert scenario.undated.document_id in by_id
    assert scenario.non_iso.document_id in by_id
    v2_summary = by_id[scenario.v2.document_id]
    assert v2_summary.version_signal is not None
    assert v2_summary.version_signal.temporal_status == "ACTIVE @ 2026-07-05"
    assert v2_summary.version_signal.valid_from == V2_FROM
    assert total_fifth >= 3

    assert scenario.future.document_id in {item.document_id for item in at_july_tenth}
    assert before_all == []
    assert total_before == 0


async def test_find_documents_as_of_beats_include_superseded(
    db_session_factory: async_sessionmaker[AsyncSession], scenario: Scenario
) -> None:
    async with db_session_factory() as session:
        items, _ = await find_documents(
            session,
            [scenario.workspace_id],
            pattern="bitemporal-policy",
            limit=50,
            include_superseded=True,
            as_of=date(2026, 7, 5),
        )

    assert [item.document_id for item in items] == [scenario.v2.document_id]


async def _raw_visibility(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    as_of: date | None,
    include_superseded: bool = False,
) -> set[UUID]:
    statement = text(
        "SELECT link.document_id FROM document_workspaces AS link "
        "WHERE link.workspace_id = :workspace_id AND link.deleted_at IS NULL "
        f"AND {_LINK_VISIBILITY_SQL}"
    ).bindparams(
        bindparam("workspace_id", type_=Uuid(as_uuid=True)),
        bindparam("as_of", type_=Date()),
        bindparam("as_of_iso", type_=String()),
        bindparam("include_superseded", type_=Boolean()),
    )
    rows = await session.execute(
        statement,
        {
            "workspace_id": workspace_id,
            "as_of": as_of,
            "as_of_iso": as_of.isoformat() if as_of is not None else None,
            "include_superseded": include_superseded,
        },
    )
    return {UUID(str(row[0])) for row in rows}


@pytest.mark.parametrize(
    ("as_of", "expected_versions"),
    [
        (date(2026, 6, 1), set()),
        (date(2026, 6, 28), {"v1"}),
        (date(2026, 7, 1), {"v1"}),
        (date(2026, 7, 2), {"v2"}),
        (date(2026, 7, 5), {"v2"}),
        (date(2026, 7, 6), {"v2"}),
        (date(2026, 7, 7), {"v3"}),
        (date(2026, 7, 20), {"v3"}),
    ],
)
async def test_raw_visibility_sql_matches_half_open_intervals(
    db_session_factory: async_sessionmaker[AsyncSession],
    scenario: Scenario,
    as_of: date,
    expected_versions: set[str],
) -> None:
    expected = {getattr(scenario, name).document_id for name in expected_versions}
    async with db_session_factory() as session:
        visible = await _raw_visibility(session, workspace_id=scenario.workspace_id, as_of=as_of)
        widened = await _raw_visibility(
            session,
            workspace_id=scenario.workspace_id,
            as_of=as_of,
            include_superseded=True,
        )

    version_ids = {scenario.v1.document_id, scenario.v2.document_id, scenario.v3.document_id}
    assert visible & version_ids == expected
    assert widened & version_ids == expected, "as_of ignores include_superseded"


async def test_raw_visibility_without_as_of_keeps_the_old_rule(
    db_session_factory: async_sessionmaker[AsyncSession], scenario: Scenario
) -> None:
    async with db_session_factory() as session:
        visible = await _raw_visibility(session, workspace_id=scenario.workspace_id, as_of=None)
        widened = await _raw_visibility(
            session,
            workspace_id=scenario.workspace_id,
            as_of=None,
            include_superseded=True,
        )

    version_ids = {scenario.v1.document_id, scenario.v2.document_id, scenario.v3.document_id}
    assert visible & version_ids == {scenario.v3.document_id}
    assert widened & version_ids == version_ids


class _RecordingResult:
    def mappings(self) -> list[object]:
        return []


class _RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    async def execute(
        self, statement: object, parameters: dict[str, object] | None = None
    ) -> _RecordingResult:
        self.calls.append((str(statement), parameters))
        return _RecordingResult()

    async def __aenter__(self) -> "_RecordingSession":
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


async def test_vector_fetch_binds_as_of_and_iso(settings: Any, db_engine: AsyncEngine) -> None:
    retriever = ContextRetriever(settings, db_engine)
    session = _RecordingSession()
    retriever._sessions = lambda: session  # type: ignore[assignment]
    retriever._is_postgres = False
    try:
        await retriever._fetch_vector_rows(
            [0.1, 0.2],
            [uuid4()],
            5,
            document_id=None,
            as_of=date(2026, 7, 5),
        )
    finally:
        await retriever.aclose()

    assert len(session.calls) == 1
    _sql, params = session.calls[0]
    assert params is not None
    assert params["as_of"] == date(2026, 7, 5)
    assert params["as_of_iso"] == "2026-07-05"
    assert params["include_superseded"] is False


async def test_retrieve_threads_as_of_and_attaches_temporal_status(
    settings: Any,
    db_engine: AsyncEngine,
    scenario: Scenario,
) -> None:
    retriever = ContextRetriever(
        settings.model_copy(update={"section_expand_chunks": 0}), db_engine
    )
    captured: list[date | None] = []
    text_value = "Bitemporal clause: leave entitlement is fifteen days."
    row = {
        "score": 0.9,
        "workspace_id": scenario.workspace_id,
        "document_id": scenario.v2.document_id,
        "processing_run_id": scenario.v2.run_id,
        "chunk_id": scenario.v2.chunk_id,
        "ordinal": 0,
        "text": text_value,
        "token_count": len(text_value.split()),
        "content_hash": hashlib.sha256(text_value.encode()).hexdigest(),
        "section_path": ["Bitemporal Clause"],
        "section_key": "bitemporal-clause",
        "is_heading_only": False,
        "page_numbers": [1],
        "filename": scenario.v2.filename,
    }

    async def fake_fetch(
        _vector: list[float],
        _workspace_ids: list[UUID],
        _limit: int,
        *,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[dict[str, object]]:
        del document_id, include_superseded
        captured.append(as_of)
        return [row]

    retriever._fetch_vector_rows = fake_fetch  # type: ignore[assignment]

    async def fake_embed(_query: str) -> list[float]:
        return [0.1, 0.2]

    retriever._embed_query = fake_embed  # type: ignore[assignment]
    try:
        sources = await retriever.retrieve(
            "leave entitlement",
            [scenario.workspace_id],
            5,
            as_of=date(2026, 7, 5),
            include_superseded=True,
            document_id=scenario.v1.document_id,
        )
    finally:
        await retriever.aclose()

    assert captured == [date(2026, 7, 5)]
    assert [source.document_id for source in sources] == [scenario.v2.document_id]
    assert sources[0].temporal_status == "ACTIVE @ 2026-07-05"


async def test_invalid_as_of_is_rejected(retriever: ContextRetriever, scenario: Scenario) -> None:
    with pytest.raises(ValueError, match="as_of"):
        await _search(retriever, scenario, as_of="2026-13-40")


# ---------------------------------------------------------------------------
# Period-label fallback for ``valid_from``
# ---------------------------------------------------------------------------


def test_resolve_member_valid_from_falls_back_to_the_period_end() -> None:
    created = datetime(2026, 11, 2, 10, tzinfo=UTC)
    linked = datetime(2026, 11, 3, 10, tzinfo=UTC)

    assert resolve_member_valid_from(
        effective_date=None, period_label="Q1 FY2027", created_at=created, linked_at=linked
    ) == date(2027, 3, 31)
    assert resolve_member_valid_from(
        effective_date=None, period_label="FY2026", created_at=created, linked_at=linked
    ) == date(2026, 12, 31)
    # An explicit effective date still outranks the period label.
    assert resolve_member_valid_from(
        effective_date="2027-05-15",
        period_label="Q1 FY2027",
        created_at=created,
        linked_at=linked,
    ) == date(2027, 5, 15)
    # A year in the filename alone must never outrank when the file arrived.
    assert (
        resolve_member_valid_from(
            effective_date=None,
            period_label=None,
            filename="policy-2025.pdf",
            created_at=created,
            linked_at=linked,
        )
        == created.date()
    )


async def test_period_labels_drive_validity_intervals_for_as_of_queries(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    """Fiscal label alone sets ``valid_from``, so ``as_of`` honours filing order."""
    workspace_id = entities.finance.id
    async with db_session_factory() as session, session.begin():
        q1 = await _seed_document(
            session,
            workspace_id=workspace_id,
            user_id=entities.user.id,
            filename="nvidia-10-q-q1-fy2027.pdf",
            text="Bitemporal clause: first quarter filing.",
        )
        q2 = await _seed_document(
            session,
            workspace_id=workspace_id,
            user_id=entities.user.id,
            filename="nvidia-10-q-q2-fy2027.pdf",
            text="Bitemporal clause: second quarter filing.",
        )
        session.add_all(
            [
                DocumentProfile(
                    document_id=q1.document_id,
                    period_label="Q1 FY2027",
                    search_text="nvidia-10-q-q1-fy2027.pdf",
                ),
                DocumentProfile(
                    document_id=q2.document_id,
                    period_label="Q2 FY2027",
                    search_text="nvidia-10-q-q2-fy2027.pdf",
                ),
            ]
        )
        await session.flush()
        group = await link_document_versions(
            session,
            workspace_id=workspace_id,
            newer_document_id=q2.document_id,
            older_document_id=q1.document_id,
            relation_kind="supersedes",
            actor_user_id=entities.user.id,
            commit=False,
        )
        group_id = group.id

    async with db_session_factory() as session:
        members = {
            member.document_id: member
            for member in (
                await session.scalars(
                    select(DocumentVersionMember).where(DocumentVersionMember.group_id == group_id)
                )
            ).all()
        }
    assert members[q1.document_id].valid_from == date(2027, 3, 31)
    assert members[q1.document_id].valid_to == date(2027, 6, 30)
    assert members[q2.document_id].valid_from == date(2027, 6, 30)

    async with db_session_factory() as session:
        # Well before either filing period: neither is current yet, even though
        # both rows already existed in the workspace.
        before_any, _ = await find_documents(
            session,
            [workspace_id],
            pattern="nvidia-10-q",
            limit=50,
            as_of=date(2026, 12, 1),
        )
        during_q1, _ = await find_documents(
            session,
            [workspace_id],
            pattern="nvidia-10-q",
            limit=50,
            as_of=date(2027, 4, 15),
        )
        during_q2, _ = await find_documents(
            session,
            [workspace_id],
            pattern="nvidia-10-q",
            limit=50,
            as_of=date(2027, 7, 15),
        )

    assert before_any == []
    assert [item.document_id for item in during_q1] == [q1.document_id]
    assert [item.document_id for item in during_q2] == [q2.document_id]
