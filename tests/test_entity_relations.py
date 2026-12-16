"""Tests for workspace entities, cross-document relations, and traversal (issue #19)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    ENTITY_ROLE_MENTIONED,
    ENTITY_ROLE_PRIMARY,
    JOB_EXTRACT,
    PROFILE_STATUS_ENRICHED,
    RELATION_AMENDS,
    RELATION_EXHIBITS_OF,
    RELATION_REFERENCES,
    RUN_READY,
    Document,
    DocumentEntity,
    DocumentProfile,
    DocumentRelation,
    DocumentWorkspace,
    ProcessingRun,
    WorkspaceEntity,
)
from app.documents.intelligence import (
    extract_heuristic_references,
    normalize_entity_entries,
    normalize_referenced_documents,
)
from app.documents.relations import (
    backfill_workspace_relations,
    cleanup_document_relations_on_unlink,
    sync_document_entities_and_relations,
)
from app.mcp.schemas import FindRelatedDocumentsOutput
from app.retrieval.relations import find_related_documents
from tests.conftest import SeededEntities
from tests.test_mcp import McpEnv, _call, text_of
from tests.test_mcp import mcp as _shared_mcp_fixture  # noqa: F401


async def _seed_doc_with_profile(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    uploader_id: UUID,
    filename: str,
    title: str,
    doc_category: str = "contract_agreement",
    document_number: str | None = None,
    effective_date: str | None = None,
    primary_entities: list[dict[str, Any]] | None = None,
    counterparties: list[dict[str, Any]] | None = None,
    mentioned_entities: list[dict[str, Any]] | None = None,
    referenced_documents: list[dict[str, Any]] | None = None,
    existing_doc_id: UUID | None = None,
) -> UUID:
    doc_id = existing_doc_id or uuid4()
    if existing_doc_id is None:
        run_id = uuid4()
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
        run = ProcessingRun(
            id=run_id,
            document_id=doc_id,
            origin_workspace_id=workspace_id,
            job_kind=JOB_EXTRACT,
            pipeline_version="v1",
            status=RUN_READY,
        )
        session.add_all([doc, run])
        await session.flush()
        doc.active_processing_run_id = run_id

        profile = DocumentProfile(
            document_id=doc_id,
            processing_run_id=run_id,
            status=PROFILE_STATUS_ENRICHED,
            title=title,
            doc_category=doc_category,
            primary_entities=normalize_entity_entries(primary_entities or []),
            counterparties=normalize_entity_entries(counterparties or []),
            mentioned_entities=normalize_entity_entries(mentioned_entities or []),
            referenced_documents=normalize_referenced_documents(
                referenced_documents or [], own_document_number=document_number
            ),
            document_number=document_number,
            effective_date=effective_date,
            topics=[],
            search_text=title.lower(),
        )
        session.add(profile)

    session.add(
        DocumentWorkspace(
            workspace_id=workspace_id,
            document_id=doc_id,
            filename=filename,
            created_by_user_id=uploader_id,
        )
    )
    await session.flush()
    return doc_id


def test_extract_heuristic_references_detects_typed_edges() -> None:
    text = (
        "This Amendment 2 amends MSA-2025-009 dated January 15, 2025. "
        "Exhibit A to MSA-2025-009 defines SLA targets. "
        "Billed pursuant to INV-1042 and supersedes SOP-HR-014."
    )
    refs = extract_heuristic_references(text, own_document_number="AMD-2026-02")
    by_rel = {(r["relation_type"], r["target_document_number"]) for r in refs}
    assert (RELATION_AMENDS, "MSA-2025-009") in by_rel
    assert (RELATION_EXHIBITS_OF, "MSA-2025-009") in by_rel
    assert (RELATION_REFERENCES, "INV-1042") in by_rel
    assert ("SUPERSEDES", "SOP-HR-014") in by_rel


async def test_entity_disambiguation_merges_variants_and_isolates_workspaces(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as session:
        doc1 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="msa.pdf",
            title="Master Services Agreement",
            document_number="MSA-2025-009",
            primary_entities=[{"name": "Retriv Labs Inc.", "type": "company", "aliases": []}],
            counterparties=[{"name": "Acme Corp.", "type": "company", "aliases": ["ACME"]}],
            mentioned_entities=[{"name": "AWS", "type": "company", "aliases": []}],
        )
        doc2 = await _seed_doc_with_profile(
            session,
            workspace_id=entities.finance.id,
            uploader_id=entities.user.id,
            filename="invoice.pdf",
            title="Acme Invoice",
            doc_category="invoice_receipt",
            document_number="INV-1042",
            counterparties=[
                {"name": "ACME Corporation", "type": "company", "aliases": ["Acme Global"]}
            ],
        )
        # Same entity name in a separate workspace must stay completely isolated.
        doc_other_ws = await _seed_doc_with_profile(
            session,
            workspace_id=entities.legal.id,
            uploader_id=entities.second_user.id,
            filename="eng_acme.pdf",
            title="Engineering Acme Spec",
            primary_entities=[{"name": "Acme Corp.", "type": "company", "aliases": []}],
        )

        await sync_document_entities_and_relations(
            session, workspace_id=entities.finance.id, document_id=doc1
        )
        await sync_document_entities_and_relations(
            session, workspace_id=entities.finance.id, document_id=doc2
        )
        await sync_document_entities_and_relations(
            session, workspace_id=entities.legal.id, document_id=doc_other_ws
        )
        await session.commit()

        finance_acmes = list(
            (
                await session.scalars(
                    select(WorkspaceEntity).where(
                        WorkspaceEntity.workspace_id == entities.finance.id,
                        WorkspaceEntity.normalized_name == "acme",
                    )
                )
            ).all()
        )
        assert len(finance_acmes) == 1
        assert "ACME Corporation" in finance_acmes[0].aliases
        assert "Acme Global" in finance_acmes[0].aliases

        # Short name or alias resolves both finance docs, never legal's.
        short_match = await find_related_documents(
            session,
            workspace_ids=[entities.finance.id],
            entity="ACME",
            max_hops=1,
        )
        assert short_match.status == "found"
        assert {d.document_id for d in short_match.seed_documents} == {doc1, doc2}

        result = await find_related_documents(
            session,
            workspace_ids=[entities.finance.id],
            entity="Acme Global",
            max_hops=1,
        )
        assert result.status == "found"
        assert len(result.matched_entities) == 1
        assert result.matched_entities[0].workspace_id == entities.finance.id
        assert {d.document_id for d in result.seed_documents} == {doc1, doc2}
        assert doc_other_ws not in {d.document_id for d in result.seed_documents}

        # Mentioned entity ("AWS") is excluded by default, included when include_mentioned=True.
        aws_default = await find_related_documents(
            session,
            workspace_ids=[entities.finance.id],
            entity="AWS",
        )
        assert aws_default.status == "no_qualifying_evidence"

        aws_included = await find_related_documents(
            session,
            workspace_ids=[entities.finance.id],
            entity="AWS",
            include_mentioned=True,
        )
        assert aws_included.status == "found"
        assert [d.document_id for d in aws_included.seed_documents] == [doc1]
        assert aws_included.seed_documents[0].roles == [ENTITY_ROLE_MENTIONED]


async def test_multi_hop_traversal_reverse_upload_as_of_cycles_and_zero_paths(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_id = entities.finance.id
    user_id = entities.user.id

    async with db_session_factory() as session:
        # Upload Amendment 2 BEFORE MSA-2025-009 to verify reverse-order edge linking.
        amendment2 = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=user_id,
            filename="amendment_2.pdf",
            title="Amendment 2 to MSA",
            document_number="AMD-2026-02",
            effective_date="2026-06-01",
            counterparties=[{"name": "Acme Corp.", "type": "company", "aliases": []}],
            referenced_documents=[
                {
                    "relation_type": RELATION_AMENDS,
                    "target_document_number": "MSA-2025-009",
                    "confidence": 0.96,
                    "evidence_note": "Amends payment terms of MSA-2025-009",
                }
            ],
        )
        await sync_document_entities_and_relations(
            session, workspace_id=ws_id, document_id=amendment2
        )

        msa = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=user_id,
            filename="msa_2025_009.pdf",
            title="Master Services Agreement",
            document_number="MSA-2025-009",
            effective_date="2025-01-15",
            primary_entities=[{"name": "Retriv Labs", "type": "company", "aliases": []}],
            counterparties=[{"name": "Acme Corp.", "type": "company", "aliases": ["Acme"]}],
        )
        await sync_document_entities_and_relations(session, workspace_id=ws_id, document_id=msa)

        exhibit_a = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=user_id,
            filename="exhibit_a_sla.pdf",
            title="Exhibit A SLA",
            document_number="EXH-2025-A",
            effective_date="2025-01-15",
            referenced_documents=[
                {
                    "relation_type": RELATION_EXHIBITS_OF,
                    "target_document_number": "MSA-2025-009",
                    "confidence": 0.92,
                }
            ],
        )
        await sync_document_entities_and_relations(
            session, workspace_id=ws_id, document_id=exhibit_a
        )

        future_amendment = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=user_id,
            filename="amendment_3_future.pdf",
            title="Amendment 3 Future",
            document_number="AMD-2026-03",
            effective_date="2026-08-01",
            referenced_documents=[
                {
                    "relation_type": RELATION_AMENDS,
                    "target_document_number": "MSA-2025-009",
                    "confidence": 0.95,
                }
            ],
        )
        await sync_document_entities_and_relations(
            session, workspace_id=ws_id, document_id=future_amendment
        )

        # 2-hop document: Invoice -> Amendment 2 -> MSA
        invoice = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=user_id,
            filename="inv_1042.pdf",
            title="Invoice INV-1042",
            doc_category="invoice_receipt",
            document_number="INV-1042",
            effective_date="2026-06-20",
            referenced_documents=[
                {
                    "relation_type": RELATION_REFERENCES,
                    "target_document_number": "AMD-2026-02",
                    "confidence": 0.95,
                    "evidence_note": "Billed under Amendment 2 rates",
                }
            ],
        )
        await sync_document_entities_and_relations(session, workspace_id=ws_id, document_id=invoice)

        # Isolated doc with zero relations
        isolated = await _seed_doc_with_profile(
            session,
            workspace_id=ws_id,
            uploader_id=user_id,
            filename="standalone_note.pdf",
            title="Standalone Note",
            effective_date="2026-01-01",
        )
        await sync_document_entities_and_relations(
            session, workspace_id=ws_id, document_id=isolated
        )
        await session.commit()

        # 1-hop from MSA as_of 2026-07-05: gets Amendment 2 and Exhibit A,
        # excluding future Amendment 3 and 2-hop Invoice.
        hop1 = await find_related_documents(
            session,
            workspace_ids=[ws_id],
            document_id=msa,
            max_hops=1,
            as_of="2026-07-05",
        )
        assert hop1.status == "found"
        assert {d.document_id for d in hop1.related_documents} == {amendment2, exhibit_a}
        assert future_amendment not in {d.document_id for d in hop1.related_documents}
        assert invoice not in {d.document_id for d in hop1.related_documents}

        # 2-hop from MSA as_of 2026-07-05: reaches Invoice via Amendment 2.
        hop2 = await find_related_documents(
            session,
            workspace_ids=[ws_id],
            document_id=msa,
            max_hops=2,
            as_of="2026-07-05",
        )
        assert hop2.status == "found"
        assert {d.document_id for d in hop2.related_documents} == {amendment2, exhibit_a, invoice}
        invoice_paths = [p for p in hop2.paths if p.end_document_id == invoice]
        assert len(invoice_paths) == 1
        assert invoice_paths[0].hops == 2
        assert [s.relation_type for s in invoice_paths[0].steps] == [
            RELATION_AMENDS,
            RELATION_REFERENCES,
        ]

        # Relation filter: AMENDS only -> returns only Amendment 2.
        amends_only = await find_related_documents(
            session,
            workspace_ids=[ws_id],
            document_id=msa,
            relation_types=[RELATION_AMENDS],
            max_hops=2,
            as_of="2026-07-05",
        )
        assert {d.document_id for d in amends_only.related_documents} == {amendment2}

        # Cycle safety: add reciprocal edge MSA --[REFERENCES]--> Amendment 2.
        session.add(
            DocumentRelation(
                workspace_id=ws_id,
                source_document_id=msa,
                target_document_id=amendment2,
                relation_type=RELATION_REFERENCES,
                confidence=0.9,
            )
        )
        await session.commit()
        cycled = await find_related_documents(
            session,
            workspace_ids=[ws_id],
            document_id=msa,
            max_hops=2,
            as_of="2026-07-05",
        )
        assert cycled.status == "found"
        assert msa not in {d.document_id for d in cycled.related_documents}

        # 0-path certified abstention for isolated doc & unknown entity.
        zero_doc = await find_related_documents(
            session,
            workspace_ids=[ws_id],
            document_id=isolated,
            max_hops=2,
        )
        assert zero_doc.status == "no_qualifying_evidence"
        assert zero_doc.paths == []

        zero_entity = await find_related_documents(
            session,
            workspace_ids=[ws_id],
            entity="Nonexistent Holdings LLC",
            max_hops=2,
        )
        assert zero_entity.status == "no_qualifying_evidence"
        assert zero_entity.paths == []


async def test_unlink_cleanup_and_idempotent_backfill(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    ws_a = entities.finance.id
    ws_b = entities.legal.id

    async with db_session_factory() as session:
        shared_msa = await _seed_doc_with_profile(
            session,
            workspace_id=ws_a,
            uploader_id=entities.user.id,
            filename="shared_msa.pdf",
            title="Shared MSA",
            document_number="MSA-SHARED-1",
            primary_entities=[{"name": "UniqueCo Ltd.", "type": "company", "aliases": []}],
        )
        # Attach the exact same canonical Document to workspace B.
        await _seed_doc_with_profile(
            session,
            workspace_id=ws_b,
            uploader_id=entities.second_user.id,
            filename="shared_msa_eng.pdf",
            title="Shared MSA",
            existing_doc_id=shared_msa,
        )
        amend_a = await _seed_doc_with_profile(
            session,
            workspace_id=ws_a,
            uploader_id=entities.user.id,
            filename="amend_a.pdf",
            title="Amendment A",
            referenced_documents=[
                {
                    "relation_type": RELATION_AMENDS,
                    "target_document_number": "MSA-SHARED-1",
                    "confidence": 0.95,
                }
            ],
        )
        await session.commit()

        # Backfill both workspaces twice to verify idempotency.
        stats_a1 = await backfill_workspace_relations(session, workspace_id=ws_a)
        stats_a2 = await backfill_workspace_relations(session, workspace_id=ws_a)
        stats_b = await backfill_workspace_relations(session, workspace_id=ws_b)
        assert stats_a1.documents_processed == 2
        assert stats_a2.documents_processed == 2
        assert stats_b.documents_processed == 1

        rel_count_a = len(
            (
                await session.scalars(
                    select(DocumentRelation).where(DocumentRelation.workspace_id == ws_a)
                )
            ).all()
        )
        assert rel_count_a == 1

        # Unlink shared_msa from workspace A: A's edges/orphans vanish, B stays intact.
        await cleanup_document_relations_on_unlink(
            session, workspace_id=ws_a, document_id=shared_msa
        )
        await session.commit()

        assert (
            await session.scalars(
                select(DocumentRelation).where(DocumentRelation.workspace_id == ws_a)
            )
        ).all() == []
        assert (
            await session.scalars(
                select(WorkspaceEntity).where(WorkspaceEntity.workspace_id == ws_a)
            )
        ).all() == []
        # Workspace B still retains its own canonical entity & link.
        ws_b_entities = (
            await session.scalars(
                select(WorkspaceEntity).where(WorkspaceEntity.workspace_id == ws_b)
            )
        ).all()
        assert len(ws_b_entities) == 1
        assert ws_b_entities[0].normalized_name == "uniqueco"
        assert (
            await session.scalars(
                select(DocumentEntity).where(
                    DocumentEntity.workspace_id == ws_b,
                    DocumentEntity.document_id == shared_msa,
                    DocumentEntity.role == ENTITY_ROLE_PRIMARY,
                )
            )
        ).first() is not None
        assert amend_a is not None


async def test_mcp_find_related_documents_structured_and_workspace_isolated(
    mcp: McpEnv,
) -> None:
    ws_finance = mcp.entities.finance.id
    ws_eng = mcp.entities.legal.id

    async with mcp.session_factory() as session:
        msa_id = await _seed_doc_with_profile(
            session,
            workspace_id=ws_finance,
            uploader_id=mcp.entities.user.id,
            filename="finance_msa.pdf",
            title="Finance MSA",
            document_number="MSA-FIN-01",
            effective_date="2025-02-01",
            counterparties=[{"name": "Globex Corp.", "type": "company", "aliases": ["Globex"]}],
        )
        amend_id = await _seed_doc_with_profile(
            session,
            workspace_id=ws_finance,
            uploader_id=mcp.entities.user.id,
            filename="finance_amend.pdf",
            title="Finance Amendment 1",
            document_number="AMD-FIN-01",
            effective_date="2025-05-01",
            referenced_documents=[
                {
                    "relation_type": RELATION_AMENDS,
                    "target_document_number": "MSA-FIN-01",
                    "confidence": 0.95,
                }
            ],
        )
        await sync_document_entities_and_relations(
            session, workspace_id=ws_finance, document_id=msa_id
        )
        await sync_document_entities_and_relations(
            session, workspace_id=ws_finance, document_id=amend_id
        )
        await session.commit()

    # Alice (finance) traverses Globex -> MSA -> Amendment 1.
    raw = await _call(
        mcp,
        "find_related_documents",
        key=mcp.alice_key,
        entity="Globex",
        max_hops=1,
    )
    assert raw["isError"] is False, text_of(raw)
    payload = FindRelatedDocumentsOutput.model_validate(raw["structuredContent"])
    assert json.loads(json.dumps(raw["structuredContent"])) == raw["structuredContent"]
    assert payload.status == "found"
    assert [d.document_id for d in payload.seed_documents] == [str(msa_id)]
    assert [d.document_id for d in payload.related_documents] == [str(amend_id)]
    assert len(payload.paths) == 1
    assert payload.paths[0].steps[0].relation_type == RELATION_AMENDS

    # Bob (engineering only) sees zero evidence for Globex or finance's MSA.
    bob_raw = await _call(
        mcp,
        "find_related_documents",
        key=mcp.bob_key,
        entity="Globex",
        max_hops=2,
    )
    assert bob_raw["isError"] is False
    bob_payload = FindRelatedDocumentsOutput.model_validate(bob_raw["structuredContent"])
    assert bob_payload.status == "no_qualifying_evidence"
    assert bob_payload.paths == []
    assert ws_eng != ws_finance


async def test_find_related_documents_rejects_invalid_inputs(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as session:
        with pytest.raises(ValueError, match="Provide either document_id or entity"):
            await find_related_documents(session, workspace_ids=[entities.finance.id])
        with pytest.raises(ValueError, match="max_hops"):
            await find_related_documents(
                session,
                workspace_ids=[entities.finance.id],
                entity="Acme",
                max_hops=3,
            )
        with pytest.raises(ValueError, match="Unsupported relation_type"):
            await find_related_documents(
                session,
                workspace_ids=[entities.finance.id],
                entity="Acme",
                relation_types=["INVENTED_EDGE"],
            )
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            await find_related_documents(
                session,
                workspace_ids=[entities.finance.id],
                entity="Acme",
                as_of="07/05/2026",
            )
