"""Shared builders for the Python test suite.

Every helper here is the single implementation of a pattern that used to be
copy-pasted across several test modules.  They are deliberately permissive
(defaults for every optional field) so a caller can start from the defaults
and override only what the assertion under test cares about.
"""

from __future__ import annotations

from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pymupdf
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.toolkit import ServedSource
from app.core.config import Settings
from app.db.models import AgentModelSetting
from app.infrastructure.storage import ArtifactStorage, ObjectStorage
from app.mcp.runtime import McpRuntime
from app.retrieval.context import ContextRetriever
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.schemas import ContextSource
from app.retrieval.sql import CatalogueReader, RowQuery

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


async def login_headers(
    client: httpx.AsyncClient,
    username: str,
    password: str,
) -> dict[str, str]:
    """Authenticate through the token endpoint and return bearer headers."""
    response = await client.post(
        "/v1/auth/token",
        data={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


def make_pdf(
    page_count: int = 1,
    *,
    width: int = 400,
    height: int = 500,
    text_repeats: int = 12,
) -> bytes:
    """Build a small multi-page PDF with extractable text on every page."""
    document = pymupdf.open()
    try:
        for page_number in range(1, page_count + 1):
            page = document.new_page(width=width, height=height)
            page.insert_text((72, 72), f"Page {page_number} heading", fontsize=20)
            page.insert_text(
                (72, 120),
                "The quick brown fox jumps over the lazy dog. " * text_repeats,
                fontsize=12,
            )
        return document.tobytes()
    finally:
        document.close()


# ---------------------------------------------------------------------------
# Database seeding
# ---------------------------------------------------------------------------


async def seed_model_config(
    db_session_factory: async_sessionmaker[AsyncSession],
    *,
    provider: str = "custom",
    base_url: str = "https://models.example/v1",
    api_key: str = "test-key",
    model: str = "test-model",
) -> None:
    """Insert the singleton agent model setting once, if it is missing."""
    async with db_session_factory() as db:
        if await db.get(AgentModelSetting, 1) is not None:
            return
        db.add(
            AgentModelSetting(
                id=1,
                provider=provider,
                base_url=base_url,
                api_key=api_key,
                model=model,
            )
        )
        await db.commit()


# ---------------------------------------------------------------------------
# MCP runtime
# ---------------------------------------------------------------------------


def make_mcp_runtime(
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    *,
    retriever: ContextRetriever | None = None,
    navigator: DocumentNavigator | None = None,
    row_query: RowQuery | None = None,
    catalogue_reader: CatalogueReader | None = None,
    storage: ObjectStorage | None = None,
    artifact_storage: ArtifactStorage | None = None,
) -> McpRuntime:
    """Assemble an ``McpRuntime`` from only the pieces a test needs.

    Any dependency left out is stored as ``None`` (cast to its declared type)
    so tests that exercise a single runtime member do not have to build the
    whole container.
    """
    return McpRuntime(
        settings=cast(Settings, settings),
        session_factory=cast(async_sessionmaker[AsyncSession], session_factory),
        retriever=cast(ContextRetriever, retriever),
        navigator=cast(DocumentNavigator, navigator),
        row_query=row_query,
        catalogue_reader=cast(CatalogueReader, catalogue_reader),
        storage=cast(ObjectStorage, storage),
        artifact_storage=cast(ArtifactStorage, artifact_storage),
    )


# ---------------------------------------------------------------------------
# Retrieval fakes
# ---------------------------------------------------------------------------


class FakeRetriever(ContextRetriever):
    """A retriever that records calls and replays scripted results.

    It exposes the union of the attributes different suites assert on:
    ``scopes``/``calls`` for the workspace scope, the keyword-argument logs
    (``budgets``, ``min_scores``, ``document_ids``, ``include_superseded_flags``)
    and the ``text_*`` equivalents for ``search_text``.
    """

    def __init__(self) -> None:
        self.scopes: list[list[Any]] = []
        self.calls: list[list[UUID]] = []
        self.budgets: list[int | None] = []
        self.min_scores: list[float | None] = []
        self.document_ids: list[UUID | None] = []
        self.include_superseded_flags: list[bool] = []
        self.as_of_flags: list[date | None] = []
        self.results: list[list[ContextSource]] = []
        self.text_calls: list[tuple[str, list[UUID], int, UUID | None]] = []
        self.text_include_superseded: list[bool] = []
        self.text_as_of_flags: list[date | None] = []
        self.text_results: list[list[ContextSource]] = []
        self.error: Exception | None = None

    async def retrieve(
        self,
        query: str,
        workspace_ids: list[UUID],
        limit: int,
        *,
        budget: int | None = None,
        min_score: float | None = None,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        del query, limit
        self.scopes.append(list(workspace_ids))
        self.calls.append(list(workspace_ids))
        self.budgets.append(budget)
        self.min_scores.append(min_score)
        self.document_ids.append(document_id)
        self.include_superseded_flags.append(include_superseded)
        self.as_of_flags.append(as_of)
        if self.error is not None:
            raise self.error
        return self.results.pop(0) if self.results else []

    async def search_text(
        self,
        query: str,
        workspace_ids: list[UUID],
        limit: int,
        *,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        self.text_calls.append((query, list(workspace_ids), limit, document_id))
        self.text_include_superseded.append(include_superseded)
        self.text_as_of_flags.append(as_of)
        if self.error is not None:
            raise self.error
        return self.text_results.pop(0) if self.text_results else []


# ---------------------------------------------------------------------------
# Source builders
# ---------------------------------------------------------------------------


def make_source(
    *,
    text: str = "text",
    ordinal: int = 0,
    workspace_id: UUID | None = None,
    document_id: UUID | None = None,
    filename: str = "report.pdf",
    section_path: list[str] | None = None,
    page_numbers: list[int] | None = None,
    is_heading_only: bool = False,
    version_status: str | None = None,
    latest_document_id: UUID | None = None,
    latest_filename: str | None = None,
    score: float = 0.9,
    content_hash: str = "a" * 64,
) -> ContextSource:
    """Build a ``ContextSource`` with every identifier defaulted uniquely."""
    return ContextSource(
        workspace_id=workspace_id or uuid4(),
        document_id=document_id or uuid4(),
        processing_run_id=uuid4(),
        chunk_id=uuid4(),
        ordinal=ordinal,
        score=score,
        content_hash=content_hash,
        filename=filename,
        section_path=["Part IV"] if section_path is None else section_path,
        is_heading_only=is_heading_only,
        page_numbers=[1] if page_numbers is None else page_numbers,
        text=text,
        version_status=version_status,
        latest_document_id=latest_document_id,
        latest_filename=latest_filename,
    )


def make_served_source(
    *,
    index: int = 1,
    chunk_id: UUID | None = None,
    document_id: UUID | None = None,
    workspace_id: UUID | None = None,
    filename: str | None = "report.pdf",
    ordinal: int = 3,
    section_path: list[str] | None = None,
    page_numbers: list[int] | None = None,
) -> ServedSource:
    """Build a ``ServedSource`` as a tool would hand it to the model."""
    return ServedSource(
        index=index,
        chunk_id=chunk_id or uuid4(),
        document_id=document_id or uuid4(),
        workspace_id=workspace_id or uuid4(),
        filename=filename,
        ordinal=ordinal,
        section_path=["Revenue"] if section_path is None else section_path,
        page_numbers=[2] if page_numbers is None else page_numbers,
    )


def make_citation_source(
    index: Any,
    *,
    document_id: Any = None,
    workspace_id: Any = None,
    filename: Any = "document.pdf",
    page_numbers: Any = None,
) -> dict[str, Any]:
    """Build the loose source payload the Telegram citation code consumes.

    ``index`` stays untyped on purpose: the keyboard builder is expected to
    reject non-positive, non-integer and boolean indices, so tests must be able
    to pass them.
    """
    return {
        "index": index,
        "document_id": document_id or uuid4(),
        "workspace_id": workspace_id or uuid4(),
        "filename": filename,
        "page_numbers": page_numbers or [],
    }


def make_referenced_doc(
    document_id: str,
    filename: str,
    workspace_id: str = "ws-1",
) -> dict[str, str]:
    """Build one entry of a session's ``referenced_docs`` metadata."""
    return {
        "document_id": document_id,
        "workspace_id": workspace_id,
        "filename": filename,
    }
