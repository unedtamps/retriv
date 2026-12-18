"""Certified abstention signals and structured metadata filters.

The scenarios run against a real SQLite database built from the app models.
Vector search is stubbed at ``_fetch_vector_rows`` (its pgvector statement only
runs on PostgreSQL), while the floor comparison, abstention certification,
filter resolution and lexical search all run for real.
"""

import hashlib
from dataclasses import dataclass
from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    Document,
    DocumentChunk,
    DocumentEntity,
    DocumentProfile,
    DocumentWorkspace,
    ProcessingRun,
    WorkspaceEntity,
)
from app.documents.filters import (
    build_document_filter,
    normalize_document_number,
    resolve_filtered_document_ids,
)
from app.documents.search import find_documents
from app.retrieval.context import ContextRetriever, RetrievalUnavailable
from app.retrieval.schemas import RetrievalOutcome
from tests.conftest import SeededEntities


@dataclass(frozen=True)
class SeededDoc:
    document_id: UUID
    chunk_id: UUID
    run_id: UUID
    filename: str
    text: str
    content_hash: str


async def _seed_document(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    user_id: UUID,
    filename: str,
    text: str,
    doc_category: str = "other",
    document_number: str | None = None,
    effective_date: str | None = None,
    primary_entities: list[dict[str, Any]] | None = None,
    counterparties: list[dict[str, Any]] | None = None,
) -> SeededDoc:
    document = Document(
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type="application/pdf",
        size_bytes=len(text),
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
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    chunk = DocumentChunk(
        origin_workspace_id=workspace_id,
        document_id=document.id,
        processing_run_id=run.id,
        ordinal=0,
        text=text,
        token_count=len(text.split()),
        section_path=["Body"],
        section_key="body",
        page_numbers=[1],
        content_hash=content_hash,
    )
    session.add(chunk)
    session.add(
        DocumentProfile(
            document_id=document.id,
            doc_category=doc_category,
            document_number=document_number,
            effective_date=effective_date,
            primary_entities=primary_entities or [],
            counterparties=counterparties or [],
            search_text=f"{filename} {text}",
        )
    )
    await session.flush()
    return SeededDoc(
        document_id=document.id,
        chunk_id=chunk.id,
        run_id=run.id,
        filename=filename,
        text=text,
        content_hash=content_hash,
    )


def _match_row(seed: SeededDoc, workspace_id: UUID, score: float) -> dict[str, object]:
    return {
        "score": score,
        "workspace_id": workspace_id,
        "document_id": seed.document_id,
        "processing_run_id": seed.run_id,
        "chunk_id": seed.chunk_id,
        "ordinal": 0,
        "text": seed.text,
        "token_count": len(seed.text.split()),
        "content_hash": seed.content_hash,
        "section_path": ["Body"],
        "section_key": "body",
        "is_heading_only": False,
        "page_numbers": [1],
        "filename": seed.filename,
    }


async def _stub_rows(
    retriever: ContextRetriever, rows: list[dict[str, object]]
) -> list[list[float]]:
    """Make the retriever serve ``rows`` and record embed calls."""
    embedded: list[list[float]] = []

    async def fake_embed(_query: str) -> list[float]:
        embedded.append([0.1, 0.2])
        return [0.1, 0.2]

    async def fake_fetch(
        _vector: list[float],
        _workspace_ids: list[UUID],
        _limit: int,
        *,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
        eligible_document_ids: set[UUID] | None = None,
    ) -> list[dict[str, object]]:
        del document_id, include_superseded, as_of, eligible_document_ids
        return rows

    cast(Any, retriever)._embed_query = fake_embed
    cast(Any, retriever)._fetch_vector_rows = fake_fetch
    return embedded


@pytest_asyncio.fixture
async def retriever(settings: Settings, db_engine: AsyncEngine) -> Any:
    instance = ContextRetriever(settings.model_copy(update={"section_expand_chunks": 0}), db_engine)
    try:
        yield instance
    finally:
        await instance.aclose()


# --------------------------------------------------------------------------
# build_document_filter / normalize_document_number
# --------------------------------------------------------------------------


def test_build_document_filter_normalizes_input() -> None:
    filters = build_document_filter(
        doc_category="  Policy_SOP ",
        entity="  Acme  ",
        document_number="  SOP-HR-014 ",
        effective_from="2026-01-01",
        effective_to=date(2026, 12, 31),
    )

    assert filters.is_active
    assert filters.doc_category == "policy_sop"
    assert filters.entity == "Acme"
    assert filters.document_number == "SOP-HR-014"
    assert filters.effective_from == date(2026, 1, 1)
    assert filters.effective_to == date(2026, 12, 31)
    assert filters.to_summary_dict() == {
        "doc_category": "policy_sop",
        "entity": "Acme",
        "document_number": "SOP-HR-014",
        "effective_from": "2026-01-01",
        "effective_to": "2026-12-31",
    }
    description = filters.describe()
    assert "doc_category=policy_sop" in description
    assert "effective_to=2026-12-31" in description


def test_build_document_filter_treats_blank_strings_and_none_as_inactive() -> None:
    filters = build_document_filter(
        doc_category="   ",
        entity="",
        document_number="  ",
        effective_from=None,
        effective_to=None,
    )

    assert not filters.is_active
    assert filters.to_summary_dict() == {}
    assert filters.describe() == "no filters"


def test_build_document_filter_rejects_an_unknown_category() -> None:
    with pytest.raises(ValueError, match="doc_category must be one of"):
        build_document_filter(doc_category="not_a_category")


def test_build_document_filter_rejects_a_malformed_date() -> None:
    with pytest.raises(ValueError, match="effective_from must be an ISO date"):
        build_document_filter(effective_from="2026-13-40")
    with pytest.raises(ValueError, match="effective_to must be an ISO date"):
        build_document_filter(effective_to="Q1 2026")


def test_build_document_filter_rejects_an_inverted_range() -> None:
    with pytest.raises(ValueError, match="effective_from must be on or before effective_to"):
        build_document_filter(effective_from="2026-06-01", effective_to="2026-01-01")


def test_normalize_document_number_collapses_only_separators() -> None:
    assert normalize_document_number("SOP-HR-014") == normalize_document_number("sop hr 014")
    assert normalize_document_number("SOP_HR_014") == normalize_document_number("SOP/HR/014")
    assert normalize_document_number("SOP-HR-01") != normalize_document_number("SOP-HR-014")


# --------------------------------------------------------------------------
# find_documents typed filters
# --------------------------------------------------------------------------


async def test_find_documents_filters_by_doc_category(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session, session.begin():
        policy = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="travel-policy.pdf",
            text="Travel policy",
            doc_category="policy_sop",
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="invoice.pdf",
            text="Invoice",
            doc_category="invoice_receipt",
        )

    async with db_session_factory() as session:
        found, total = await find_documents(
            session,
            [entities.finance.id],
            pattern=None,
            limit=20,
            doc_category="policy_sop",
        )

    assert total == 1
    assert [item.document_id for item in found] == [policy.document_id]
    assert found[0].document_number is None


async def test_find_documents_matches_a_normalized_document_number(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session, session.begin():
        target = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="sop-014.pdf",
            text="SOP body",
            document_number="SOP-HR-014",
        )
        other = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="sop-01.pdf",
            text="Another SOP",
            document_number="SOP-HR-01",
        )

    async with db_session_factory() as session:
        exact, total = await find_documents(
            session,
            [entities.finance.id],
            pattern=None,
            limit=20,
            document_number="sop hr 014",
        )
        prefix, prefix_total = await find_documents(
            session,
            [entities.finance.id],
            pattern=None,
            limit=20,
            document_number="SOP-HR-01",
        )

    assert total == 1
    assert found_ids(exact) == {target.document_id}
    assert exact[0].document_number == "SOP-HR-014"
    assert prefix_total == 1
    assert found_ids(prefix) == {other.document_id}


