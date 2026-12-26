from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    PROFILE_STATUS_ENRICHED,
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    VERSION_SUGGESTION_PENDING,
    Document,
    DocumentProfile,
    DocumentRelation,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentVersionSuggestion,
    DocumentWorkspace,
    WorkspaceMembership,
)
from tests.conftest import SeededEntities
from tests.helpers import login_headers


async def _seed_document(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    uploader_id: UUID,
    filename: str,
    title: str | None = None,
    doc_category: str = "other",
    doc_subtype: str | None = None,
    primary_entities: list[dict[str, Any]] | None = None,
    period_label: str | None = None,
    effective_date: str | None = None,
    deleted: bool = False,
) -> UUID:
    doc_id = uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                origin_workspace_id=workspace_id,
                original_filename=filename,
                detected_media_type="application/pdf",
                size_bytes=2048,
                sha256=uuid4().hex + uuid4().hex,
                bucket="raw",
                object_key=f"raw/{doc_id}",
                created_by_user_id=uploader_id,
                deleted_at=datetime.now(UTC) if deleted else None,
            )
        )
        session.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=doc_id,
                filename=filename,
                created_by_user_id=uploader_id,
                deleted_at=datetime.now(UTC) if deleted else None,
            )
        )
        session.add(
            DocumentProfile(
                document_id=doc_id,
                status=PROFILE_STATUS_ENRICHED,
                title=title or filename,
                doc_category=doc_category,
                doc_subtype=doc_subtype,
                primary_entities=primary_entities or [],
                counterparties=[],
                period_label=period_label,
                effective_date=effective_date,
                search_text=(title or filename).lower(),
            )
        )
    return doc_id


async def _seed_version_group(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    uploader_id: UUID,
    name: str,
    relation_kind: str,
    document_ids: list[UUID],
    version_notes: dict[UUID, str] | None = None,
) -> UUID:
    """Link ``document_ids`` oldest -> newest into one version group."""
    notes = version_notes or {}
    group_id = uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            DocumentVersionGroup(
                id=group_id,
                workspace_id=workspace_id,
                name=name,
                relation_kind=relation_kind,
                created_by_user_id=uploader_id,
            )
        )
        await session.flush()
        for index, document_id in enumerate(document_ids):
            session.add(
                DocumentVersionMember(
                    workspace_id=workspace_id,
                    document_id=document_id,
                    group_id=group_id,
                    version_rank=index + 1,
                    is_latest=index == len(document_ids) - 1,
                    version_note=notes.get(document_id),
                    linked_by_user_id=uploader_id,
                )
            )
    return group_id


async def _seed_relation(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    source_document_id: UUID,
    target_document_id: UUID,
    relation_type: str = "REFERENCES",
    evidence_note: str | None = None,
) -> UUID:
    relation_id = uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            DocumentRelation(
                id=relation_id,
                workspace_id=workspace_id,
                source_document_id=source_document_id,
                target_document_id=target_document_id,
                relation_type=relation_type,
                confidence=1.0,
                evidence_note=evidence_note,
            )
        )
    return relation_id


async def _seed_suggestion(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    document_a_id: UUID,
    document_b_id: UUID,
    suggested_newer_document_id: UUID,
    suggested_relation: str = VERSION_RELATION_SUPERSEDES,
    confidence: float = 0.82,
    reasons: list[str] | None = None,
) -> UUID:
    suggestion_id = uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            DocumentVersionSuggestion(
                id=suggestion_id,
                workspace_id=workspace_id,
                document_a_id=document_a_id,
                document_b_id=document_b_id,
                suggested_newer_document_id=suggested_newer_document_id,
                suggested_relation=suggested_relation,
                confidence=confidence,
                reasons=reasons or [],
                status=VERSION_SUGGESTION_PENDING,
            )
        )
    return suggestion_id


async def _grant_viewer(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    user_id: UUID,
    granted_by_user_id: UUID,
) -> None:
    async with session_factory() as session, session.begin():
        session.add(
            WorkspaceMembership(
                user_id=user_id,
                workspace_id=workspace_id,
                role="viewer",
                granted_by_user_id=granted_by_user_id,
            )
        )


