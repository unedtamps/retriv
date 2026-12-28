import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    EMBEDDING_INDEXED,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentWorkspace,
    ProcessingRun,
)
from app.retrieval.context import attach_version_signals
from app.retrieval.schemas import ContextSource, NavigationWindow
from app.retrieval.sql import ROW_STORED_MEDIA_TYPES


class DocumentNotFound(RuntimeError):
    """No readable document matches, or the caller may not see it.

    One message for both, deliberately: naming a document that exists elsewhere
    must be indistinguishable from naming one that does not exist.
    """


class DocumentNotNavigable(RuntimeError):
    """The document has no chunk stream to read.

    A CSV is stored as rows, not chunks, so reading it in reading order is not a
    thing this server can do. Saying so and naming the tool that can is more use
    to the caller than a generic failure.
    """


MAX_OUTLINE_CHUNKS = 20_000
"""How many chunk positions one outline may scan.

An outline reads positions, not text, so a row is a few dozen bytes; twenty
thousand of them is a document far longer than any the pipeline has seen and
still bounded. The cap is what keeps a pathological file from turning a
metadata call into a memory problem.
"""


@dataclass(frozen=True)
class OutlineSection:
    section_key: str
    section_path: list[str]
    ordinal: int
    page: int | None
    chunks: int


@dataclass(frozen=True)
class DocumentOutline:
    filename: str
    document_id: UUID
    sections: list[OutlineSection]
    section_count: int
    total_chunks: int
    page_count: int
    truncated: bool
    workspace_id: UUID | None = None

    @property
    def has_headings(self) -> bool:
        return self.section_count > 0


def _embedding_join() -> Any:
    return and_(
        ChunkEmbedding.chunk_id == DocumentChunk.id,
        ChunkEmbedding.origin_workspace_id == DocumentChunk.origin_workspace_id,
        ChunkEmbedding.document_id == DocumentChunk.document_id,
        ChunkEmbedding.processing_run_id == DocumentChunk.processing_run_id,
    )