def found_ids(items: list[Any]) -> set[UUID]:
    return {item.document_id for item in items}


async def test_find_documents_filters_by_effective_date_range(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session, session.begin():
        in_range = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy-2026-01.pdf",
            text="Policy from January",
            effective_date="2026-01-15",
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy-2026-08.pdf",
            text="Policy from August",
            effective_date="2026-08-01T09:00:00",
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy-undated.pdf",
            text="Undated policy",
            effective_date=None,
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy-quarter.pdf",
            text="Quarterly policy",
            effective_date="Q1 2026",
        )

    async with db_session_factory() as session:
        first_half, total = await find_documents(
            session,
            [entities.finance.id],
            pattern=None,
            limit=20,
            effective_from="2026-01-01",
            effective_to="2026-06-30",
        )

    assert total == 1
    assert found_ids(first_half) == {in_range.document_id}


async def test_find_documents_matches_entity_in_profiles_and_canonical_graph(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session, session.begin():
        primary = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="globex-10k.pdf",
            text="Globex annual report",
            primary_entities=[
                {"name": "Globex International", "aliases": ["Globex Intl"], "type": "company"}
            ],
        )
        counterparty = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="initech-contract.pdf",
            text="Initech contract",
            counterparties=[{"name": "Initech LLC", "aliases": [], "type": "company"}],
        )
        canonical = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="umbrella-filing.pdf",
            text="Umbrella filing",
        )
        mentioned_only = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="zeta-memo.pdf",
            text="Zeta memo",
        )
        umbrella = WorkspaceEntity(
            workspace_id=entities.finance.id,
            entity_type="company",
            canonical_name="Umbrella Holdings",
            normalized_name="umbrella holdings",
            aliases=["Umbrella Holdings Group"],
        )
        zeta = WorkspaceEntity(
            workspace_id=entities.finance.id,
            entity_type="company",
            canonical_name="Zeta Corp",
            normalized_name="zeta",
            aliases=[],
        )
        session.add_all([umbrella, zeta])
        await session.flush()
        session.add_all(
            [
                DocumentEntity(
                    workspace_id=entities.finance.id,
                    document_id=canonical.document_id,
                    entity_id=umbrella.id,
                    role="primary",
                ),
                DocumentEntity(
                    workspace_id=entities.finance.id,
                    document_id=mentioned_only.document_id,
                    entity_id=zeta.id,
                    role="mentioned",
                ),
            ]
        )

    async with db_session_factory() as session:
        globex, _ = await find_documents(
            session, [entities.finance.id], pattern=None, limit=20, entity="Globex"
        )
        initech, _ = await find_documents(
            session, [entities.finance.id], pattern=None, limit=20, entity="Initech LLC"
        )
        umbrella_hits, _ = await find_documents(
            session, [entities.finance.id], pattern=None, limit=20, entity="Umbrella Holdings Group"
        )
        mentioned_hits, mentioned_total = await find_documents(
            session, [entities.finance.id], pattern=None, limit=20, entity="Zeta"
        )
        missing, missing_total = await find_documents(
            session, [entities.finance.id], pattern=None, limit=20, entity="Hooli"
        )

    assert found_ids(globex) == {primary.document_id}
    assert found_ids(initech) == {counterparty.document_id}
    assert found_ids(umbrella_hits) == {canonical.document_id}
    assert mentioned_total == 0
    assert mentioned_hits == []
    assert missing_total == 0
    assert missing == []


