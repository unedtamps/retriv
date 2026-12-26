"""Unit tests for the hybrid two-stage version detector (Recall + Batched LLM Judge)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatProviderError, ChatTurn
from app.agents.model_settings import AgentModelConfig
from app.db.models import (
    RUN_READY,
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    AgentModelSetting,
    Document,
    DocumentChunk,
    DocumentProfile,
    DocumentWorkspace,
    ProcessingRun,
)
from app.documents.version_detection import detect_version_suggestions_for_document
from app.documents.version_judge import (
    compute_text_overlap,
    load_document_text_evidence,
)
from tests.conftest import SeededEntities


class _FakeJudgeProvider:
    supports_tool_choice = False

    def __init__(self, response: str | Exception) -> None:
        self._response = response
        self.calls: list[list[dict[str, Any]]] = []
        self.closed = False

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
        tool_choice: str | None = None,
    ) -> ChatTurn:
        self.calls.append(messages)
        if isinstance(self._response, Exception):
            raise self._response
        return ChatTurn(content=self._response, tool_calls=[])

    async def stream_turn(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if False:
            yield {}

    async def aclose(self) -> None:
        self.closed = True


async def _seed_model_config(session: AsyncSession) -> None:
    existing = await session.get(AgentModelSetting, 1)
    if existing is None:
        session.add(
            AgentModelSetting(
                id=1,
                provider="openai",
                base_url="https://fake-llm.local/v1",
                api_key="test-key",
                model="fake-judge",
            )
        )
        await session.flush()


async def _seed_doc_with_chunks(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    uploader_id: UUID,
    filename: str,
    chunks: list[str],
    title: str | None = None,
    doc_category: str = "other",
    doc_subtype: str | None = None,
    primary_entities: list[dict[str, Any]] | None = None,
    document_number: str | None = None,
    period_label: str | None = None,
    effective_date: str | None = None,
    version_label: str | None = None,
    summary: str | None = None,
    created_at: datetime | None = None,
) -> UUID:
    doc_id = uuid4()
    run_id = uuid4()
    ts = created_at or datetime(2026, 1, 1, tzinfo=UTC)
    digest = sha256(f"{doc_id}:{filename}".encode()).hexdigest()

    doc = Document(
        id=doc_id,
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type="application/pdf",
        size_bytes=4096,
        sha256=digest,
        bucket="raw",
        object_key=f"raw/{doc_id}.pdf",
        created_by_user_id=uploader_id,
        created_at=ts,
    )
    session.add(doc)
    await session.flush()

    run = ProcessingRun(
        id=run_id,
        document_id=doc_id,
        origin_workspace_id=workspace_id,
        job_kind="extract",
        pipeline_version="v1",
        status=RUN_READY,
        chunk_count=len(chunks),
        created_at=ts,
    )
    session.add(run)
    await session.flush()

    doc.active_processing_run_id = run_id

    session.add(
        DocumentWorkspace(
            workspace_id=workspace_id,
            document_id=doc_id,
            filename=filename,
            created_by_user_id=uploader_id,
            created_at=ts,
        )
    )
    session.add(
        DocumentProfile(
            document_id=doc_id,
            processing_run_id=run_id,
            status="enriched",
            title=title or filename,
            doc_category=doc_category,
            doc_subtype=doc_subtype,
            primary_entities=primary_entities or [],
            counterparties=[],
            period_label=period_label,
            effective_date=effective_date,
            document_number=document_number,
            version_label=version_label,
            summary=summary,
            topics=[],
            search_text="",
        )
    )
    for idx, chunk_text in enumerate(chunks, start=1):
        c_hash = sha256(chunk_text.strip().encode()).hexdigest()
        session.add(
            DocumentChunk(
                id=uuid4(),
                origin_workspace_id=workspace_id,
                document_id=doc_id,
                processing_run_id=run_id,
                ordinal=idx,
                text=chunk_text,
                content_hash=c_hash,
                token_count=len(chunk_text.split()),
            )
        )
    await session.flush()
    return doc_id


async def test_chunk_overlap_recalls_renamed_indonesian_revision_and_llm_judge_decides(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    """Zero filename/entity/category overlap: recalled via chunk shingles, judged by LLM."""
    ws_id = entities.legal.id
    shared_body = (
        "Setiap karyawan tetap berhak memperoleh cuti tahunan sebanyak dua belas hari kerja "
        "setelah bekerja selama dua belas bulan berturut turut di perusahaan ini. "
        "Pengajuan cuti wajib disetujui oleh atasan langsung minimal tujuh hari sebelumnya."
    )
    async with db_session_factory() as session:
        await _seed_model_config(session)
        old_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="PP_Internal_2023.pdf",
            title="Peraturan Perusahaan 2023",
            doc_category="other",
            chunks=[
                "Peraturan Perusahaan Tahun 2023 Bab IV Ketentuan Cuti Karyawan. " + shared_body,
            ],
            created_at=datetime(2023, 5, 1, tzinfo=UTC),
        )
        new_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Kebijakan_SDM_Terbaru.pdf",
            title="Pedoman Sumber Daya Manusia Revisi 2026",
            doc_category="other",
            chunks=[
                "Pedoman Sumber Daya Manusia Revisi 2026 menggantikan peraturan 2023. "
                + shared_body
                + " Mulai 2026 kuota cuti ditingkatkan menjadi lima belas hari kerja.",
            ],
            created_at=datetime(2026, 2, 1, tzinfo=UTC),
        )
        await session.commit()

        # Verify model-agnostic text overlap is high directly from chunks.
        ev = await load_document_text_evidence(session, document_ids=[old_id, new_id])
        overlap = compute_text_overlap(ev[old_id], ev[new_id])
        assert overlap is not None and overlap >= 0.50

        fake_response = json.dumps(
            {
                "decisions": [
                    {
                        "candidate_document_id": str(old_id),
                        "relationship": VERSION_RELATION_SUPERSEDES,
                        "newer_document_id": str(new_id),
                        "confidence": 0.94,
                        "reason": "Revisi 2026 replaces the 2023 company leave regulation.",
                    }
                ]
            }
        )
        fake_provider = _FakeJudgeProvider(fake_response)

        def _factory(_cfg: AgentModelConfig, _sid: str) -> _FakeJudgeProvider:
            return fake_provider

        suggestions = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=new_id,
            provider_factory=_factory,
        )
        assert len(fake_provider.calls) == 1
        assert fake_provider.closed is True
        # Excerpts must be wrapped inside <untrusted_document_text>.
        user_msg = fake_provider.calls[0][1]["content"]
        assert "<untrusted_document_text>" in user_msg
        assert "text_overlap_ratio" in user_msg

        assert len(suggestions) == 1
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {old_id, new_id}
        assert suggestions[0].suggested_relation == VERSION_RELATION_SUPERSEDES
        assert suggestions[0].suggested_newer_document_id == new_id
        assert suggestions[0].confidence == pytest.approx(0.94)
        assert "replaces" in suggestions[0].reasons[0].lower()


async def test_llm_judge_rejects_same_company_companion_sows_and_overrides_opaque_direction(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    """LLM judge rejects SOW #1 vs SOW #2 as unrelated and fixes opaque filename direction."""
    ws_id = entities.finance.id
    acme = [{"name": "Acme Corp", "normalized": "acme", "type": "company", "aliases": []}]
    async with db_session_factory() as session:
        await _seed_model_config(session)
        sow1_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_SOW_2025.pdf",
            title="Acme Statement of Work Mobile App",
            doc_category="contract_agreement",
            doc_subtype="Statement of Work",
            primary_entities=acme,
            period_label="2025",
            chunks=["Statement of Work 1 for iOS and Android mobile app build for Acme Corp."],
            created_at=datetime(2025, 2, 1, tzinfo=UTC),
        )
        sow2_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="Acme_SOW_2026.pdf",
            title="Acme Statement of Work Web Portal",
            doc_category="contract_agreement",
            doc_subtype="Statement of Work",
            primary_entities=acme,
            period_label="2026",
            chunks=["Statement of Work 2 for customer web portal redesign for Acme Corp."],
            created_at=datetime(2026, 2, 1, tzinfo=UTC),
        )
        # Opaque book editions uploaded in inverted order (2nd ed uploaded earlier than 1st ed).
        ed2_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="book_upload_a.pdf",
            title="Designing Data-Intensive Applications",
            doc_category="other",
            primary_entities=acme,
            chunks=[
                "Designing Data-Intensive Applications Second Edition 2026. "
                "Reliable scalable and maintainable systems distributed storage consensus."
            ],
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        ed1_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="book_upload_b.pdf",
            title="Designing Data-Intensive Applications",
            doc_category="other",
            primary_entities=acme,
            chunks=[
                "Designing Data-Intensive Applications First Edition 2017. "
                "Reliable scalable and maintainable systems distributed storage consensus."
            ],
            created_at=datetime(2026, 6, 1, tzinfo=UTC),
        )
        await session.commit()

        # 1) SOW #2 vs SOW #1 -> judge vetoes as unrelated.
        veto_provider = _FakeJudgeProvider(
            json.dumps(
                {
                    "decisions": [
                        {
                            "candidate_document_id": str(sow1_id),
                            "relationship": "unrelated",
                            "newer_document_id": None,
                            "confidence": 0.91,
                            "reason": "Distinct SOWs covering separate mobile and web projects.",
                        }
                    ]
                }
            )
        )
        sow_sugs = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=sow2_id,
            provider_factory=lambda _c, _s: veto_provider,
        )
        assert sow_sugs == []

        # 2) Opaque editions -> judge picks ed2_id as newer despite earlier created_at.
        ed_provider = _FakeJudgeProvider(
            json.dumps(
                {
                    "decisions": [
                        {
                            "candidate_document_id": str(ed2_id),
                            "relationship": VERSION_RELATION_SUPERSEDES,
                            "newer_document_id": str(ed2_id),
                            "confidence": 0.96,
                            "reason": "Second Edition (2026) supersedes First Edition (2017).",
                        }
                    ]
                }
            )
        )
        ed_sugs = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=ed1_id,
            provider_factory=lambda _c, _s: ed_provider,
        )
        assert len(ed_sugs) == 1
        assert ed_sugs[0].suggested_relation == VERSION_RELATION_SUPERSEDES
        assert ed_sugs[0].suggested_newer_document_id == ed2_id


