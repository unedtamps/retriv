"""Processing worker entry point.

The pipeline is split into stage mixins: leases (the loop), extraction,
tabular ingestion, embeddings and enrichment. ``ProcessingWorker`` composes
them and keeps the public names older code imports from this module.
"""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.embeddings.base import EmbeddingProvider
from app.extraction.base import DocumentExtractor
from app.infrastructure.storage import ArtifactStorage
from app.processing.base import LeaseLostError, PermanentProcessingError, utcnow
from app.processing.embed import EmbedStage
from app.processing.enrich import (
    EnrichStage,
    _image_format_of,
    _image_pixel_size,
    _jpeg_pixel_size,
    image_object_keys,
)
from app.processing.extract import ExtractStage
from app.processing.leases import LeaseStage
from app.processing.tabular import TabularStage
from app.vision.base import VisionProvider

__all__ = [
    "LeaseLostError",
    "PermanentProcessingError",
    "ProcessingWorker",
    "_image_format_of",
    "_image_pixel_size",
    "_jpeg_pixel_size",
    "image_object_keys",
    "utcnow",
]


class ProcessingWorker(LeaseStage, ExtractStage, TabularStage, EmbedStage, EnrichStage):
    """Claims processing runs and drives them through the pipeline stages."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: ArtifactStorage,
        extractor: DocumentExtractor,
        settings: Settings,
        embedding_provider: EmbeddingProvider,
        vision_provider: VisionProvider | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._extractor = extractor
        self._settings = settings
        self._embedding_provider = embedding_provider
        self._vision_provider = vision_provider
        self._next_artifact_reconciliation = datetime.min.replace(tzinfo=UTC)
        self._next_embedding_reconciliation = datetime.min.replace(tzinfo=UTC)
        self._extraction_slots = asyncio.Semaphore(settings.parser_max_concurrent_extractions)
        self._vlm_slots = asyncio.Semaphore(settings.vlm_max_concurrency)
        self._in_flight: set[asyncio.Task[None]] = set()
        self._held_leases: dict[UUID, UUID] = {}