async def test_find_documents_combines_filters_and_as_of(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session, session.begin():
        current = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="current-policy.pdf",
            text="Current policy",
            doc_category="policy_sop",
            document_number="SOP-001",
            effective_date="2026-01-01",
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="future-policy.pdf",
            text="Future policy",
            doc_category="policy_sop",
            document_number="SOP-002",
            effective_date="2026-12-01",
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="current-invoice.pdf",
            text="Current invoice",
            doc_category="invoice_receipt",
            document_number="INV-001",
            effective_date="2026-01-01",
        )

    async with db_session_factory() as session:
        found, total = await find_documents(
            session,
            [entities.finance.id],
            pattern=None,
            limit=20,
            doc_category="policy_sop",
            effective_to="2026-06-30",
            as_of=date(2026, 6, 1),
        )

    assert total == 1
    assert found_ids(found) == {current.document_id}


async def test_find_documents_returns_nothing_when_filters_exclude_every_document(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session, session.begin():
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy.pdf",
            text="Policy",
            doc_category="policy_sop",
            document_number="SOP-001",
        )

    async with db_session_factory() as session:
        found, total = await find_documents(
            session,
            [entities.finance.id],
            pattern=None,
            limit=20,
            doc_category="policy_sop",
            document_number="SOP-999",
        )

    assert found == []
    assert total == 0


async def test_resolve_filtered_document_ids_returns_none_for_no_filter(
    db_session_factory: async_sessionmaker[AsyncSession], entities: SeededEntities
) -> None:
    async with db_session_factory() as session:
        assert await resolve_filtered_document_ids(session, [], build_document_filter()) is None
        assert (
            await resolve_filtered_document_ids(
                session, [], build_document_filter(doc_category="policy_sop")
            )
            == set()
        )


# --------------------------------------------------------------------------
# ContextRetriever.retrieve_with_outcome
# --------------------------------------------------------------------------


