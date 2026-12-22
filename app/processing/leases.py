"""The processing loop: lease recovery, claiming, heartbeats and failures."""

import asyncio
import logging
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

from anyio import to_thread
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import func, or_, select, update

from app.db.models import (
    ACTIVE_RUN_STATUSES,
    EMBEDDING_FAILED,
    EMBEDDING_INDEXED,
    EMBEDDING_PENDING,
    EMBEDDING_RETRY_WAIT,
    JOB_DELETE,
    JOB_EXTRACT,
    RUN_CANCELLED,
    RUN_DELETING,
    RUN_EMBEDDING,
    RUN_FAILED,
    RUN_FETCHING,
    RUN_QUEUED,
    RUN_READY,
    RUN_RETRY_WAIT,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentWorkspace,
    ProcessingRun,
)
from app.embeddings.base import EmbeddingProviderError
from app.extraction.base import ExtractionError
from app.extraction.xlsx_reader import WorkbookError
from app.infrastructure.storage import (
    ObjectNotFoundError,
    ObjectTooLargeError,
    StorageError,
)
from app.observability.tracing import get_tracer
from app.processing.base import (
    LeaseLostError,
    PermanentProcessingError,
    WorkerStage,
    utcnow,
)
from app.processing.events import notify_processing_change
from app.vision.base import VisionProviderError

logger = logging.getLogger(__name__)
_tracer = get_tracer(__name__)


