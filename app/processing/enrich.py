"""Post-extraction enrichment, delete jobs and image metadata helpers."""

import logging
import struct
from functools import partial
from uuid import UUID

from anyio import to_thread
from sqlalchemy import select

from app.db.models import (
    RUN_DELETING,
    Document,
    DocumentWorkspace,
    ProcessingRun,
)
from app.documents.intelligence import enrich_document
from app.documents.relations import sync_document_entities_and_relations
from app.documents.versions import detect_version_suggestions_for_document
from app.extraction.images import IMAGE_SUFFIXES
from app.processing.base import LeaseLostError, WorkerStage

logger = logging.getLogger(__name__)

_IMAGE_SIGNATURES: tuple[tuple[bytes, bytes], ...] = (
    (b"\xff\xd8\xff", b"jpeg"),
    (b"\x89PNG\r\n\x1a\n", b"png"),
    (b"GIF8", b"gif"),
    (b"II*\x00", b"tiff"),
    (b"MM\x00*", b"tiff"),
)


def _image_format_of(data: bytes) -> bytes | None:
    for signature, name in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return name
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return b"webp"
    return None


def _image_pixel_size(data: bytes, image_format: bytes) -> tuple[int, int] | None:
    """The bitmap's width and height in pixels, straight from its header.

    pymupdf answers in points scaled by the embedded DPI, which is off by the
    ratio between the two; the header carries the real pixel count.
    """
    if image_format == b"png" and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return (width, height) if width and height else None
    if image_format == b"gif" and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return (width, height) if width and height else None
    if image_format == b"jpeg":
        return _jpeg_pixel_size(data)
    return None


def _jpeg_pixel_size(data: bytes) -> tuple[int, int] | None:
    """Walk the JPEG marker chain to the frame header, which holds the size."""
    index = 2
    length = len(data)
    while index + 9 < length:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment_length = struct.unpack(">H", data[index + 2 : index + 4])[0]
        # SOF0..SOF15, excluding the non-frame markers DHT/JPG/DAC.
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[index + 5 : index + 9])
            return (width, height) if width and height else None
        index += 2 + segment_length
    return None


def image_object_keys(ref: str, media_type: str, images_prefix: str) -> str:
    suffix = IMAGE_SUFFIXES.get(media_type, ".bin")
    return f"{images_prefix}/images/{ref}{suffix}"


class EnrichStage(WorkerStage):
    """Runs document intelligence, version detection and delete jobs."""

    async def _process_delete(self, claimed_run: ProcessingRun) -> None:
        lease_token = self._require_lease_token(claimed_run)
        artifact_prefix = (
            f"workspaces/{claimed_run.origin_workspace_id}/documents/{claimed_run.document_id}/"
        )
        await to_thread.run_sync(
            partial(
                self._storage.delete_prefix,
                bucket=self._settings.s3_artifact_bucket,
                prefix=artifact_prefix,
            )
        )
        raw_bucket, raw_key = await self._raw_object_location(claimed_run.document_id)
        if raw_key is not None:
            await to_thread.run_sync(
                partial(
                    self._storage.delete_object,
                    bucket=raw_bucket or self._settings.s3_raw_bucket,
                    key=raw_key,
                )
            )
        await self._set_phase(claimed_run.id, lease_token, RUN_DELETING)

        async with self._session_factory() as session, session.begin():
            run = await session.get(ProcessingRun, claimed_run.id)
            if run is None or run.lease_token != lease_token:
                raise LeaseLostError()
            document = await session.scalar(
                select(Document).where(Document.id == claimed_run.document_id).with_for_update()
            )
            if document is not None:
                await session.delete(document)

    async def _raw_object_location(self, document_id: UUID) -> tuple[str | None, str | None]:
        async with self._session_factory() as session:
            row = await session.execute(
                select(Document.bucket, Document.object_key).where(Document.id == document_id)
            )
            location = row.first()
        if location is None:
            return None, None
        return location[0], location[1]

    async def _enrich_and_detect_versions(self, document_id: UUID, run_id: UUID) -> None:
        try:
            async with self._session_factory() as session:
                await enrich_document(session, document_id=document_id, run_id=run_id)
                workspace_ids = list(
                    (
                        await session.scalars(
                            select(DocumentWorkspace.workspace_id).where(
                                DocumentWorkspace.document_id == document_id,
                                DocumentWorkspace.deleted_at.is_(None),
                            )
                        )
                    ).all()
                )
                for workspace_id in workspace_ids:
                    await sync_document_entities_and_relations(
                        session,
                        workspace_id=workspace_id,
                        document_id=document_id,
                        commit=True,
                    )
                    await detect_version_suggestions_for_document(
                        session,
                        workspace_id=workspace_id,
                        document_id=document_id,
                    )
        except Exception:
            logger.exception(
                "Best-effort document intelligence or version detection failed",
                extra={"document_id": str(document_id), "run_id": str(run_id)},
            )