async def test_retrieve_with_outcome_abstains_on_a_zero_match_filter_without_embedding(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="contract.pdf",
            text="Contract body",
            doc_category="contract_agreement",
        )

    fetch_calls: list[int] = []

    async def exploding_fetch(*_args: Any, **_kwargs: Any) -> list[dict[str, object]]:
        fetch_calls.append(1)
        raise AssertionError("filtered-out retrieval must not reach vector search")

    async def exploding_embed(_query: str) -> list[float]:
        raise AssertionError("filtered-out retrieval must not call the embedding API")

    cast(Any, retriever)._fetch_vector_rows = exploding_fetch
    cast(Any, retriever)._embed_query = exploding_embed

    outcome = await retriever.retrieve_with_outcome(
        "anything",
        [entities.finance.id],
        5,
        doc_category="policy_sop",
    )

    assert fetch_calls == []
    assert outcome.sources == []
    assert outcome.evidence_status == "no_qualifying_evidence"
    assert outcome.abstention_reason is not None
    assert "No documents in scope matched the filters" in outcome.abstention_reason
    assert "doc_category=policy_sop" in outcome.abstention_reason
    assert outcome.min_score_applied == retriever._settings.min_relevance_score
    assert outcome.grounded_score_threshold == retriever._settings.grounded_relevance_score


async def test_retrieve_with_outcome_abstains_when_every_candidate_is_below_the_floor(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        first = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="weak-one.pdf",
            text="Weak passage one",
        )
        second = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="weak-two.pdf",
            text="Weak passage two",
        )

    await _stub_rows(
        retriever,
        [
            _match_row(first, entities.finance.id, 0.10),
            _match_row(second, entities.finance.id, 0.20),
        ],
    )

    outcome = await retriever.retrieve_with_outcome("weak", [entities.finance.id], 5)

    assert outcome.sources == []
    assert outcome.evidence_status == "no_qualifying_evidence"
    assert outcome.below_floor_count == 2
    assert outcome.top_score == pytest.approx(0.20)
    assert outcome.min_score_applied == pytest.approx(0.25)
    assert outcome.abstention_reason is not None
    assert "below the minimum relevance floor" in outcome.abstention_reason
    assert "0.25" in outcome.abstention_reason


async def test_retrieve_with_outcome_flags_low_confidence_matches(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        seed = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="borderline.pdf",
            text="Borderline passage",
        )

    await _stub_rows(retriever, [_match_row(seed, entities.finance.id, 0.30)])

    outcome = await retriever.retrieve_with_outcome("borderline", [entities.finance.id], 5)

    assert [source.document_id for source in outcome.sources] == [seed.document_id]
    assert outcome.evidence_status == "low_confidence_only"
    assert outcome.top_score == pytest.approx(0.30)
    assert outcome.below_floor_count == 0
    assert outcome.grounded_score_threshold == pytest.approx(0.40)
    assert outcome.abstention_reason is not None
    assert "below the calibrated grounding floor" in outcome.abstention_reason


async def test_retrieve_with_outcome_certifies_a_grounded_match(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        seed = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="strong.pdf",
            text="Strong passage",
        )

    await _stub_rows(retriever, [_match_row(seed, entities.finance.id, 0.55)])

    outcome = await retriever.retrieve_with_outcome("strong", [entities.finance.id], 5)

    assert [source.document_id for source in outcome.sources] == [seed.document_id]
    assert outcome.evidence_status == "grounded"
    assert outcome.abstention_reason is None
    assert outcome.top_score == pytest.approx(0.55)
    assert outcome.grounded_score_threshold == pytest.approx(0.40)


async def test_retrieve_with_outcome_raises_the_grounding_floor_to_the_applied_floor(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        seed = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="middling.pdf",
            text="Middling passage",
        )

    await _stub_rows(retriever, [_match_row(seed, entities.finance.id, 0.50)])

    outcome = await retriever.retrieve_with_outcome(
        "middling", [entities.finance.id], 5, min_score=0.70
    )

    assert outcome.sources == []
    assert outcome.evidence_status == "no_qualifying_evidence"
    assert outcome.grounded_score_threshold == pytest.approx(0.70)


async def test_retrieve_with_outcome_intersects_filters_with_a_named_document(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        matching = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy.pdf",
            text="Policy passage",
            doc_category="policy_sop",
        )
        other = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="invoice.pdf",
            text="Invoice passage",
            doc_category="invoice_receipt",
        )

    await _stub_rows(retriever, [_match_row(matching, entities.finance.id, 0.9)])

    outcome = await retriever.retrieve_with_outcome(
        "passage",
        [entities.finance.id],
        5,
        document_id=other.document_id,
        doc_category="policy_sop",
    )

    assert outcome.sources == []
    assert outcome.evidence_status == "no_qualifying_evidence"