async def test_graph_returns_nodes_and_all_edge_kinds(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ws_id = entities.finance.id
    apple = [{"name": "Apple Inc.", "type": "company", "aliases": []}]

    doc_2024 = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="10-K-2024.pdf",
        title="Apple Inc. Form 10-K FY2024",
        doc_category="financial_report",
        doc_subtype="10-K",
        primary_entities=apple,
        period_label="FY2024",
        effective_date="2024-09-28",
    )
    doc_2025 = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="10-K-2025.pdf",
        title="Apple Inc. Form 10-K FY2025",
        doc_category="financial_report",
        doc_subtype="10-K",
        primary_entities=apple,
        period_label="FY2025",
        effective_date="2025-09-27",
    )
    supersedes_group = await _seed_version_group(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        name="Apple 10-K",
        relation_kind=VERSION_RELATION_SUPERSEDES,
        document_ids=[doc_2024, doc_2025],
        version_notes={doc_2025: "FY2025 revision"},
    )

    doc_q1 = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="invoice-Q1.pdf",
        title="Q1 invoice",
        doc_category="invoice",
        primary_entities=apple,
        period_label="Q1",
    )
    doc_q2 = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="invoice-Q2.pdf",
        title="Q2 invoice",
        doc_category="invoice",
        primary_entities=apple,
        period_label="Q2",
    )
    periodic_group = await _seed_version_group(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        name="Quarterly invoices",
        relation_kind=VERSION_RELATION_PERIODIC_SERIES,
        document_ids=[doc_q1, doc_q2],
        version_notes={doc_q2: "Q2 issuance"},
    )

    doc_amendment = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="lease-amendment.pdf",
        title="Lease amendment",
        doc_category="contract",
    )
    doc_lease = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="lease.pdf",
        title="Master lease",
        doc_category="contract",
    )
    relation_id = await _seed_relation(
        db_session_factory,
        workspace_id=ws_id,
        source_document_id=doc_amendment,
        target_document_id=doc_lease,
        relation_type="AMENDS",
        evidence_note="Section 3 amends lease",
    )

    suggestion_a = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="policy-draft.pdf",
        title="Policy draft",
        doc_category="policy",
        primary_entities=apple,
        period_label="FY2024",
    )
    suggestion_b = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="policy-final.pdf",
        title="Policy final",
        doc_category="policy",
        primary_entities=apple,
        period_label="FY2025",
    )
    suggestion_id = await _seed_suggestion(
        db_session_factory,
        workspace_id=ws_id,
        document_a_id=suggestion_a,
        document_b_id=suggestion_b,
        suggested_newer_document_id=suggestion_b,
        confidence=0.82,
        reasons=["same primary entity", "later period"],
    )

    deleted_doc = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="deleted.pdf",
        title="Deleted document",
        deleted=True,
    )
    deleted_relation_id = await _seed_relation(
        db_session_factory,
        workspace_id=ws_id,
        source_document_id=doc_lease,
        target_document_id=deleted_doc,
        evidence_note="points at a deleted document",
    )

    response = await client.get(
        f"/v1/workspaces/{ws_id}/documents/graph",
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["workspace_id"] == str(ws_id)

    nodes = {node["document_id"]: node for node in payload["nodes"]}
    assert set(nodes) == {
        str(doc_2024),
        str(doc_2025),
        str(doc_q1),
        str(doc_q2),
        str(doc_amendment),
        str(doc_lease),
        str(suggestion_a),
        str(suggestion_b),
    }
    assert str(deleted_doc) not in nodes

    newest = nodes[str(doc_2025)]
    assert newest["filename"] == "10-K-2025.pdf"
    assert newest["title"] == "Apple Inc. Form 10-K FY2025"
    assert newest["doc_category"] == "financial_report"
    assert newest["doc_subtype"] == "10-K"
    assert newest["period_label"] == "FY2025"
    assert newest["effective_date"] == "2025-09-27"
    assert newest["status"] == "ready"
    assert newest["primary_entity"] == "Apple Inc."
    assert newest["version_group_id"] == str(supersedes_group)
    assert newest["version_group_name"] == "Apple 10-K"
    assert newest["version_relation_kind"] == "supersedes"
    assert newest["version_rank"] == 2
    assert newest["version_count"] == 2
    assert newest["is_latest"] is True
    assert newest["is_superseded"] is False

    older = nodes[str(doc_2024)]
    assert older["version_rank"] == 1
    assert older["is_latest"] is False
    assert older["is_superseded"] is True

    edges = {edge["id"]: edge for edge in payload["edges"]}

    supersedes_edge = edges[f"ver:{supersedes_group}:{doc_2025}:{doc_2024}"]
    assert supersedes_edge["kind"] == "version_supersedes"
    assert supersedes_edge["source_document_id"] == str(doc_2025)
    assert supersedes_edge["target_document_id"] == str(doc_2024)
    assert supersedes_edge["relation_type"] == "supersedes"
    assert supersedes_edge["group_id"] == str(supersedes_group)
    assert supersedes_edge["label"] == "FY2025 revision"

    periodic_edge = edges[f"ver:{periodic_group}:{doc_q2}:{doc_q1}"]
    assert periodic_edge["kind"] == "version_periodic_series"
    assert periodic_edge["source_document_id"] == str(doc_q2)
    assert periodic_edge["target_document_id"] == str(doc_q1)
    assert periodic_edge["relation_type"] == "periodic_series"

    relation_edge = edges[f"rel:{relation_id}"]
    assert relation_edge["kind"] == "relation"
    assert relation_edge["relation_id"] == str(relation_id)
    assert relation_edge["source_document_id"] == str(doc_amendment)
    assert relation_edge["target_document_id"] == str(doc_lease)
    assert relation_edge["relation_type"] == "AMENDS"
    assert relation_edge["confidence"] == 1.0
    assert relation_edge["label"] == "Section 3 amends lease"

    suggestion_edge = edges[f"sug:{suggestion_id}"]
    assert suggestion_edge["kind"] == "suggestion"
    assert suggestion_edge["suggestion_id"] == str(suggestion_id)
    assert suggestion_edge["source_document_id"] == str(suggestion_b)
    assert suggestion_edge["target_document_id"] == str(suggestion_a)
    assert suggestion_edge["relation_type"] == "supersedes"
    assert suggestion_edge["suggested_relation"] == "supersedes"
    assert suggestion_edge["confidence"] == pytest.approx(0.82)
    assert suggestion_edge["reasons"] == ["same primary entity", "later period"]

    assert f"rel:{deleted_relation_id}" not in edges
    for edge in payload["edges"]:
        assert edge["source_document_id"] != str(deleted_doc)
        assert edge["target_document_id"] != str(deleted_doc)


async def test_graph_enforces_workspace_membership(
    client: httpx.AsyncClient,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ws_id = entities.finance.id
    await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="report.pdf",
        title="Report",
    )
    outsider_headers = await login_headers(
        client, "admin", "admin-correct-password"
    )
    response = await client.get(
        f"/v1/workspaces/{ws_id}/documents/graph",
        headers=outsider_headers,
    )
    assert response.status_code == 404
    assert response.json()["code"] == "workspace_not_found"


async def test_create_document_relation_creates_upserts_and_validates(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ws_id = entities.finance.id
    doc_source = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="source.pdf",
        title="Source",
    )
    doc_target = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="target.pdf",
        title="Target",
    )

    created = await client.post(
        f"/v1/workspaces/{ws_id}/documents/relations",
        headers=auth_headers,
        json={
            "source_document_id": str(doc_source),
            "target_document_id": str(doc_target),
            "relation_type": "REFERENCES",
            "evidence_note": "  see appendix  ",
        },
    )
    assert created.status_code == 201, created.text
    relation = created.json()
    assert relation["workspace_id"] == str(ws_id)
    assert relation["source_document_id"] == str(doc_source)
    assert relation["target_document_id"] == str(doc_target)
    assert relation["relation_type"] == "REFERENCES"
    assert relation["confidence"] == 1.0
    assert relation["evidence_note"] == "see appendix"
    assert relation["created_at"]

    duplicated = await client.post(
        f"/v1/workspaces/{ws_id}/documents/relations",
        headers=auth_headers,
        json={
            "source_document_id": str(doc_source),
            "target_document_id": str(doc_target),
            "relation_type": "REFERENCES",
            "evidence_note": "updated note",
        },
    )
    assert duplicated.status_code == 201, duplicated.text
    assert duplicated.json()["id"] == relation["id"]
    assert duplicated.json()["evidence_note"] == "updated note"
    assert duplicated.json()["confidence"] == 1.0
    async with db_session_factory() as session:
        count = len(
            (
                await session.scalars(
                    select(DocumentRelation).where(
                        DocumentRelation.workspace_id == ws_id,
                        DocumentRelation.source_document_id == doc_source,
                        DocumentRelation.target_document_id == doc_target,
                    )
                )
            ).all()
        )
    assert count == 1

    self_loop = await client.post(
        f"/v1/workspaces/{ws_id}/documents/relations",
        headers=auth_headers,
        json={
            "source_document_id": str(doc_source),
            "target_document_id": str(doc_source),
            "relation_type": "REFERENCES",
        },
    )
    assert self_loop.status_code == 422
    assert self_loop.json()["code"] == "invalid_document_relation"

    legal_doc = await _seed_document(
        db_session_factory,
        workspace_id=entities.legal.id,
        uploader_id=entities.user.id,
        filename="other-workspace.pdf",
        title="Other workspace",
    )
    cross_workspace = await client.post(
        f"/v1/workspaces/{ws_id}/documents/relations",
        headers=auth_headers,
        json={
            "source_document_id": str(doc_source),
            "target_document_id": str(legal_doc),
            "relation_type": "REFERENCES",
        },
    )
    assert cross_workspace.status_code == 404
    assert cross_workspace.json()["code"] == "document_not_found"

    await _grant_viewer(
        db_session_factory,
        workspace_id=ws_id,
        user_id=entities.second_user.id,
        granted_by_user_id=entities.user.id,
    )
    viewer_headers = await login_headers(client, "bob", "another-correct-password")
    forbidden = await client.post(
        f"/v1/workspaces/{ws_id}/documents/relations",
        headers=viewer_headers,
        json={
            "source_document_id": str(doc_source),
            "target_document_id": str(doc_target),
            "relation_type": "REFERENCES",
        },
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "insufficient_workspace_permission"


async def test_delete_document_relation_and_not_found_cases(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ws_id = entities.finance.id
    doc_source = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="a.pdf",
        title="A",
    )
    doc_target = await _seed_document(
        db_session_factory,
        workspace_id=ws_id,
        uploader_id=entities.user.id,
        filename="b.pdf",
        title="B",
    )
    created = await client.post(
        f"/v1/workspaces/{ws_id}/documents/relations",
        headers=auth_headers,
        json={
            "source_document_id": str(doc_source),
            "target_document_id": str(doc_target),
            "relation_type": "SUPERSEDES",
        },
    )
    assert created.status_code == 201, created.text
    relation_id = created.json()["id"]

    deleted = await client.delete(
        f"/v1/workspaces/{ws_id}/documents/relations/{relation_id}",
        headers=auth_headers,
    )
    assert deleted.status_code == 204
    async with db_session_factory() as session:
        assert await session.get(DocumentRelation, UUID(relation_id)) is None

    missing = await client.delete(
        f"/v1/workspaces/{ws_id}/documents/relations/{uuid4()}",
        headers=auth_headers,
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "document_relation_not_found"

    legal_source = await _seed_document(
        db_session_factory,
        workspace_id=entities.legal.id,
        uploader_id=entities.user.id,
        filename="legal-a.pdf",
        title="Legal A",
    )
    legal_target = await _seed_document(
        db_session_factory,
        workspace_id=entities.legal.id,
        uploader_id=entities.user.id,
        filename="legal-b.pdf",
        title="Legal B",
    )
    legal_relation_id = await _seed_relation(
        db_session_factory,
        workspace_id=entities.legal.id,
        source_document_id=legal_source,
        target_document_id=legal_target,
    )
    other_workspace = await client.delete(
        f"/v1/workspaces/{ws_id}/documents/relations/{legal_relation_id}",
        headers=auth_headers,
    )
    assert other_workspace.status_code == 404
    assert other_workspace.json()["code"] == "document_relation_not_found"