class DocumentNavigator:
    def __init__(
        self,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._settings = settings
        self._sessions = session_factory

    async def read_window(
        self,
        *,
        document_id: UUID,
        workspace_ids: list[UUID],
        start_ordinal: int = 0,
        limit: int = 20,
    ) -> NavigationWindow:
        if not workspace_ids:
            raise DocumentNotFound("No readable document is in scope.")
        if len(workspace_ids) != len(set(workspace_ids)):
            raise DocumentNotFound("The workspace scope contains duplicate IDs.")
        if start_ordinal < 0 or limit < 1:
            raise ValueError("start_ordinal must be >= 0 and limit must be >= 1")

        try:
            async with self._sessions() as session:
                row = (
                    await session.execute(
                        select(
                            Document,
                            DocumentWorkspace.workspace_id,
                            DocumentWorkspace.filename,
                            ProcessingRun.chunk_count,
                        )
                        .join(
                            DocumentWorkspace,
                            DocumentWorkspace.document_id == Document.id,
                        )
                        .outerjoin(
                            ProcessingRun,
                            ProcessingRun.id == Document.active_processing_run_id,
                        )
                        .where(
                            Document.id == document_id,
                            DocumentWorkspace.workspace_id.in_(workspace_ids),
                            DocumentWorkspace.deleted_at.is_(None),
                        )
                        .order_by(DocumentWorkspace.workspace_id.asc())
                        .limit(1)
                    )
                ).first()
                if row is None:
                    raise DocumentNotFound("No readable document matches that id in this scope.")
                document, workspace_id, filename, run_chunk_count = row
                if document.deleted_at is not None:
                    raise DocumentNotFound(
                        "That document is being deleted and can no longer be read."
                    )
                if document.detected_media_type in ROW_STORED_MEDIA_TYPES:
                    raise DocumentNotNavigable(
                        "That file is a CSV, workbook or JSON data file, which is stored as rows "
                        "rather than text. Use list_queryable_files to see its "
                        "columns, then query_rows to ask questions of the data."
                    )
                run_id = document.active_processing_run_id
                if run_id is None:
                    raise DocumentNotFound(
                        "That document is not indexed yet, so it has no text to read."
                    )

                total = int(run_chunk_count or 0)
                if total <= 0:
                    total = int(
                        await session.scalar(
                            select(func.count())
                            .select_from(DocumentChunk)
                            .where(DocumentChunk.processing_run_id == run_id)
                        )
                        or 0
                    )
                rows = (
                    await session.execute(
                        self._window_query(run_id, start_ordinal, limit)
                    )
                ).all()
                window = self._to_window(
                    rows,
                    total=int(total or 0),
                    workspace_id=workspace_id,
                    filename=filename,
                )
                if window.sources:
                    enriched = await attach_version_signals(session, window.sources)
                    window = NavigationWindow(
                        sources=enriched,
                        total=window.total,
                        next_ordinal=window.next_ordinal,
                        workspace_id=workspace_id,
                        filename=filename,
                    )
        except (DocumentNotFound, DocumentNotNavigable):
            raise
        except (SQLAlchemyError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise DocumentNotFound("That document could not be read.") from exc

        return window

    async def outline(
        self,
        *,
        document_id: UUID,
        workspace_ids: list[UUID],
        limit: int = 200,
    ) -> DocumentOutline:
        if not workspace_ids:
            raise DocumentNotFound("No readable document is in scope.")
        if len(workspace_ids) != len(set(workspace_ids)):
            raise DocumentNotFound("The workspace scope contains duplicate IDs.")
        if limit < 1:
            raise ValueError("limit must be >= 1")

        try:
            async with self._sessions() as session:
                row = (
                    await session.execute(
                        select(
                            Document,
                            DocumentWorkspace.workspace_id,
                            DocumentWorkspace.filename,
                            ProcessingRun.chunk_count,
                        )
                        .join(
                            DocumentWorkspace,
                            DocumentWorkspace.document_id == Document.id,
                        )
                        .outerjoin(
                            ProcessingRun,
                            ProcessingRun.id == Document.active_processing_run_id,
                        )
                        .where(
                            Document.id == document_id,
                            DocumentWorkspace.workspace_id.in_(workspace_ids),
                            DocumentWorkspace.deleted_at.is_(None),
                        )
                        .order_by(DocumentWorkspace.workspace_id.asc())
                        .limit(1)
                    )
                ).first()
                if row is None:
                    raise DocumentNotFound("No readable document matches that id in this scope.")
                document, workspace_id, filename, run_chunk_count = row
                if document.deleted_at is not None:
                    raise DocumentNotFound(
                        "That document is being deleted and can no longer be read."
                    )
                if document.detected_media_type in ROW_STORED_MEDIA_TYPES:
                    raise DocumentNotNavigable(
                        "That file is a CSV, workbook or JSON data file, which is stored as rows "
                        "rather than text. Use list_queryable_files to see its "
                        "columns, then query_rows to ask questions of the data."
                    )
                run_id = document.active_processing_run_id
                if run_id is None:
                    raise DocumentNotFound(
                        "That document is not indexed yet, so it has no sections to list."
                    )

                total = int(run_chunk_count or 0)
                if total <= 0:
                    total = int(
                        await session.scalar(
                            select(func.count())
                            .select_from(DocumentChunk)
                            .where(DocumentChunk.processing_run_id == run_id)
                        )
                        or 0
                    )
                outline_data = await self._outline_in_session(
                    session,
                    run_id=run_id,
                    filename=filename,
                    document_id=document_id,
                    total=int(total or 0),
                    limit=limit,
                    workspace_id=workspace_id,
                )
        except (DocumentNotFound, DocumentNotNavigable):
            raise
        except (SQLAlchemyError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise DocumentNotFound("That document could not be outlined.") from exc

        return outline_data

    async def document_stats_in_session(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
    ) -> tuple[int, int]:
        """Return ``(page_count, section_count)`` via SQL without loading chunks into Python."""
        section_count = int(
            await session.scalar(
                select(func.count(func.distinct(DocumentChunk.section_key))).where(
                    DocumentChunk.processing_run_id == run_id,
                    DocumentChunk.section_key != "",
                    DocumentChunk.section_key != "[]",
                )
            )
            or 0
        )
        page_count = await self._max_page_in_session(session, run_id=run_id)
        return page_count, section_count

    async def _max_page_in_session(self, session: AsyncSession, *, run_id: UUID) -> int:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            max_pg = await session.scalar(
                text(
                    "SELECT COALESCE(MAX(p::int), 0) "
                    "FROM document_chunks dc, "
                    "LATERAL jsonb_array_elements_text(dc.page_numbers) AS p "
                    "WHERE dc.processing_run_id = :run_id"
                ),
                {"run_id": run_id},
            )
            return int(max_pg or 0)
        # SQLite / generic fallback: read only the last 32 chunks' page_numbers
        # plus DISTINCT non-empty page_numbers (bounded, avoids scanning full rows).
        page_rows = (
            await session.scalars(
                select(DocumentChunk.page_numbers)
                .where(DocumentChunk.processing_run_id == run_id)
                .order_by(DocumentChunk.ordinal.desc())
                .limit(64)
            )
        ).all()
        page_count = 0
        for page_numbers in page_rows:
            if page_numbers:
                for p in page_numbers:
                    val = int(p)
                    if val > page_count:
                        page_count = val
        return page_count

    async def _outline_in_session(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        filename: str,
        document_id: UUID,
        total: int,
        limit: int,
        workspace_id: UUID | None = None,
    ) -> DocumentOutline:
        agg = (
            select(
                DocumentChunk.section_key.label("section_key"),
                func.min(DocumentChunk.ordinal).label("first_ordinal"),
                func.count().label("chunk_count"),
            )
            .where(
                DocumentChunk.processing_run_id == run_id,
                DocumentChunk.section_key != "",
                DocumentChunk.section_key != "[]",
            )
            .group_by(DocumentChunk.section_key)
            .subquery()
        )
        section_rows = (
            await session.execute(
                select(
                    agg.c.section_key,
                    DocumentChunk.section_path,
                    agg.c.first_ordinal,
                    DocumentChunk.page_numbers,
                    agg.c.chunk_count,
                )
                .join(
                    DocumentChunk,
                    (DocumentChunk.processing_run_id == run_id)
                    & (DocumentChunk.ordinal == agg.c.first_ordinal),
                )
                .order_by(agg.c.first_ordinal.asc())
            )
        ).all()

        valid_sections: list[OutlineSection] = []
        page_count = await self._max_page_in_session(session, run_id=run_id)
        for sec_key, sec_path, first_ordinal, page_numbers, chunk_count in section_rows:
            path = list(sec_path or [])
            if not path:
                continue
            pages = [int(page) for page in (page_numbers or [])]
            if pages:
                page_count = max(page_count, max(pages))
            valid_sections.append(
                OutlineSection(
                    section_key=str(sec_key or ""),
                    section_path=path,
                    ordinal=int(first_ordinal),
                    page=pages[0] if pages else None,
                    chunks=int(chunk_count),
                )
            )

        return DocumentOutline(
            filename=filename,
            document_id=document_id,
            sections=valid_sections[:limit],
            section_count=len(valid_sections),
            total_chunks=total,
            page_count=page_count,
            truncated=len(valid_sections) > limit,
            workspace_id=workspace_id,
        )

    def _to_outline(
        self,
        rows: Sequence[Any],
        *,
        filename: str,
        document_id: UUID,
        total: int,
        limit: int,
        workspace_id: UUID | None = None,
    ) -> DocumentOutline:
        order: list[str] = []
        first: dict[str, tuple[list[str], int, int | None]] = {}
        counts: dict[str, int] = {}
        page_count = 0
        for section_key, section_path, ordinal, page_numbers in rows:
            pages = [int(page) for page in (page_numbers or [])]
            if pages:
                page_count = max(page_count, max(pages))
            path = list(section_path or [])
            if not path:
                continue
            key = str(section_key or "")
            counts[key] = counts.get(key, 0) + 1
            if key not in first:
                first[key] = (
                    path,
                    int(ordinal),
                    pages[0] if pages else None,
                )
                order.append(key)

        keys = order
        sections = [
            OutlineSection(
                section_key=key,
                section_path=first[key][0],
                ordinal=first[key][1],
                page=first[key][2],
                chunks=counts[key],
            )
            for key in keys[:limit]
        ]
        return DocumentOutline(
            filename=filename,
            document_id=document_id,
            sections=sections,
            section_count=len(keys),
            total_chunks=total,
            page_count=page_count,
            truncated=len(keys) > limit or len(rows) < total,
            workspace_id=workspace_id,
        )

    def _window_query(
        self,
        run_id: UUID,
        start_ordinal: int,
        limit: int,
    ) -> Select[tuple[Any, ...]]:
        embedding_join = _embedding_join()
        return (
            select(
                DocumentChunk.id,
                DocumentChunk.document_id,
                DocumentChunk.processing_run_id,
                DocumentChunk.ordinal,
                DocumentChunk.text,
                DocumentChunk.token_count,
                DocumentChunk.content_hash,
                DocumentChunk.section_path,
                DocumentChunk.section_key,
                DocumentChunk.is_heading_only,
                DocumentChunk.page_numbers,
            )
            .join(ChunkEmbedding, embedding_join)
            .where(
                DocumentChunk.processing_run_id == run_id,
                DocumentChunk.ordinal >= start_ordinal,
                ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                ChunkEmbedding.model == self._settings.embedding_model,
                ChunkEmbedding.dimensions == self._settings.embedding_dimensions,
                ChunkEmbedding.status == EMBEDDING_INDEXED,
                ChunkEmbedding.content_hash == DocumentChunk.content_hash,
            )
            .order_by(DocumentChunk.ordinal)
            .limit(limit)
        )

    def _to_window(
        self,
        rows: Sequence[Any],
        *,
        total: int,
        workspace_id: UUID | None = None,
        filename: str | None = None,
    ) -> NavigationWindow:
        budget = self._settings.navigation_token_budget
        sources: list[ContextSource] = []
        spent = 0
        for row in rows:
            token_count = int(row[5])
            chunk_text = str(row[4])
            if hashlib.sha256(chunk_text.encode()).hexdigest() != row[6]:
                raise DocumentNotFound("A stored chunk's text does not match its content hash.")
            if sources and spent + token_count > budget:
                break
            spent += token_count
            assert workspace_id is not None
            sources.append(
                ContextSource(
                    workspace_id=workspace_id,
                    document_id=row[1],
                    processing_run_id=row[2],
                    chunk_id=row[0],
                    ordinal=int(row[3]),
                    score=1.0,
                    content_hash=str(row[6]),
                    filename=filename,
                    section_path=list(row[7] or []),
                    section_key=str(row[8] or ""),
                    is_heading_only=bool(row[9]),
                    page_numbers=list(row[10] or []),
                    text=chunk_text,
                    token_count=token_count,
                )
            )

        next_ordinal: int | None = None
        if sources:
            candidate = sources[-1].ordinal + 1
            if candidate < total:
                next_ordinal = candidate
        return NavigationWindow(
            sources=sources,
            total=total,
            next_ordinal=next_ordinal,
            workspace_id=workspace_id,
            filename=filename,
        )

    async def aclose(self) -> None:
        """Nothing to release.

        The navigator borrows the session factory it was handed rather than
        owning an engine, so the application lifespan stays responsible for
        disposing the pool.
        """