async def test_retrieve_still_returns_plain_sources_and_accepts_filters(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        seed = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy.pdf",
            text="Policy passage",
            doc_category="policy_sop",
        )

    await _stub_rows(retriever, [_match_row(seed, entities.finance.id, 0.9)])

    sources = await retriever.retrieve(
        "passage", [entities.finance.id], 5, doc_category="policy_sop"
    )

    assert [source.document_id for source in sources] == [seed.document_id]


async def test_retrieve_with_outcome_rejects_invalid_filters_before_search(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    with pytest.raises(ValueError, match="doc_category must be one of"):
        await retriever.retrieve_with_outcome(
            "passage", [entities.finance.id], 5, doc_category="bogus"
        )


async def test_retrieve_with_outcome_requires_a_workspace_scope(
    retriever: ContextRetriever,
) -> None:
    with pytest.raises(RetrievalUnavailable, match="workspace scope"):
        await retriever.retrieve_with_outcome("passage", [], 5)


# --------------------------------------------------------------------------
# ContextRetriever.search_text_with_outcome
# --------------------------------------------------------------------------


async def test_search_text_with_outcome_certifies_grounded_lexical_matches(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        seed = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="invoice.pdf",
            text="Invoice INV-2024-001 was settled in March.",
            doc_category="invoice_receipt",
        )

    outcome = await retriever.search_text_with_outcome("INV-2024-001", [entities.finance.id], 10)

    assert [source.document_id for source in outcome.sources] == [seed.document_id]
    assert outcome.evidence_status == "grounded"
    assert outcome.top_score == pytest.approx(1.0)
    assert outcome.abstention_reason is None


async def test_search_text_with_outcome_abstains_on_zero_lexical_matches(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="invoice.pdf",
            text="Invoice INV-2024-001 was settled in March.",
        )

    outcome = await retriever.search_text_with_outcome(
        "unfindable sentence", [entities.finance.id], 10
    )

    assert outcome.sources == []
    assert outcome.evidence_status == "no_qualifying_evidence"
    assert outcome.abstention_reason is not None
    assert "No chunk contains the literal text" in outcome.abstention_reason


async def test_search_text_with_outcome_abstains_when_a_filter_excludes_the_only_match(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="invoice.pdf",
            text="Invoice INV-2024-001 was settled in March.",
            doc_category="invoice_receipt",
        )

    outcome = await retriever.search_text_with_outcome(
        "INV-2024-001", [entities.finance.id], 10, doc_category="policy_sop"
    )

    assert outcome.sources == []
    assert outcome.evidence_status == "no_qualifying_evidence"
    assert outcome.abstention_reason is not None
    assert "No documents in scope matched the filters" in outcome.abstention_reason
    assert "doc_category=policy_sop" in outcome.abstention_reason


async def test_search_text_with_outcome_honours_an_active_filter(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        policy = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="policy.pdf",
            text="Settlement policy applies to invoices.",
            doc_category="policy_sop",
        )
        await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="memo.pdf",
            text="Settlement memo for the quarter.",
            doc_category="meeting_memo",
        )

    outcome = await retriever.search_text_with_outcome(
        "Settlement", [entities.finance.id], 10, doc_category="policy_sop"
    )

    assert [source.document_id for source in outcome.sources] == [policy.document_id]
    assert outcome.evidence_status == "grounded"


async def test_search_text_plain_call_is_unchanged(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    retriever: ContextRetriever,
) -> None:
    async with db_session_factory() as session, session.begin():
        seed = await _seed_document(
            session,
            workspace_id=entities.finance.id,
            user_id=entities.user.id,
            filename="invoice.pdf",
            text="Invoice INV-2024-001 was settled in March.",
        )

    sources = await retriever.search_text("INV-2024-001", [entities.finance.id], 10)

    assert [source.document_id for source in sources] == [seed.document_id]
    assert sources[0].score == pytest.approx(1.0)


async def test_search_text_with_outcome_rejects_invalid_dates(
    retriever: ContextRetriever,
) -> None:
    with pytest.raises(ValueError, match="effective_from must be an ISO date"):
        await retriever.search_text_with_outcome(
            "anything", [uuid4()], 5, effective_from="2026-99-99"
        )


def test_retrieval_outcome_defaults_match_the_schema() -> None:
    outcome = RetrievalOutcome(sources=[], evidence_status="no_qualifying_evidence")
    assert outcome.abstention_reason is None
    assert outcome.top_score is None
    assert outcome.below_floor_count == 0
    assert outcome.min_score_applied is None
    assert outcome.grounded_score_threshold is None
