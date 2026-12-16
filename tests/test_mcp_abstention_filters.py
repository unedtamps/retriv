"""Certified abstention signals and structured filters on the retrieval tools.

The lower layers (the metadata filter predicate and outcome-aware retrieval)
are exercised by their own suites. This one pins the surface this worker owns:
the MCP output schemas, the toolkit's evidence-status handling and filter
forwarding, the harness tool specs and dispatch, and the prompt/instructions
that teach the model to abstain instead of speculating.

Every retriever here is a stand-in, so the suite passes both before and after
the retrieval layer grows its outcome-returning methods.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace
from typing import Any, get_args
from uuid import UUID, uuid4

import pytest

from app.agents import toolkit as toolkit_module
from app.agents.harness import (
    _execute_tool,
    _system_prompt,
    _tool_specs_tuple,
)
from app.agents.toolkit import AgentToolKit, ToolRejection
from app.documents.intelligence import DOC_CATEGORIES
from app.mcp.documents import format_documents
from app.mcp.instructions import instructions
from app.mcp.schemas import FindDocumentsOutput, SearchChunksOutput
from app.mcp.tools import DocCategory
from tests.helpers import make_source

# --- Kit and retriever stand-ins -------------------------------------------


def _kit(
    retriever: Any,
    *,
    workspace_ids: list[UUID] | None = None,
    session_factory: Any = None,
) -> AgentToolKit:
    runtime = SimpleNamespace(
        retriever=retriever,
        settings=SimpleNamespace(max_context_sources=12, max_context_chunks=8),
        session_factory=session_factory,
        row_query=None,
    )
    principal = SimpleNamespace(
        workspace_ids=[uuid4()] if workspace_ids is None else workspace_ids,
        user=SimpleNamespace(id=uuid4()),
    )
    return AgentToolKit(runtime, principal)  # type: ignore[arg-type]


@asynccontextmanager
async def _session_factory() -> AsyncIterator[Any]:
    yield SimpleNamespace()


def _outcome(
    sources: list[Any] | None = None,
    *,
    status: str = "grounded",
    reason: str | None = None,
    top_score: float | None = None,
    min_score_applied: float | None = None,
    grounded_score_threshold: float | None = None,
) -> SimpleNamespace:
    """One ``RetrievalOutcome``-shaped object, duck-typed so no merge is needed."""
    return SimpleNamespace(
        sources=list(sources or []),
        evidence_status=status,
        abstention_reason=reason,
        top_score=top_score,
        below_floor_count=0,
        min_score_applied=min_score_applied,
        grounded_score_threshold=grounded_score_threshold,
    )


class _LegacyRetriever:
    """A pre-outcome retriever: only ``retrieve``/``search_text`` exist."""

    def __init__(
        self,
        results: list[list[Any]] | None = None,
        text_results: list[list[Any]] | None = None,
    ) -> None:
        self.results = list(results or [])
        self.text_results = list(text_results or [])
        self.calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    async def retrieve(
        self, query: str, workspace_ids: list[UUID], limit: int, **kwargs: Any
    ) -> list[Any]:
        self.calls.append(
            {"query": query, "workspace_ids": list(workspace_ids), "limit": limit, **kwargs}
        )
        return self.results.pop(0) if self.results else []

    async def search_text(
        self, query: str, workspace_ids: list[UUID], limit: int, **kwargs: Any
    ) -> list[Any]:
        self.text_calls.append(
            {"query": query, "workspace_ids": list(workspace_ids), "limit": limit, **kwargs}
        )
        return self.text_results.pop(0) if self.text_results else []


class _OutcomeRetriever:
    """A retriever that speaks the outcome protocol."""

    def __init__(
        self,
        outcomes: list[Any] | None = None,
        text_outcomes: list[Any] | None = None,
    ) -> None:
        self.outcomes = list(outcomes or [])
        self.text_outcomes = list(text_outcomes or [])
        self.calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    async def retrieve_with_outcome(
        self, query: str, workspace_ids: list[UUID], limit: int, **kwargs: Any
    ) -> Any:
        self.calls.append(
            {"query": query, "workspace_ids": list(workspace_ids), "limit": limit, **kwargs}
        )
        return self.outcomes.pop(0)

    async def search_text_with_outcome(
        self, query: str, workspace_ids: list[UUID], limit: int, **kwargs: Any
    ) -> Any:
        self.text_calls.append(
            {"query": query, "workspace_ids": list(workspace_ids), "limit": limit, **kwargs}
        )
        return self.text_outcomes.pop(0)


# --- Output schemas --------------------------------------------------------


def test_find_documents_output_schema_carries_abstention_and_filter_fields() -> None:
    properties = FindDocumentsOutput.model_json_schema()["properties"]

    assert properties["evidence_status"]["enum"] == [
        "grounded",
        "low_confidence_only",
        "no_qualifying_evidence",
    ]
    assert properties["evidence_status"]["default"] == "grounded"
    for name in (
        "abstention_reason",
        "doc_category",
        "entity",
        "document_number",
        "effective_from",
        "effective_to",
    ):
        assert name in properties
    item = FindDocumentsOutput.model_json_schema()["$defs"]["DocumentItem"]["properties"]
    assert "document_number" in item
    assert "effective_date" in item


def test_mcp_tool_category_annotation_is_the_extraction_enum() -> None:
    assert get_args(DocCategory) == DOC_CATEGORIES


def test_search_chunks_output_schema_carries_abstention_scores_and_filters() -> None:
    properties = SearchChunksOutput.model_json_schema()["properties"]

    assert properties["evidence_status"]["enum"] == [
        "grounded",
        "low_confidence_only",
        "no_qualifying_evidence",
    ]
    for name in (
        "abstention_reason",
        "top_score",
        "min_score_applied",
        "grounded_score_threshold",
        "doc_category",
        "entity",
        "document_number",
        "effective_from",
        "effective_to",
    ):
        assert name in properties


# --- AgentToolKit.search_context -------------------------------------------


async def test_search_context_reports_a_grounded_outcome_without_extra_text() -> None:
    source = make_source(text="net revenue")
    retriever = _OutcomeRetriever(
        [
            _outcome(
                [source],
                top_score=0.91,
                min_score_applied=0.25,
                grounded_score_threshold=0.35,
            )
        ]
    )

    outcome = await _kit(retriever).search_context(query="revenue", limit=5)

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "grounded"
    assert payload.abstention_reason is None
    assert payload.top_score == 0.91
    assert payload.min_score_applied == 0.25
    assert payload.grounded_score_threshold == 0.35
    assert payload.chunks[0].text == "net revenue"
    assert "evidence_status" not in outcome.text
    assert "<untrusted_document_text>" in outcome.text


async def test_search_context_warns_when_only_low_confidence_matches_exist() -> None:
    source = make_source(text="a weak match")
    retriever = _OutcomeRetriever(
        [
            _outcome(
                [source],
                status="low_confidence_only",
                reason="matches are below the calibrated grounding floor",
                top_score=0.2,
                min_score_applied=0.1,
                grounded_score_threshold=0.35,
            )
        ]
    )

    outcome = await _kit(retriever).search_context(query="revenue", limit=5)

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "low_confidence_only"
    assert payload.top_score == 0.2
    assert payload.grounded_score_threshold == 0.35
    assert outcome.text.startswith("[evidence_status=low_confidence_only]")
    assert "do not overclaim" in outcome.text
    assert "<untrusted_document_text>" in outcome.text
    assert payload.chunks[0].text == "a weak match"


async def test_search_context_certifies_a_below_floor_zero_match() -> None:
    retriever = _OutcomeRetriever(
        [
            _outcome(
                [],
                status="no_qualifying_evidence",
                reason="every match scored below the grounding floor",
                top_score=0.12,
                min_score_applied=0.25,
                grounded_score_threshold=0.35,
            )
        ]
    )

    outcome = await _kit(retriever).search_context(
        query="revenue",
        limit=5,
        doc_category="contract_agreement",
        entity="Acme Corp",
    )

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "no_qualifying_evidence"
    assert payload.chunks == []
    assert payload.abstention_reason == "every match scored below the grounding floor"
    assert payload.doc_category == "contract_agreement"
    assert payload.entity == "Acme Corp"
    assert payload.top_score == 0.12
    assert outcome.sources == ()
    assert "No relevant sources were found." in outcome.text
    assert "[evidence_status=no_qualifying_evidence]" in outcome.text
    assert "top_score=0.120" in outcome.text
    assert "grounded_score_threshold=0.350" in outcome.text


async def test_search_context_forwards_typed_filters_to_the_outcome_retriever() -> None:
    retriever = _OutcomeRetriever([_outcome([], status="no_qualifying_evidence")])

    await _kit(retriever).search_context(
        query="revenue",
        limit=5,
        doc_category="policy_sop",
        entity="Acme",
        document_number="D-1",
        effective_from=date(2025, 1, 1),
        effective_to=date(2025, 12, 31),
    )

    call = retriever.calls[0]
    assert call["doc_category"] == "policy_sop"
    assert call["entity"] == "Acme"
    assert call["document_number"] == "D-1"
    assert call["effective_from"] == date(2025, 1, 1)
    assert call["effective_to"] == date(2025, 12, 31)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"doc_category": "not_a_category"}, "Unknown doc_category"),
        (
            {"effective_from": date(2025, 2, 1), "effective_to": date(2025, 1, 1)},
            "effective_from must be on or before effective_to",
        ),
        ({"effective_from": "2025-13-01"}, "must be ISO dates"),
    ],
    ids=["bad-category", "inverted-range", "bad-date"],
)
async def test_search_context_rejects_invalid_filters(kwargs: dict[str, Any], message: str) -> None:
    retriever = _OutcomeRetriever([])

    with pytest.raises(ToolRejection) as raised:
        await _kit(retriever).search_context(query="revenue", limit=5, **kwargs)

    assert message in str(raised.value)
    assert retriever.calls == []


async def test_search_context_reports_an_empty_scope_as_a_certified_abstention() -> None:
    outcome = await _kit(_LegacyRetriever(), workspace_ids=[]).search_context(
        query="revenue", limit=5
    )

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "no_qualifying_evidence"
    assert payload.abstention_reason == "No searchable workspace is in scope for this API key."
    assert outcome.text == "No searchable workspace is in scope for this API key."


async def test_search_context_falls_back_to_a_legacy_retriever() -> None:
    retriever = _LegacyRetriever(results=[[make_source(text="legacy hit")]])

    outcome = await _kit(retriever).search_context(query="revenue", limit=5)

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "grounded"
    assert payload.top_score == 0.9
    assert payload.chunks[0].text == "legacy hit"
    assert retriever.calls[0]["budget"] == 12


async def test_search_context_ignores_an_inherited_outcome_method_on_a_legacy_stub() -> None:
    """A stub that only overrides ``retrieve`` must not inherit the outcome path."""

    class Base:
        async def retrieve(self, *args: Any, **kwargs: Any) -> list[Any]:
            raise AssertionError("the stub overrides this")

        async def retrieve_with_outcome(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("an inherited outcome method must not run on a stub")

    class LegacyOnly(Base):
        async def retrieve(
            self, query: str, workspace_ids: list[UUID], limit: int, **kwargs: Any
        ) -> list[Any]:
            return [make_source(text="fallback hit")]

    outcome = await _kit(LegacyOnly()).search_context(query="revenue", limit=5)

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "grounded"
    assert payload.chunks[0].text == "fallback hit"


# --- AgentToolKit.search_text ----------------------------------------------


async def test_search_text_certifies_a_no_match_outcome() -> None:
    retriever = _OutcomeRetriever(
        text_outcomes=[
            _outcome(
                [],
                status="no_qualifying_evidence",
                reason="no literal or term match",
            )
        ]
    )

    outcome = await _kit(retriever).search_text(query="Pasal 7", limit=5, entity="Acme")

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "no_qualifying_evidence"
    assert payload.abstention_reason == "no literal or term match"
    assert payload.entity == "Acme"
    assert "No chunk contains the literal text 'Pasal 7'" in outcome.text
    assert "[evidence_status=no_qualifying_evidence]" in outcome.text


async def test_search_text_reports_grounded_hits_with_the_applied_filters() -> None:
    source = make_source(text="Pasal 7 governs the deadline.")
    retriever = _OutcomeRetriever(
        text_outcomes=[_outcome([source], status="grounded", top_score=0.8)]
    )

    outcome = await _kit(retriever).search_text(query="Pasal 7", limit=5, document_number="REG-7")

    payload = outcome.structured
    assert isinstance(payload, SearchChunksOutput)
    assert payload.evidence_status == "grounded"
    assert payload.document_number == "REG-7"
    assert payload.chunks[0].text == "Pasal 7 governs the deadline."
    assert "evidence_status" not in outcome.text


# --- AgentToolKit.find_documents_structured -------------------------------


@dataclass
class _Summary:
    """A ``DocumentSummary``-shaped row with the post-merge metadata fields."""

    document_id: UUID
    workspace_id: UUID
    filename: str = "contract.pdf"
    workspace_name: str = "Legal"
    media_type: str = "application/pdf"
    size_bytes: int = 1024
    status: str = "ready"
    row_count: int = 0
    created_at: Any = None
    title: str | None = None
    doc_category: str | None = "contract_agreement"
    doc_subtype: str | None = None
    primary_entities: tuple[str, ...] = ()
    period_label: str | None = None
    effective_date: str | None = "2025-01-01"
    version_label: str | None = None
    version_signal: Any = None
    document_number: str | None = "CTR-001"
    is_row_stored: bool = False


async def test_find_documents_structures_a_filtered_zero_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_search(
        session: Any,
        workspace_ids: list[UUID],
        *,
        pattern: str | None,
        limit: int,
        **kwargs: Any,
    ) -> tuple[list[Any], int]:
        calls.append({"pattern": pattern, "limit": limit, **kwargs})
        return [], 0

    monkeypatch.setattr(toolkit_module, "search_documents", fake_search)

    result = await _kit(
        _LegacyRetriever(), session_factory=_session_factory
    ).find_documents_structured(
        pattern="contract",
        doc_category="contract_agreement",
        entity="Acme",
        effective_from=date(2025, 1, 1),
        effective_to=date(2025, 12, 31),
    )

    payload = result.structured
    assert payload.evidence_status == "no_qualifying_evidence"
    assert payload.abstention_reason is not None
    assert "contract" in payload.abstention_reason
    assert payload.doc_category == "contract_agreement"
    assert payload.entity == "Acme"
    assert payload.effective_from == "2025-01-01"
    assert payload.effective_to == "2025-12-31"
    assert "[evidence_status=no_qualifying_evidence]" in result.text
    assert "doc_category=contract_agreement" in result.text
    assert calls[0]["entity"] == "Acme"
    assert calls[0]["effective_from"] == date(2025, 1, 1)


async def test_find_documents_structures_filtered_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _Summary(document_id=uuid4(), workspace_id=uuid4())

    async def fake_search(
        session: Any,
        workspace_ids: list[UUID],
        *,
        pattern: str | None,
        limit: int,
        **kwargs: Any,
    ) -> tuple[list[Any], int]:
        return [summary], 1

    monkeypatch.setattr(toolkit_module, "search_documents", fake_search)

    result = await _kit(
        _LegacyRetriever(), session_factory=_session_factory
    ).find_documents_structured(pattern="contract", document_number="CTR-001")

    payload = result.structured
    assert payload.evidence_status == "grounded"
    assert payload.abstention_reason is None
    item = payload.documents[0]
    assert item.document_number == "CTR-001"
    assert item.effective_date == "2025-01-01"
    assert 'doc_number="CTR-001"' in result.text
    assert 'effective="2025-01-01"' in result.text


async def test_find_documents_rejects_an_inverted_effective_range() -> None:
    with pytest.raises(ToolRejection):
        await _kit(_LegacyRetriever()).find_documents_structured(
            effective_from=date(2025, 2, 1), effective_to=date(2025, 1, 1)
        )


async def test_find_documents_rejects_an_unknown_category_before_searching() -> None:
    with pytest.raises(ToolRejection):
        await _kit(_LegacyRetriever()).find_documents_structured(doc_category="nope")


def test_format_documents_marks_a_filtered_empty_result_as_certified() -> None:
    body = format_documents([], total=0, pattern="contract", doc_category="contract_agreement")

    assert "[evidence_status=no_qualifying_evidence]" in body
    assert "doc_category=contract_agreement" in body
    assert "contract" in body


# --- Harness tool specs and dispatch ---------------------------------------


@pytest.mark.parametrize("name", ["find_documents", "search_context", "search_text"])
def test_tool_specs_advertise_the_structured_filters(name: str) -> None:
    by_name = {spec["function"]["name"]: spec["function"] for spec in _tool_specs_tuple(False)}

    properties = by_name[name]["parameters"]["properties"]
    assert properties["doc_category"]["enum"] == list(DOC_CATEGORIES)
    for key in ("entity", "document_number", "effective_from", "effective_to"):
        assert key in properties


class _RecordingKit:
    default_search_limit = 5

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def search_context(self, **kwargs: Any) -> str:
        self.calls.append(("search_context", kwargs))
        return "ok"

    async def search_text(self, **kwargs: Any) -> str:
        self.calls.append(("search_text", kwargs))
        return "ok"

    async def find_documents(self, **kwargs: Any) -> str:
        self.calls.append(("find_documents", kwargs))
        return "ok"


@pytest.mark.parametrize(
    ("name", "base"),
    [
        ("search_context", {"query": "revenue"}),
        ("search_text", {"query": "Pasal 7"}),
        ("find_documents", {"pattern": "policy"}),
    ],
)
async def test_execute_tool_forwards_every_filter(name: str, base: dict[str, Any]) -> None:
    kit: Any = _RecordingKit()

    await _execute_tool(
        kit,
        name,
        {
            **base,
            "doc_category": "policy_sop",
            "entity": " Acme ",
            "document_number": "D-1",
            "effective_from": "2025-01-01",
            "effective_to": "2025-12-31",
        },
    )

    recorded = kit.calls[0][1]
    assert recorded["doc_category"] == "policy_sop"
    assert recorded["entity"] == "Acme"
    assert recorded["document_number"] == "D-1"
    assert recorded["effective_from"] == date(2025, 1, 1)
    assert recorded["effective_to"] == date(2025, 12, 31)


async def test_execute_tool_omits_filters_the_model_did_not_set() -> None:
    kit: Any = _RecordingKit()

    await _execute_tool(kit, "search_context", {"query": "revenue"})

    recorded = kit.calls[0][1]
    for key in ("doc_category", "entity", "document_number", "effective_from", "effective_to"):
        assert key not in recorded


async def test_execute_tool_rejects_a_non_iso_effective_date() -> None:
    kit: Any = _RecordingKit()
    with pytest.raises(ToolRejection):
        await _execute_tool(
            kit,
            "search_context",
            {"query": "revenue", "effective_from": "July 5"},
        )


# --- Prompt and instructions ----------------------------------------------


def test_system_prompt_teaches_certified_abstention_and_typed_filters() -> None:
    prompt = _system_prompt()

    assert "no_qualifying_evidence" in prompt
    assert "low_confidence_only" in prompt
    for name in ("doc_category", "entity", "document_number", "effective_from", "effective_to"):
        assert name in prompt


@pytest.mark.parametrize("row_queries", [False, True])
def test_instructions_explain_abstention_and_structured_filters(row_queries: bool) -> None:
    text = instructions(row_queries=row_queries)

    assert "no_qualifying_evidence" in text
    assert "low_confidence_only" in text
    assert "effective_from" in text
    assert "doc_category" in text


# --- End-to-end toolkit + real ContextRetriever + real find_documents ------


async def test_toolkit_integrates_with_real_retriever_and_find_documents(
    db_engine: Any,
    db_session_factory: Any,
    entities: Any,
    settings: Any,
) -> None:
    """Exercise Worker 1 (filters + ContextRetriever) through Worker 2 (AgentToolKit)."""
    import hashlib
    from typing import cast

    from app.db.models import (
        Document,
        DocumentChunk,
        DocumentProfile,
        DocumentWorkspace,
        ProcessingRun,
    )
    from app.retrieval.context import ContextRetriever

    workspace_id: UUID = entities.finance.id
    user_id: UUID = entities.user.id
    chunk_text = "MSA-2025-009 governs service levels for Acme Corp."
    content_hash = hashlib.sha256(chunk_text.encode()).hexdigest()

    async with db_session_factory() as session:
        doc = Document(
            origin_workspace_id=workspace_id,
            original_filename="acme-msa-2025.pdf",
            detected_media_type="application/pdf",
            size_bytes=len(chunk_text),
            sha256=uuid4().hex * 2,
            bucket="raw-documents",
            object_key=f"raw-documents/{uuid4()}",
            created_by_user_id=user_id,
        )
        session.add(doc)
        await session.flush()
        session.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=doc.id,
                filename="acme-msa-2025.pdf",
                created_by_user_id=user_id,
            )
        )
        run = ProcessingRun(
            document_id=doc.id,
            origin_workspace_id=workspace_id,
            job_kind="extract",
            pipeline_version="test",
            status="ready",
        )
        session.add(run)
        await session.flush()
        doc.active_processing_run_id = run.id
        chunk = DocumentChunk(
            origin_workspace_id=workspace_id,
            document_id=doc.id,
            processing_run_id=run.id,
            ordinal=0,
            text=chunk_text,
            token_count=8,
            content_hash=content_hash,
            section_path=["SLA"],
            section_key="sla",
            page_numbers=[1],
        )
        session.add(chunk)
        session.add(
            DocumentProfile(
                document_id=doc.id,
                processing_run_id=run.id,
                doc_category="contract_agreement",
                document_number="MSA-2025-009",
                effective_date="2025-06-15",
                primary_entities=[{"name": "Acme Corp", "type": "company", "aliases": ["Acme"]}],
                counterparties=[],
                search_text="acme msa 2025",
            )
        )
        await session.commit()
        doc_id = doc.id
        chunk_id = chunk.id
        run_id = run.id

    tuned = settings.model_copy(
        update={
            "min_relevance_score": 0.25,
            "grounded_relevance_score": 0.45,
            "section_expand_chunks": 0,
        }
    )
    retriever = ContextRetriever(tuned, db_engine)
    embed_calls = 0
    next_score = 0.80

    async def fake_embed(query: str) -> list[float]:
        nonlocal embed_calls
        del query
        embed_calls += 1
        return [0.1] * tuned.embedding_dimensions

    async def fake_fetch(
        vector: list[float],
        workspace_ids: list[UUID],
        limit: int,
        *,
        document_id: UUID | None,
        include_superseded: bool = False,
        as_of: date | None = None,
        eligible_document_ids: set[UUID] | None = None,
    ) -> list[dict[str, Any]]:
        del vector, workspace_ids, limit, include_superseded, as_of
        if document_id is not None and document_id != doc_id:
            return []
        if eligible_document_ids is not None and doc_id not in eligible_document_ids:
            return []
        return [
            {
                "score": next_score,
                "chunk_id": chunk_id,
                "workspace_id": workspace_id,
                "origin_workspace_id": workspace_id,
                "document_id": doc_id,
                "processing_run_id": run_id,
                "ordinal": 0,
                "text": chunk_text,
                "token_count": 8,
                "content_hash": content_hash,
                "section_path": ["SLA"],
                "section_key": "sla",
                "is_heading_only": False,
                "page_numbers": [1],
                "filename": "acme-msa-2025.pdf",
            }
        ]

    cast(Any, retriever)._embed_query = fake_embed
    cast(Any, retriever)._fetch_vector_rows = fake_fetch

    runtime = SimpleNamespace(
        retriever=retriever,
        settings=tuned,
        row_query=None,
        session_factory=db_session_factory,
    )
    principal = SimpleNamespace(user=entities.user, workspace_ids=[workspace_id])
    kit = AgentToolKit(runtime, principal)  # type: ignore[arg-type]

    try:
        # 1. find_documents: grounded match vs 0-match filter
        found = await kit.find_documents_structured(
            doc_category="contract_agreement",
            entity="Acme",
            document_number="msa 2025 009",
            effective_from=date(2025, 1, 1),
            effective_to=date(2025, 12, 31),
        )
        assert found.structured.evidence_status == "grounded"
        assert found.structured.total == 1
        assert found.structured.documents[0].document_number == "MSA-2025-009"
        assert found.structured.documents[0].effective_date == "2025-06-15"

        missed = await kit.find_documents_structured(doc_category="invoice_receipt")
        assert missed.structured.evidence_status == "no_qualifying_evidence"
        assert missed.structured.total == 0
        assert "[evidence_status=no_qualifying_evidence]" in missed.text

        # 2. search_context: 0-match filter skips embedding and certifies abstention
        zero_ctx = await kit.search_context(
            query="service levels", limit=5, doc_category="invoice_receipt"
        )
        assert isinstance(zero_ctx.structured, SearchChunksOutput)
        assert zero_ctx.structured.evidence_status == "no_qualifying_evidence"
        assert embed_calls == 0

        # 3. search_context: grounded -> low_confidence_only -> below-floor
        next_score = 0.80
        strong = await kit.search_context(query="service levels", limit=5, entity="Acme")
        assert isinstance(strong.structured, SearchChunksOutput)
        assert strong.structured.evidence_status == "grounded"
        assert "evidence_status" not in strong.text

        next_score = 0.32
        weak = await kit.search_context(query="service levels", limit=5, entity="Acme")
        assert isinstance(weak.structured, SearchChunksOutput)
        assert weak.structured.evidence_status == "low_confidence_only"
        assert weak.text.startswith("[evidence_status=low_confidence_only]")

        next_score = 0.10
        dropped = await kit.search_context(query="service levels", limit=5, entity="Acme")
        assert isinstance(dropped.structured, SearchChunksOutput)
        assert dropped.structured.evidence_status == "no_qualifying_evidence"
        assert dropped.structured.chunks == []
        assert "[evidence_status=no_qualifying_evidence]" in dropped.text

        # 4. search_text: grounded with matching filter, certified 0-match otherwise
        lex_hit = await kit.search_text(
            query="MSA-2025-009", limit=5, doc_category="contract_agreement"
        )
        assert isinstance(lex_hit.structured, SearchChunksOutput)
        assert lex_hit.structured.evidence_status == "grounded"
        assert len(lex_hit.structured.chunks) == 1

        lex_miss = await kit.search_text(query="MSA-2025-009", limit=5, doc_category="policy_sop")
        assert isinstance(lex_miss.structured, SearchChunksOutput)
        assert lex_miss.structured.evidence_status == "no_qualifying_evidence"
        assert "[evidence_status=no_qualifying_evidence]" in lex_miss.text
    finally:
        await retriever._embedding_client.aclose()
