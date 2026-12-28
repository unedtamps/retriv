"""Shared state and lease primitives for the processing worker pipeline stages.

``ProcessingWorker`` is assembled from one mixin per pipeline stage. Every
mixin inherits :class:`WorkerStage`, which declares the attributes the worker
constructor provides and the cross-stage methods the pipeline calls. The
stubs at the bottom of the class are implemented by exactly one mixin; they
exist so a stage can call into another stage and still type-check under
``mypy``.
"""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID

from anyio import to_thread
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model_settings import load_agent_model_config, vision_provider_for
from app.core.config import Settings
from app.db.models import (
    ACTIVE_RUN_STATUSES,
    RUN_CANCELLED,
    ChunkEmbedding,
    Document,
    DocumentImage,
    ProcessingRun,
)
from app.embeddings.base import EmbeddingProvider
from app.extraction.base import DocumentExtractor, ExtractedImage
from app.infrastructure.storage import ArtifactStorage, StorageError
from app.vision.base import VisionProvider
from app.vision.openai_compatible import OpenAICompatibleVisionProvider


def utcnow() -> datetime:
    return datetime.now(UTC)


class PermanentProcessingError(Exception):
    """A processing retry cannot fix this failure."""


class LeaseLostError(Exception):
    """Another worker owns the processing run lease."""


class WorkerStage:
    """State shared by every stage mixin of ``ProcessingWorker``."""

    _session_factory: async_sessionmaker[AsyncSession]
    _storage: ArtifactStorage
    _extractor: DocumentExtractor
    _settings: Settings
    _embedding_provider: EmbeddingProvider
    _vision_provider: VisionProvider | None
    _extraction_slots: asyncio.Semaphore
    _vlm_slots: asyncio.Semaphore

    async def _resolve_vision_provider(self) -> tuple[VisionProvider | None, str, bool]:
        """Resolve the active vision provider, preferring the admin-configured Agent Model.

        Returns ``(provider, model_name, owned)`` where ``owned=True`` means the
        caller must ``aclose()`` the provider when done. Non-HTTP test doubles
        injected via ``self._vision_provider`` are returned as-is.
        """
        if self._vision_provider is not None and not isinstance(
            self._vision_provider, OpenAICompatibleVisionProvider
        ):
            return self._vision_provider, self._settings.vlm_model, False

        async with self._session_factory() as session:
            config = await load_agent_model_config(session)
        if config is not None:
            return vision_provider_for(config, self._settings), config.model, True
        return self._vision_provider, self._settings.vlm_model, False

    async def _set_phase(self, run_id: UUID, lease_token: UUID, status: str) -> None:
        lease_until = utcnow() + timedelta(seconds=self._settings.processing_lease_seconds)
        async with self._session_factory() as session:
            result = await session.execute(
                update(ProcessingRun)
                .where(
                    ProcessingRun.id == run_id,
                    ProcessingRun.lease_token == lease_token,
                    ProcessingRun.status != RUN_CANCELLED,
                )
                .values(status=status, lease_until=lease_until)
            )
            await session.commit()
            if getattr(result, "rowcount", 0) != 1:
                raise LeaseLostError()

    async def _set_artifact_keys(
        self,
        run_id: UUID,
        lease_token: UUID,
        *,
        artifact_key: str | None,
        manifest_key: str,
    ) -> None:
        async with self._session_factory() as session:
            result = await session.execute(
                update(ProcessingRun)
                .where(
                    ProcessingRun.id == run_id,
                    ProcessingRun.lease_token == lease_token,
                    ProcessingRun.status != RUN_CANCELLED,
                )
                .values(
                    artifact_bucket=self._settings.s3_artifact_bucket,
                    artifact_key=artifact_key,
                    manifest_key=manifest_key,
                )
            )
            await session.commit()
            if getattr(result, "rowcount", 0) != 1:
                raise LeaseLostError()

    async def _ensure_active(self, run_id: UUID, lease_token: UUID) -> None:
        async with self._session_factory() as session:
            run = await session.get(ProcessingRun, run_id)
            if run is None or run.lease_token != lease_token or run.status == RUN_CANCELLED:
                raise LeaseLostError()

    async def _heartbeat_lease(
        self, run_id: UUID, lease_token: UUID | None, stop_event: asyncio.Event
    ) -> None:
        interval = max(1.0, self._settings.processing_lease_seconds / 3)
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            async with self._session_factory() as session:
                result = await session.execute(
                    update(ProcessingRun)
                    .where(
                        ProcessingRun.id == run_id,
                        ProcessingRun.lease_token == lease_token,
                        ProcessingRun.status.in_(ACTIVE_RUN_STATUSES),
                    )
                    .values(
                        lease_until=utcnow()
                        + timedelta(seconds=self._settings.processing_lease_seconds)
                    )
                )
                await session.commit()
                if getattr(result, "rowcount", 0) != 1:
                    return

    @staticmethod
    def _require_lease_token(run: ProcessingRun) -> UUID:
        if run.lease_token is None:
            raise LeaseLostError()
        return run.lease_token

    async def _delete_artifacts(self, artifact_key: str | None, manifest_key: str | None) -> None:
        prefix = next(
            (key.rsplit("/", 1)[0] for key in (artifact_key, manifest_key) if key is not None),
            None,
        )
        if prefix is None:
            return
        with suppress(StorageError):
            await to_thread.run_sync(
                partial(
                    self._storage.delete_prefix,
                    bucket=self._settings.s3_artifact_bucket,
                    prefix=f"{prefix}/",
                )
            )

    # Stage entry points and helpers implemented by one of the stage mixins.
    # They are declared here so cross-stage calls type-check; the MRO of
    # ProcessingWorker resolves each call to the mixin that implements it.

    async def _process_extract(self, claimed_run: ProcessingRun) -> None:
        raise NotImplementedError

    async def _process_delete(self, claimed_run: ProcessingRun) -> None:
        raise NotImplementedError

    async def _process_embeddings(self, claimed_run: ProcessingRun, lease_token: UUID) -> None:
        raise NotImplementedError

    async def _process_csv_extract(
        self, claimed_run: ProcessingRun, lease_token: UUID, document: Document
    ) -> None:
        raise NotImplementedError

    async def _process_xlsx_extract(
        self, claimed_run: ProcessingRun, lease_token: UUID, document: Document
    ) -> None:
        raise NotImplementedError

    async def _process_json_extract(
        self, claimed_run: ProcessingRun, lease_token: UUID, document: Document
    ) -> None:
        raise NotImplementedError

    async def _store_images(
        self,
        run_id: UUID,
        document: Document,
        images: list[ExtractedImage],
        descriptions: dict[str, str],
        artifact_prefix: str,
    ) -> list[DocumentImage]:
        raise NotImplementedError

    def _new_embedding_record(
        self,
        *,
        chunk_id: UUID,
        origin_workspace_id: UUID,
        document_id: UUID,
        processing_run_id: UUID,
        content_hash: str,
    ) -> ChunkEmbedding:
        raise NotImplementedError

    async def _sweep_superseded_artifacts(self, document_id: UUID, keep_run_id: UUID) -> None:
        raise NotImplementedError

    async def _enrich_and_detect_versions(self, document_id: UUID, run_id: UUID) -> None:
        raise NotImplementedError
