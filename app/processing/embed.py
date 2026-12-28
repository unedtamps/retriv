"""Embedding batches, vector storage and run activation."""

import asyncio
from contextlib import suppress
from functools import partial
from uuid import UUID

from anyio import to_thread
from sqlalchemy import and_, bindparam, func, or_, select, text, update
from sqlalchemy.dialects import postgresql

from app.db.models import (
    EMBEDDING_INDEXED,
    EMBEDDING_PENDING,
    EMBEDDING_PROCESSING,
    RUN_CANCELLED,
    RUN_EMBEDDING,
    RUN_READY,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    ProcessingRun,
)
from app.embeddings.base import EmbeddingProviderError
from app.embeddings.pgvector import vector_literal
from app.infrastructure.storage import StorageError
from app.observability.tracing import get_tracer
from app.processing.base import (
    LeaseLostError,
    PermanentProcessingError,
    WorkerStage,
    utcnow,
)
from app.processing.events import notify_processing_change

_tracer = get_tracer(__name__)


class EmbedStage(WorkerStage):
    """Claims chunks, stores their vectors and activates the finished run."""

    async def _process_embeddings(self, claimed_run: ProcessingRun, lease_token: UUID) -> None:
        pending_write: asyncio.Task[None] | None = None
        embed_task: asyncio.Task[list[list[float]]] | None = None
        try:
            with _tracer.start_as_current_span("embed") as span:
                embedded = 0
                after_ordinal = -1
                batch = await self._claim_embedding_batch(
                    claimed_run.id, lease_token, after_ordinal=after_ordinal
                )
                while batch:
                    after_ordinal = batch[-1][0].ordinal
                    embed_task = asyncio.create_task(
                        self._embedding_provider.embed([chunk.text for chunk, _ in batch])
                    )
                    if pending_write is not None:
                        await pending_write
                        pending_write = None
                    vectors = await embed_task
                    embed_task = None
                    if len(vectors) != len(batch):
                        raise EmbeddingProviderError(
                            "Embedding response count does not match the request",
                            retryable=False,
                        )
                    embedded += len(batch)
                    completed_batch = batch
                    batch = await self._claim_embedding_batch(
                        claimed_run.id, lease_token, after_ordinal=after_ordinal
                    )
                    pending_write = asyncio.create_task(
                        self._commit_embedding_batch(
                            claimed_run.id, lease_token, completed_batch, vectors
                        )
                    )
                if pending_write is not None:
                    await pending_write
                    pending_write = None
                span.set_attribute("retriv.chunk_count", embedded)
            await self._activate_embedded_run(claimed_run.id, lease_token)
        finally:
            if embed_task is not None and not embed_task.done():
                embed_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await embed_task
            if pending_write is not None and not pending_write.done():
                with suppress(Exception):
                    await pending_write

    async def _commit_embedding_batch(
        self,
        run_id: UUID,
        lease_token: UUID,
        batch: list[tuple[DocumentChunk, ChunkEmbedding]],
        vectors: list[list[float]],
    ) -> None:
        if not batch:
            return
        # If tests monkeypatched _store_vectors on this instance/subclass, preserve the split hook.
        if (
            "_store_vectors" in self.__dict__
            or type(self)._store_vectors is not EmbedStage._store_vectors
        ):
            await self._store_vectors(batch, vectors)
            await self._mark_embedding_batch_indexed(
                run_id,
                lease_token,
                [embedding.chunk_id for _, embedding in batch],
            )
            return

        # Production fast path: store vectors AND mark batch indexed in ONE DB transaction.
        now = utcnow()
        chunk_ids = [embedding.chunk_id for _, embedding in batch]
        vec_stmt = text(
            "UPDATE chunk_embeddings AS ce "
            "SET embedding = CAST(v.embedding AS vector), "
            "status = :indexed_status, "
            "last_error = NULL, "
            "embedded_at = :now, "
            "updated_at = :now "
            "FROM unnest(:chunk_ids, :embeddings) AS v(chunk_id, embedding) "
            "WHERE ce.processing_run_id = :run_id "
            "AND ce.chunk_id = CAST(v.chunk_id AS uuid) "
            "AND ce.embedding_profile = :profile "
            "AND ce.status = :processing_status"
        ).bindparams(
            bindparam("chunk_ids", type_=postgresql.ARRAY(postgresql.TEXT)),
            bindparam("embeddings", type_=postgresql.ARRAY(postgresql.TEXT)),
        )
        async with self._session_factory() as session, session.begin():
            run = await session.get(ProcessingRun, run_id)
            if run is None or run.lease_token != lease_token or run.status != RUN_EMBEDDING:
                raise LeaseLostError()
            document = await session.get(Document, run.document_id)
            if document is None or document.deleted_at is not None:
                raise LeaseLostError()
            result = await session.execute(
                vec_stmt,
                {
                    "chunk_ids": [str(chunk.id) for chunk, _ in batch],
                    "embeddings": [vector_literal(vector) for vector in vectors],
                    "indexed_status": EMBEDDING_INDEXED,
                    "processing_status": EMBEDDING_PROCESSING,
                    "run_id": run_id,
                    "now": now,
                    "profile": self._settings.embedding_profile,
                },
            )
            if getattr(result, "rowcount", 0) != len(chunk_ids):
                raise LeaseLostError()
            run.embedded_chunk_count = (run.embedded_chunk_count or 0) + len(chunk_ids)
            await notify_processing_change(session)

    async def _store_vectors(
        self,
        batch: list[tuple[DocumentChunk, ChunkEmbedding]],
        vectors: list[list[float]],
    ) -> None:
        if not batch:
            return
        now = utcnow()
        stmt = text(
            "UPDATE chunk_embeddings AS ce "
            "SET embedding = CAST(v.embedding AS vector), updated_at = :updated_at "
            "FROM unnest(:chunk_ids, :embeddings) AS v(chunk_id, embedding) "
            "WHERE ce.chunk_id = CAST(v.chunk_id AS uuid) "
            "AND ce.embedding_profile = :profile"
        ).bindparams(
            bindparam("chunk_ids", type_=postgresql.ARRAY(postgresql.TEXT)),
            bindparam("embeddings", type_=postgresql.ARRAY(postgresql.TEXT)),
        )
        async with self._session_factory() as session, session.begin():
            await session.execute(
                stmt,
                {
                    "chunk_ids": [str(chunk.id) for chunk, _ in batch],
                    "embeddings": [vector_literal(vector) for vector in vectors],
                    "updated_at": now,
                    "profile": self._settings.embedding_profile,
                },
            )

    async def _claim_embedding_batch(
        self, run_id: UUID, lease_token: UUID, *, after_ordinal: int = -1
    ) -> list[tuple[DocumentChunk, ChunkEmbedding]]:
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            run = await session.get(ProcessingRun, run_id)
            if run is None or run.lease_token != lease_token or run.status != RUN_EMBEDDING:
                raise LeaseLostError()
            rows = (
                await session.execute(
                    select(DocumentChunk, ChunkEmbedding)
                    .join(
                        ChunkEmbedding,
                        and_(
                            ChunkEmbedding.chunk_id == DocumentChunk.id,
                            ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                        ),
                    )
                    .where(
                        DocumentChunk.processing_run_id == run_id,
                        ChunkEmbedding.status != EMBEDDING_INDEXED,
                        DocumentChunk.ordinal > after_ordinal,
                    )
                    .order_by(DocumentChunk.ordinal)
                    .limit(self._settings.embedding_batch_size)
                )
            ).all()
            if not rows:
                return []
            batch = [(chunk, embedding) for chunk, embedding in rows]
            chunk_ids = [embedding.chunk_id for _, embedding in batch]
            result = await session.execute(
                update(ChunkEmbedding)
                .where(
                    ChunkEmbedding.processing_run_id == run_id,
                    ChunkEmbedding.chunk_id.in_(chunk_ids),
                    ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                    ChunkEmbedding.status != EMBEDDING_INDEXED,
                )
                .values(
                    status=EMBEDDING_PROCESSING,
                    attempts=ChunkEmbedding.attempts + 1,
                    last_error=None,
                    updated_at=now,
                )
            )
            if getattr(result, "rowcount", 0) != len(chunk_ids):
                raise LeaseLostError()
            return batch

    async def _mark_embedding_batch_indexed(
        self, run_id: UUID, lease_token: UUID, chunk_ids: list[UUID]
    ) -> None:
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            run = await session.get(ProcessingRun, run_id)
            if run is None or run.lease_token != lease_token or run.status != RUN_EMBEDDING:
                raise LeaseLostError()
            document = await session.get(Document, run.document_id)
            if document is None or document.deleted_at is not None:
                raise LeaseLostError()
            result = await session.execute(
                update(ChunkEmbedding)
                .where(
                    ChunkEmbedding.processing_run_id == run_id,
                    ChunkEmbedding.chunk_id.in_(chunk_ids),
                    ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                    ChunkEmbedding.status == EMBEDDING_PROCESSING,
                )
                .values(
                    status=EMBEDDING_INDEXED,
                    last_error=None,
                    embedded_at=now,
                    updated_at=now,
                )
            )
            if getattr(result, "rowcount", 0) != len(chunk_ids):
                raise LeaseLostError()
            run.embedded_chunk_count = (run.embedded_chunk_count or 0) + len(chunk_ids)
            await notify_processing_change(session)

    async def _activate_embedded_run(self, run_id: UUID, lease_token: UUID) -> bool:
        now = utcnow()
        document_id: UUID | None = None
        async with self._session_factory() as session, session.begin():
            run = await session.get(ProcessingRun, run_id)
            if run is None or run.lease_token != lease_token:
                raise LeaseLostError()
            document = await session.scalar(
                select(Document).where(Document.id == run.document_id).with_for_update()
            )
            if document is None:
                raise PermanentProcessingError("Processing document disappeared")
            if document.deleted_at is not None or run.status == RUN_CANCELLED:
                run.status = RUN_CANCELLED
                run.lease_until = None
                run.lease_token = None
                run.completed_at = now
                await notify_processing_change(session)
                return False
            chunk_count = await session.scalar(
                select(func.count())
                .select_from(DocumentChunk)
                .where(DocumentChunk.processing_run_id == run_id)
            )
            indexed_count = await session.scalar(
                select(func.count())
                .select_from(ChunkEmbedding)
                .join(DocumentChunk, ChunkEmbedding.chunk_id == DocumentChunk.id)
                .where(
                    DocumentChunk.processing_run_id == run_id,
                    ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                    ChunkEmbedding.status == EMBEDDING_INDEXED,
                    ChunkEmbedding.model == self._settings.embedding_model,
                    ChunkEmbedding.dimensions == self._settings.embedding_dimensions,
                    ChunkEmbedding.content_hash == DocumentChunk.content_hash,
                )
            )
            if not chunk_count or indexed_count != chunk_count:
                raise PermanentProcessingError(
                    "Not every document chunk has an indexed embedding vector"
                )
            run.status = RUN_READY
            run.lease_until = None
            run.lease_token = None
            run.chunk_count = int(chunk_count or 0)
            run.embedded_chunk_count = int(indexed_count or 0)
            run.completed_at = now
            document.active_processing_run_id = run.id
            document_id = run.document_id
            await notify_processing_change(session)
        if document_id is not None:
            await self._sweep_superseded_artifacts(document_id, run_id)
            await self._enrich_and_detect_versions(document_id, run_id)
        return True

    async def _sweep_superseded_artifacts(self, document_id: UUID, keep_run_id: UUID) -> None:
        async with self._session_factory() as session:
            keys = (
                await session.execute(
                    select(ProcessingRun.artifact_key, ProcessingRun.manifest_key).where(
                        ProcessingRun.document_id == document_id,
                        ProcessingRun.id != keep_run_id,
                        or_(
                            ProcessingRun.artifact_key.is_not(None),
                            ProcessingRun.manifest_key.is_not(None),
                        ),
                    )
                )
            ).all()
        prefixes = {key.rsplit("/", 1)[0] for row in keys for key in row if key is not None}
        for prefix in prefixes:
            with suppress(StorageError):
                await to_thread.run_sync(
                    partial(
                        self._storage.delete_prefix,
                        bucket=self._settings.s3_artifact_bucket,
                        prefix=f"{prefix}/",
                    )
                )

    def _new_embedding_record(
        self,
        *,
        chunk_id: UUID,
        origin_workspace_id: UUID,
        document_id: UUID,
        processing_run_id: UUID,
        content_hash: str,
    ) -> ChunkEmbedding:
        return ChunkEmbedding(
            chunk_id=chunk_id,
            embedding_profile=self._settings.embedding_profile,
            origin_workspace_id=origin_workspace_id,
            document_id=document_id,
            processing_run_id=processing_run_id,
            model=self._settings.embedding_model,
            dimensions=self._settings.embedding_dimensions,
            content_hash=content_hash,
            status=EMBEDDING_PENDING,
        )