@pytest.mark.parametrize(
    "bad_outcome",
    [
        ChatProviderError("upstream down", retryable=True),
        "not valid json at all",
    ],
)
async def test_llm_judge_falls_back_cleanly_to_heuristics_on_failure(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    bad_outcome: str | Exception,
) -> None:
    ws_id = entities.finance.id
    nvda = [
        {"name": "NVIDIA Corporation", "normalized": "nvidia", "type": "company", "aliases": []}
    ]
    async with db_session_factory() as session:
        await _seed_model_config(session)
        q1_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVDA_Q1_FY2027_10Q.pdf",
            title="NVIDIA Form 10-Q Q1 FY2027",
            doc_category="financial_report",
            doc_subtype="Form 10-Q",
            primary_entities=nvda,
            period_label="Q1 FY2027",
            chunks=["NVIDIA Form 10-Q for the quarterly period ended April 26 2026."],
        )
        q2_id = await _seed_doc_with_chunks(
            session,
            workspace_id=ws_id,
            uploader_id=entities.user.id,
            filename="NVDA_Q2_FY2027_10Q.pdf",
            title="NVIDIA Form 10-Q Q2 FY2027",
            doc_category="financial_report",
            doc_subtype="Form 10-Q",
            primary_entities=nvda,
            period_label="Q2 FY2027",
            chunks=["NVIDIA Form 10-Q for the quarterly period ended July 26 2026."],
        )
        await session.commit()

        failing_provider = _FakeJudgeProvider(bad_outcome)
        suggestions = await detect_version_suggestions_for_document(
            session,
            workspace_id=ws_id,
            document_id=q2_id,
            provider_factory=lambda _c, _s: failing_provider,
        )
        assert failing_provider.closed is True
        assert len(suggestions) == 1
        assert {suggestions[0].document_a_id, suggestions[0].document_b_id} == {q1_id, q2_id}
        assert suggestions[0].suggested_relation == VERSION_RELATION_PERIODIC_SERIES
        assert suggestions[0].suggested_newer_document_id == q2_id