class LeaseStage(WorkerStage):
    """Owns the worker loop and every state transition of a processing lease."""

    _next_artifact_reconciliation: datetime
    _next_embedding_reconciliation: datetime
    _in_flight: set[asyncio.Task[None]]
    _held_leases: dict[UUID, UUID]

    async def run_once(self) -> bool:
        await self._recover_expired_leases()
        await self._reconcile_deleted_artifacts()
        await self._queue_embedding_backfill()
        run = await self._claim_one()
        if run is None:
            return False
        await self._process_claimed(run)
        return True

    async def _process_claimed(self, run: ProcessingRun) -> None:
        with _tracer.start_as_current_span(
            "process.run",
            attributes={
                "retriv.run_id": str(run.id),
                "retriv.document_id": str(run.document_id),
                "retriv.job_kind": run.job_kind,
            },
        ) as span:
            stopped = asyncio.Event()
            heartbeat = asyncio.create_task(self._heartbeat_lease(run.id, run.lease_token, stopped))
            if run.lease_token is not None:
                self._held_leases[run.id] = run.lease_token
            try:
                if run.job_kind == JOB_DELETE:
                    await self._process_delete(run)
                else:
                    await self._process_extract(run)
            except LeaseLostError as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, "lease lost"))
                logger.warning("Processing lease was lost", extra={"run_id": str(run.id)})
            except (
                PermanentProcessingError,
                ObjectNotFoundError,
                ObjectTooLargeError,
                WorkbookError,
            ) as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                await self._record_failure(run, exc, permanent=True)
            except (EmbeddingProviderError, VisionProviderError) as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                await self._record_failure(run, exc, permanent=not exc.retryable)
            except (StorageError, ExtractionError, OSError, ValueError) as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                await self._record_failure(run, exc, permanent=False)
            except Exception as exc:
                logger.exception("Unexpected processing failure", extra={"run_id": str(run.id)})
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                await self._record_failure(run, exc, permanent=False)
            finally:
                self._held_leases.pop(run.id, None)
                stopped.set()
                await heartbeat

    async def run(
        self, stop_event: asyncio.Event, *, shutdown_grace_seconds: float | None = None
    ) -> None:
        abandoned = False
        while not stop_event.is_set() or (self._in_flight and not abandoned):
            if stop_event.is_set() and self._in_flight and not abandoned:
                pending = asyncio.shield(asyncio.gather(*self._in_flight, return_exceptions=True))
                try:
                    if shutdown_grace_seconds is None:
                        await pending
                    else:
                        await asyncio.wait_for(pending, timeout=shutdown_grace_seconds)
                except TimeoutError:
                    logger.warning(
                        "Shutdown grace expired with %s run(s) still in flight; "
                        "handing their leases back",
                        len(self._in_flight),
                        extra={"retriv.abandoned_runs": len(self._in_flight)},
                    )
                    await self.release_held_leases()
                    for task in list(self._in_flight):
                        task.cancel()
                    abandoned = True
                continue
            if not stop_event.is_set():
                await self._recover_expired_leases()
                await self._reconcile_deleted_artifacts()
                await self._queue_embedding_backfill()
                while len(self._in_flight) < self._settings.processing_max_concurrent_runs:
                    run = await self._claim_one()
                    if run is None:
                        break
                    task = asyncio.create_task(self._process_claimed(run))
                    self._in_flight.add(task)
                    task.add_done_callback(self._in_flight.discard)
            if not self._in_flight:
                if stop_event.is_set():
                    return
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self._settings.processing_poll_interval_seconds,
                    )
                except TimeoutError:
                    continue
                continue
            done, _ = await asyncio.wait(
                self._in_flight,
                timeout=self._settings.processing_poll_interval_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    logger.error(
                        "Processing task failed unexpectedly",
                        exc_info=task.exception(),
                    )

    async def release_held_leases(self, *, held: dict[UUID, UUID] | None = None) -> int:
        released = 0
        leases = dict(self._held_leases) if held is None else held
        for run_id, lease_token in leases.items():
            try:
                async with self._session_factory() as session:
                    result = await session.execute(
                        update(ProcessingRun)
                        .where(
                            ProcessingRun.id == run_id,
                            ProcessingRun.lease_token == lease_token,
                            ProcessingRun.status.in_(ACTIVE_RUN_STATUSES),
                        )
                        .values(
                            status=RUN_RETRY_WAIT,
                            available_at=utcnow(),
                            lease_until=None,
                            lease_token=None,
                            last_error="Worker stopped before finishing",
                        )
                    )
                    if getattr(result, "rowcount", 0) == 1:
                        await notify_processing_change(session)
                    await session.commit()
                    if getattr(result, "rowcount", 0) == 1:
                        released += 1
            except Exception:  # noqa: BLE001 - shutdown must not raise
                logger.warning(
                    "Could not release the lease of a run being abandoned",
                    extra={"run_id": str(run_id)},
                    exc_info=True,
                )
            finally:
                if held is None:
                    self._held_leases.pop(run_id, None)
        return released

    async def _recover_expired_leases(self) -> None:
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            expired = (
                await session.execute(
                    select(ProcessingRun.id, ProcessingRun.attempts).where(
                        ProcessingRun.status.in_(ACTIVE_RUN_STATUSES),
                        ProcessingRun.lease_until.is_not(None),
                        ProcessingRun.lease_until < now,
                    )
                )
            ).all()
            if not expired:
                return
            failed_ids = [
                run_id
                for run_id, attempts in expired
                if attempts >= self._settings.processing_max_attempts
            ]
            retry_ids = [
                run_id
                for run_id, attempts in expired
                if attempts < self._settings.processing_max_attempts
            ]
            if failed_ids:
                await session.execute(
                    update(ProcessingRun)
                    .where(
                        ProcessingRun.status.in_(ACTIVE_RUN_STATUSES),
                        ProcessingRun.lease_until.is_not(None),
                        ProcessingRun.lease_until < now,
                        ProcessingRun.attempts >= self._settings.processing_max_attempts,
                    )
                    .values(
                        status=RUN_FAILED,
                        lease_until=None,
                        lease_token=None,
                        completed_at=now,
                        last_error="Processing lease expired at the retry limit",
                    )
                )
            if retry_ids:
                await session.execute(
                    update(ProcessingRun)
                    .where(
                        ProcessingRun.status.in_(ACTIVE_RUN_STATUSES),
                        ProcessingRun.lease_until.is_not(None),
                        ProcessingRun.lease_until < now,
                        ProcessingRun.attempts < self._settings.processing_max_attempts,
                    )
                    .values(
                        status=RUN_RETRY_WAIT,
                        available_at=now,
                        lease_until=None,
                        lease_token=None,
                        last_error="Processing lease expired before completion",
                    )
                )
            if failed_ids:
                await session.execute(
                    update(ChunkEmbedding)
                    .where(
                        ChunkEmbedding.processing_run_id.in_(failed_ids),
                        ChunkEmbedding.status != EMBEDDING_INDEXED,
                    )
                    .values(
                        status=EMBEDDING_FAILED,
                        last_error="Processing lease expired at the retry limit",
                        updated_at=now,
                    )
                )
            if retry_ids:
                await session.execute(
                    update(ChunkEmbedding)
                    .where(
                        ChunkEmbedding.processing_run_id.in_(retry_ids),
                        ChunkEmbedding.status != EMBEDDING_INDEXED,
                    )
                    .values(
                        status=EMBEDDING_RETRY_WAIT,
                        last_error="Processing lease expired before completion",
                        updated_at=now,
                    )
                )
            await notify_processing_change(session)

    async def _reconcile_deleted_artifacts(self) -> None:
        now = utcnow()
        if now < self._next_artifact_reconciliation:
            return
        self._next_artifact_reconciliation = now + timedelta(
            seconds=self._settings.artifact_reconciliation_interval_seconds
        )
        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    Document.origin_workspace_id,
                    Document.sha256,
                    Document.id,
                    Document.bucket,
                    Document.object_key,
                )
                .where(Document.deleted_at.is_not(None))
                .order_by(Document.deleted_at.asc())
                .limit(200)
            )
            tombstones = result.all()
        for workspace_id, sha256, document_id, raw_bucket, raw_key in tombstones:
            prefix = f"workspaces/{workspace_id}/documents/{document_id}/"
            artifact_ok = True
            raw_ok = True
            try:
                await to_thread.run_sync(
                    partial(
                        self._storage.delete_prefix,
                        bucket=self._settings.s3_artifact_bucket,
                        prefix=prefix,
                    )
                )
            except StorageError:
                artifact_ok = False
                logger.warning(
                    "Deleted-document artifact reconciliation failed",
                    extra={
                        "workspace_id": str(workspace_id),
                        "document_id": str(document_id),
                    },
                    exc_info=True,
                )
            try:
                await to_thread.run_sync(
                    partial(
                        self._storage.delete_object,
                        bucket=raw_bucket or self._settings.s3_raw_bucket,
                        key=raw_key or f"workspaces/{workspace_id}/objects/{sha256}/{document_id}",
                    )
                )
            except StorageError:
                raw_ok = False
                logger.warning(
                    "Deleted-document raw object reconciliation failed",
                    extra={
                        "workspace_id": str(workspace_id),
                        "document_id": str(document_id),
                    },
                    exc_info=True,
                )
            if artifact_ok and raw_ok:
                async with self._session_factory() as session, session.begin():
                    document = await session.scalar(
                        select(Document).where(Document.id == document_id).with_for_update()
                    )
                    if document is None or document.deleted_at is None:
                        continue
                    live_links = await session.scalar(
                        select(func.count())
                        .select_from(DocumentWorkspace)
                        .where(
                            DocumentWorkspace.document_id == document_id,
                            DocumentWorkspace.deleted_at.is_(None),
                        )
                    )
                    if live_links:
                        continue
                    active_runs = await session.scalar(
                        select(func.count())
                        .select_from(ProcessingRun)
                        .where(
                            ProcessingRun.document_id == document_id,
                            ProcessingRun.status.in_(ACTIVE_RUN_STATUSES),
                        )
                    )
                    if active_runs:
                        continue
                    await session.delete(document)

    async def _queue_embedding_backfill(self) -> None:
        now = utcnow()
        if now < self._next_embedding_reconciliation:
            return
        self._next_embedding_reconciliation = now + timedelta(
            seconds=self._settings.embedding_reconciliation_interval_seconds
        )
        settings = self._settings
        async with self._session_factory() as session, session.begin():
            runs = (
                await session.scalars(
                    select(ProcessingRun)
                    .join(Document, Document.id == ProcessingRun.document_id)
                    .where(
                        ProcessingRun.job_kind == JOB_EXTRACT,
                        ProcessingRun.status == RUN_READY,
                        Document.deleted_at.is_(None),
                        Document.active_processing_run_id == ProcessingRun.id,
                        ProcessingRun.chunk_count > 0,
                        or_(
                            ProcessingRun.embedded_chunk_count != ProcessingRun.chunk_count,
                            ProcessingRun.embedding_profile.is_(None),
                            ProcessingRun.embedding_profile != settings.embedding_profile,
                            ProcessingRun.embedding_model.is_(None),
                            ProcessingRun.embedding_model != settings.embedding_model,
                            ProcessingRun.embedding_dimensions.is_(None),
                            ProcessingRun.embedding_dimensions != settings.embedding_dimensions,
                        ),
                    )
                    .order_by(ProcessingRun.created_at, ProcessingRun.id)
                    .limit(100)
                    .with_for_update(of=ProcessingRun, skip_locked=True)
                )
            ).all()
            queued_any = False
            for run in runs:
                chunks = (
                    await session.execute(
                        select(
                            DocumentChunk.id,
                            DocumentChunk.origin_workspace_id,
                            DocumentChunk.document_id,
                            DocumentChunk.processing_run_id,
                            DocumentChunk.content_hash,
                        ).where(DocumentChunk.processing_run_id == run.id)
                    )
                ).all()
                if not chunks:
                    continue
                embeddings = (
                    await session.scalars(
                        select(ChunkEmbedding).where(
                            ChunkEmbedding.processing_run_id == run.id,
                            ChunkEmbedding.embedding_profile == settings.embedding_profile,
                        )
                    )
                ).all()
                by_chunk_id = {embedding.chunk_id: embedding for embedding in embeddings}
                indexed_count = 0
                for chunk in chunks:
                    embedding = by_chunk_id.get(chunk.id)
                    if embedding is None:
                        session.add(
                            self._new_embedding_record(
                                chunk_id=chunk.id,
                                origin_workspace_id=chunk.origin_workspace_id,
                                document_id=chunk.document_id,
                                processing_run_id=chunk.processing_run_id,
                                content_hash=chunk.content_hash,
                            )
                        )
                        continue
                    if (
                        embedding.status == EMBEDDING_INDEXED
                        and embedding.content_hash == chunk.content_hash
                        and embedding.model == settings.embedding_model
                        and embedding.dimensions == settings.embedding_dimensions
                    ):
                        indexed_count += 1
                        continue
                    embedding.model = settings.embedding_model
                    embedding.dimensions = settings.embedding_dimensions
                    embedding.content_hash = chunk.content_hash
                    embedding.status = EMBEDDING_PENDING
                    embedding.last_error = None
                    embedding.embedded_at = None
                    embedding.updated_at = now
                run.chunk_count = len(chunks)
                run.embedded_chunk_count = indexed_count
                run.embedding_profile = settings.embedding_profile
                run.embedding_model = settings.embedding_model
                run.embedding_dimensions = settings.embedding_dimensions
                if indexed_count == len(chunks):
                    continue
                run.status = RUN_QUEUED
                run.available_at = now
                run.completed_at = None
                run.last_error = None
                queued_any = True
            if queued_any:
                await notify_processing_change(session)

    async def _claim_one(self) -> ProcessingRun | None:
        now = utcnow()
        lease_until = now + timedelta(seconds=self._settings.processing_lease_seconds)
        async with self._session_factory() as session, session.begin():
            run = await session.scalar(
                select(ProcessingRun)
                .where(
                    ProcessingRun.status.in_((RUN_QUEUED, RUN_RETRY_WAIT)),
                    ProcessingRun.available_at <= now,
                )
                .order_by(
                    ProcessingRun.job_kind != JOB_DELETE,
                    ProcessingRun.created_at,
                    ProcessingRun.id,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if run is None:
                return None
            if run.job_kind == JOB_DELETE:
                run.status = RUN_DELETING
            elif run.chunk_count and run.artifact_key and run.manifest_key:
                run.status = RUN_EMBEDDING
            else:
                run.status = RUN_FETCHING
            run.attempts += 1
            run.lease_until = lease_until
            run.lease_token = uuid4()
            run.started_at = run.started_at or now
            run.last_error = None
            await notify_processing_change(session)
            return run

    async def _record_failure(
        self, claimed_run: ProcessingRun, error: Exception, *, permanent: bool
    ) -> None:
        lease_token = self._require_lease_token(claimed_run)
        async with self._session_factory() as session, session.begin():
            run = await session.scalar(
                select(ProcessingRun)
                .where(
                    ProcessingRun.id == claimed_run.id,
                    ProcessingRun.lease_token == lease_token,
                )
                .with_for_update()
            )
            if run is None or run.status in {RUN_READY, RUN_CANCELLED}:
                return
            error_message = f"{type(error).__name__}: {error}"[:2000]
            was_embedding = run.status == RUN_EMBEDDING
            run.last_error = error_message
            run.lease_until = None
            run.lease_token = None
            if permanent or run.attempts >= self._settings.processing_max_attempts:
                run.status = RUN_FAILED
                run.completed_at = utcnow()
                if was_embedding:
                    await session.execute(
                        update(ChunkEmbedding)
                        .where(
                            ChunkEmbedding.processing_run_id == run.id,
                            ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                            ChunkEmbedding.status != EMBEDDING_INDEXED,
                        )
                        .values(
                            status=EMBEDDING_FAILED,
                            last_error=error_message,
                            updated_at=utcnow(),
                        )
                    )
                logger.error(
                    "Processing run failed permanently: run_id=%s document_id=%s "
                    "workspace_id=%s job=%s attempts=%d error=%s",
                    run.id,
                    run.document_id,
                    run.origin_workspace_id,
                    run.job_kind,
                    run.attempts,
                    error_message,
                    exc_info=True,
                )
                await notify_processing_change(session)
                return
            exponent = min(run.attempts - 1, 20)
            delay = min(
                self._settings.processing_retry_base_seconds * (2**exponent),
                self._settings.processing_retry_max_seconds,
            )
            run.status = RUN_RETRY_WAIT
            run.available_at = utcnow() + timedelta(seconds=delay)
            logger.warning(
                "Processing run scheduled for retry: run_id=%s document_id=%s "
                "workspace_id=%s job=%s attempts=%d retry_in=%.1fs error=%s",
                run.id,
                run.document_id,
                run.origin_workspace_id,
                run.job_kind,
                run.attempts,
                delay,
                error_message,
                exc_info=True,
            )
            if was_embedding:
                await session.execute(
                    update(ChunkEmbedding)
                    .where(
                        ChunkEmbedding.processing_run_id == run.id,
                        ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                        ChunkEmbedding.status != EMBEDDING_INDEXED,
                    )
                    .values(
                        status=EMBEDDING_RETRY_WAIT,
                        last_error=error_message,
                        updated_at=utcnow(),
                    )
                )
            await notify_processing_change(session)
