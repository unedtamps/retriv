"""Document extraction: text, images, validation, artifacts and chunk persistence."""

import asyncio
import gzip
import hashlib
import json
import logging
import os
import shutil
import tempfile
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import UUID, uuid5

from anyio import to_thread
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import delete, insert, select, update

from app.db.models import (
    EMBEDDING_PENDING,
    RUN_AWAITING_PARSER,
    RUN_CANCELLED,
    RUN_CHUNKING,
    RUN_DESCRIBING,
    RUN_EMBEDDING,
    RUN_EXTRACTING,
    RUN_STORING_ARTIFACT,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentImage,
    ProcessingRun,
)
from app.documents import conversion
from app.documents.validation import (
    CSV_MEDIA_TYPE,
    DOCX_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    PPTX_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
)
from app.extraction.base import (
    ExtractedChunk,
    ExtractedImage,
    ExtractionError,
    ExtractionResourceError,
    ExtractionResult,
)
from app.extraction.images import (
    is_no_figure_reply,
    merge_descriptions,
    picture_refs,
)
from app.observability.tracing import get_tracer
from app.processing.base import (
    LeaseLostError,
    PermanentProcessingError,
    WorkerStage,
    utcnow,
)
from app.processing.enrich import (
    _image_format_of,
    _image_pixel_size,
    image_object_keys,
)
from app.vision.base import VisionProvider, build_context

logger = logging.getLogger(__name__)
_tracer = get_tracer(__name__)

_SOURCE_SUFFIX = {
    PDF_MEDIA_TYPE: ".pdf",
    DOCX_MEDIA_TYPE: ".docx",
    PPTX_MEDIA_TYPE: ".pptx",
}

_IMAGE_PREVIEW_EDGE = 1568
"""Longest side of the preview an agent is served by default.

Vision models tokenize by pixels and downscale beyond this edge themselves,
so a larger file buys nothing but transfer time."""

_PREVIEW_JPEG_QUALITY = 85
"""Quality for a re-encoded JPEG preview. Visually indistinguishable from the
source at this level, and several times smaller than the lossless PNG that
storing photographic pixels exactly would produce."""

_LOSSY_IMAGE_FORMATS = frozenset({b"jpeg"})
"""Source formats that stay lossy on the way out. PNG, GIF and TIFF are kept
lossless: they are what screenshots, charts and diagrams arrive as, and the
compression artefacts of a lossy re-encode blur exactly the small text a
reader needs."""


class ExtractStage(WorkerStage):
    """Turns a claimed document into chunks, embeddings and stored artifacts."""

    async def _process_extract(self, claimed_run: ProcessingRun) -> None:
        lease_token = self._require_lease_token(claimed_run)
        if claimed_run.status == RUN_EMBEDDING:
            await self._process_embeddings(claimed_run, lease_token)
            return
        await self._discard_previous_attempt_artifacts(claimed_run, lease_token)
        document = await self._load_document(claimed_run)
        if document.deleted_at is not None:
            await self._cancel_run(claimed_run.id, lease_token)
            return
        if document.bucket != self._settings.s3_raw_bucket:
            raise PermanentProcessingError("Document references an unapproved raw bucket")
        expected_key = (
            f"workspaces/{document.origin_workspace_id}/objects/{document.sha256}/{document.id}"
        )
        if document.object_key != expected_key:
            raise PermanentProcessingError("Object key does not match document identity")
        if document.size_bytes > self._settings.max_source_bytes:
            raise PermanentProcessingError("Document exceeds the processing size limit")

        if document.detected_media_type == CSV_MEDIA_TYPE:
            await self._process_csv_extract(claimed_run, lease_token, document)
            return

        if document.detected_media_type == XLSX_MEDIA_TYPE:
            await self._process_xlsx_extract(claimed_run, lease_token, document)
            return

        if document.detected_media_type == JSON_MEDIA_TYPE:
            await self._process_json_extract(claimed_run, lease_token, document)
            return

        self._settings.processing_temp_dir.mkdir(parents=True, exist_ok=True)
        suffix = _SOURCE_SUFFIX.get(document.detected_media_type)
        if suffix is None:
            raise PermanentProcessingError(
                f"No source suffix for media type: {document.detected_media_type}"
            )
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="context-source-",
            suffix=suffix,
            dir=self._settings.processing_temp_dir,
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        extraction_path = temporary_path
        artifact_key: str | None = None
        manifest_key: str | None = None
        chunks_persisted = False
        try:
            downloaded = await to_thread.run_sync(
                partial(
                    self._storage.download_file,
                    temporary_path,
                    bucket=document.bucket,
                    key=document.object_key,
                    max_bytes=self._settings.max_source_bytes,
                )
            )
            if downloaded.size_bytes != document.size_bytes:
                raise PermanentProcessingError("Downloaded object size does not match the event")
            if downloaded.sha256 != document.sha256:
                raise PermanentProcessingError("Downloaded object hash does not match the event")

            await self._set_phase(claimed_run.id, lease_token, RUN_AWAITING_PARSER)
            async with self._extraction_slots:
                await self._set_phase(claimed_run.id, lease_token, RUN_EXTRACTING)
                extraction_media_type = document.detected_media_type
                if document.detected_media_type == PPTX_MEDIA_TYPE:
                    try:
                        extraction_path = await to_thread.run_sync(
                            partial(conversion.convert_to_pdf, temporary_path)
                        )
                    except conversion.ConversionUnavailableError as exc:
                        raise PermanentProcessingError(
                            "This worker cannot convert presentations: no LibreOffice "
                            "is installed in the image"
                        ) from exc
                    except conversion.ConversionError as exc:
                        raise PermanentProcessingError(
                            f"The presentation could not be converted to PDF: {exc}"
                        ) from exc
                    extraction_media_type = PDF_MEDIA_TYPE
                try:
                    extraction = await self._extract_with_heartbeat(
                        claimed_run.id,
                        lease_token,
                        extraction_path,
                        media_type=extraction_media_type,
                    )
                except ExtractionResourceError as exc:
                    raise PermanentProcessingError(
                        f"Extraction ran out of memory: {exc}. Raise "
                        f"RETRIV_PARSER_MEMORY_LIMIT_BYTES (currently "
                        f"{self._settings.parser_memory_limit_bytes / 1024**3:.1f} GiB) "
                        f"and requeue this document."
                    ) from exc
            await self._ensure_active(claimed_run.id, lease_token)
            extraction = await self._describe_images(claimed_run.id, lease_token, extraction)
            await self._ensure_active(claimed_run.id, lease_token)
            self._validate_extraction(extraction)

            artifact_prefix = (
                f"workspaces/{document.origin_workspace_id}/documents/{document.id}/"
                f"runs/{claimed_run.id}/attempts/{lease_token}"
            )
            artifact_key = f"{artifact_prefix}/document.json.gz"
            manifest_key = f"{artifact_prefix}/manifest.json"
            compressed_document = await to_thread.run_sync(
                partial(gzip.compress, extraction.document_json, compresslevel=3, mtime=0)
            )
            artifact_sha256 = hashlib.sha256(compressed_document).hexdigest()
            manifest = self._build_manifest(
                run=claimed_run,
                document=document,
                extraction=extraction,
                artifact_key=artifact_key,
                artifact_sha256=artifact_sha256,
            )
            manifest_bytes = json.dumps(
                manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()

            await self._set_artifact_keys(
                claimed_run.id,
                lease_token,
                artifact_key=artifact_key,
                manifest_key=manifest_key,
            )
            await self._set_phase(claimed_run.id, lease_token, RUN_STORING_ARTIFACT)
            await to_thread.run_sync(
                partial(
                    self._storage.put_bytes,
                    compressed_document,
                    bucket=self._settings.s3_artifact_bucket,
                    key=artifact_key,
                    content_type="application/json",
                    content_encoding="gzip",
                    sha256=artifact_sha256,
                )
            )
            await to_thread.run_sync(
                partial(
                    self._storage.put_bytes,
                    manifest_bytes,
                    bucket=self._settings.s3_artifact_bucket,
                    key=manifest_key,
                    content_type="application/json",
                    content_encoding=None,
                    sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                )
            )
            stored_images: list[DocumentImage] = []
            if extraction.images:
                await self._set_phase(claimed_run.id, lease_token, RUN_STORING_ARTIFACT)
                stored_images = await self._store_images(
                    claimed_run.id,
                    document,
                    extraction.images,
                    extraction.image_descriptions_by_ref or {},
                    artifact_prefix,
                )

            await self._set_phase(claimed_run.id, lease_token, RUN_CHUNKING)
            chunks_persisted = await self._persist_chunks(
                claimed_run.id,
                lease_token,
                document,
                extraction,
                artifact_key=artifact_key,
                manifest_key=manifest_key,
                stored_images=stored_images,
            )
            if not chunks_persisted:
                await self._delete_artifacts(artifact_key, manifest_key)
        except Exception:
            if artifact_key is not None and manifest_key is not None:
                await self._delete_artifacts(artifact_key, manifest_key)
            raise
        finally:
            await to_thread.run_sync(partial(temporary_path.unlink, missing_ok=True))
            if extraction_path != temporary_path:
                await to_thread.run_sync(
                    partial(shutil.rmtree, extraction_path.parent, ignore_errors=True)
                )
        if chunks_persisted:
            await self._process_embeddings(claimed_run, lease_token)

    async def _store_images(
        self,
        run_id: UUID,
        document: Document,
        images: list[ExtractedImage],
        descriptions: dict[str, str],
        artifact_prefix: str,
    ) -> list[DocumentImage]:
        """Ship a document's pictures to the artifact bucket, sized for a model.

        One object per picture: a render bounded to the edge a vision model
        reads at. A model downscales past that edge itself, so the larger
        render buys nothing -- and when a picture cannot be re-read at all,
        its own bytes are stored as they came rather than failing the run.
        The rows returned here are written inside the run's committing
        transaction, so a crashed attempt leaves objects no database row
        points at and the folder sweep reclaims them.
        """
        semaphore = asyncio.Semaphore(8)

        async def store_one(image: ExtractedImage) -> DocumentImage:
            async with semaphore:
                data, media_type = await to_thread.run_sync(
                    partial(self._preview_png, image.data, image.media_type)
                )
                object_key = image_object_keys(image.ref, media_type, artifact_prefix)
                await to_thread.run_sync(
                    partial(
                        self._storage.put_bytes,
                        data,
                        bucket=self._settings.s3_artifact_bucket,
                        key=object_key,
                        content_type=media_type,
                        content_encoding=None,
                        sha256=hashlib.sha256(data).hexdigest(),
                    )
                )
                description = descriptions.get(image.ref, "")
                return DocumentImage(
                    document_id=document.id,
                    ref=image.ref,
                    bucket=self._settings.s3_artifact_bucket,
                    object_key=object_key,
                    media_type=media_type,
                    size_bytes=len(data),
                    page_number=image.page_number,
                    describe_hint=image.describe_hint,
                    caption=image.caption,
                    description=description,
                    described=bool(description),
                )

        if not images:
            return []
        return list(await asyncio.gather(*(store_one(image) for image in images)))

    def _preview_png(self, data: bytes, media_type: str) -> tuple[bytes, str]:
        import pymupdf

        image_format = _image_format_of(data)
        if image_format is None:
            return data, media_type
        size = _image_pixel_size(data, image_format)
        if size is None:
            return data, media_type
        long_edge = max(size)
        if long_edge <= _IMAGE_PREVIEW_EDGE:
            return data, media_type
        factor = _IMAGE_PREVIEW_EDGE / long_edge

        try:
            source = pymupdf.open(stream=data)
        except Exception:
            return data, media_type
        try:
            page = source[0]
            # get_pixmap scales the bitmap by the DPI in its metadata, so a
            # plain call is not the header's pixel count. The scale is written
            # against page points to land on the pixel target exactly:
            # scale = (header_pixels * factor) / page_points.
            scale_x = size[0] * factor / max(page.rect.width, 1e-6)
            scale_y = size[1] * factor / max(page.rect.height, 1e-6)
            rendered = page.get_pixmap(matrix=pymupdf.Matrix(scale_x, scale_y), alpha=False)
            if image_format in _LOSSY_IMAGE_FORMATS:
                preview = rendered.tobytes("jpeg", jpg_quality=_PREVIEW_JPEG_QUALITY)
                preview_media_type = "image/jpeg"
            else:
                preview = rendered.tobytes("png")
                preview_media_type = "image/png"
            if len(preview) >= len(data):
                return data, media_type
            return preview, preview_media_type
        except Exception:
            return data, media_type
        finally:
            source.close()

    def _validate_extraction(self, extraction: ExtractionResult) -> None:
        if not extraction.document_json:
            raise PermanentProcessingError("Extractor returned an empty document artifact")
        if not extraction.chunks:
            raise PermanentProcessingError("Extractor returned no document chunks")
        if len(extraction.chunks) > self._settings.max_chunks_per_document:
            raise PermanentProcessingError("Document produced too many chunks")
        if any(not chunk.text.strip() for chunk in extraction.chunks):
            raise PermanentProcessingError("Extractor returned an empty chunk")
        if len(extraction.document_json) > self._settings.max_artifact_bytes:
            raise PermanentProcessingError("Document artifact exceeds the processing limit")
        extracted_text_bytes = sum(len(chunk.text.encode("utf-8")) for chunk in extraction.chunks)
        if extracted_text_bytes > self._settings.max_extracted_text_bytes:
            raise PermanentProcessingError("Extracted text exceeds the processing limit")
        self._validate_extraction_coverage(extraction)

    def _validate_extraction_coverage(self, extraction: ExtractionResult) -> None:
        minimum = self._settings.min_extraction_coverage
        source_chars = extraction.source_text_chars
        if source_chars <= 0:
            return
        extracted_chars = sum(len(chunk.text) for chunk in extraction.chunks)
        ratio = extracted_chars / source_chars
        if ratio < minimum:
            pages = {
                page
                for chunk in extraction.chunks
                for page in chunk.page_numbers
                if isinstance(page, int)
            }
            logger.error(
                "Extraction coverage below minimum: extracted=%d source=%d ratio=%.4f "
                "chunks=%d pages_covered=%d pages_total=%d first_page=%s last_page=%s "
                "ocr=%s extractor=%s",
                extracted_chars,
                source_chars,
                ratio,
                len(extraction.chunks),
                len(pages),
                extraction.page_count,
                min(pages) if pages else None,
                max(pages) if pages else None,
                extraction.ocr_enabled,
                extraction.extractor_version,
            )
            raise PermanentProcessingError(
                f"Extraction kept only {ratio:.0%} of the text in this document "
                f"({extracted_chars} of {source_chars} characters, "
                f"{len(pages)} of {extraction.page_count or 'unknown'} pages); "
                f"at least {minimum:.0%} is required"
            )

    def _build_manifest(
        self,
        *,
        run: ProcessingRun,
        document: Document,
        extraction: ExtractionResult,
        artifact_key: str,
        artifact_sha256: str,
    ) -> dict[str, object]:
        return {
            "artifact_type": "retriv-markdown",
            "artifact_schema_version": 2,
            "workspace_id": str(document.origin_workspace_id),
            "document_id": str(document.id),
            "run_id": str(run.id),
            "source": {
                "bucket": document.bucket,
                "object_key": document.object_key,
                "sha256": document.sha256,
                "filename": document.original_filename,
                "media_type": document.detected_media_type,
                "size_bytes": document.size_bytes,
            },
            "pipeline": {
                "name": "retriv-context-pipeline",
                "version": self._settings.pipeline_version,
                "extractor_version": extraction.extractor_version,
                "ocr_enabled": extraction.ocr_enabled,
                "chunk_max_tokens": self._settings.chunk_max_tokens,
                "source_text_chars": extraction.source_text_chars,
                "extracted_text_chars": sum(len(chunk.text) for chunk in extraction.chunks),
            },
            "artifact": {
                "bucket": self._settings.s3_artifact_bucket,
                "key": artifact_key,
                "content_type": "application/json",
                "content_encoding": "gzip",
                "sha256": artifact_sha256,
            },
            "vision": {
                "enabled": self._settings.image_processing_enabled,
                "model": self._settings.vlm_model,
                "images_found": len(extraction.images),
                "images_described": self._count_described(extraction.chunks),
            },
            "chunk_count": len(extraction.chunks),
        }

    @staticmethod
    def _count_described(chunks: list[ExtractedChunk]) -> int:
        return sum(
            1
            for chunk in chunks
            for entry in (chunk.provenance.get("images") or [])
            if isinstance(entry, dict) and entry.get("described")
        )

    async def _persist_chunks(
        self,
        run_id: UUID,
        lease_token: UUID,
        document: Document,
        extraction: ExtractionResult,
        *,
        artifact_key: str,
        manifest_key: str,
        stored_images: list[DocumentImage],
    ) -> bool:
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            stored_document = await session.scalar(
                select(Document).where(Document.id == document.id).with_for_update()
            )
            run = await session.get(ProcessingRun, run_id)
            if stored_document is None or run is None:
                raise PermanentProcessingError("Processing state disappeared")
            if run.lease_token != lease_token:
                raise LeaseLostError()
            if stored_document.deleted_at is not None or run.status == RUN_CANCELLED:
                run.status = RUN_CANCELLED
                run.lease_until = None
                run.lease_token = None
                run.completed_at = now
                return False

            await session.execute(
                delete(ChunkEmbedding).where(ChunkEmbedding.processing_run_id == run_id)
            )
            await session.execute(
                delete(DocumentChunk).where(DocumentChunk.processing_run_id == run_id)
            )
            await session.execute(
                delete(DocumentImage).where(DocumentImage.document_id == document.id)
            )
            session.add_all(stored_images)
            chunk_rows: list[dict[str, object]] = []
            embedding_rows: list[dict[str, object]] = []
            for ordinal, chunk in enumerate(extraction.chunks):
                content_hash = hashlib.sha256(chunk.text.encode()).hexdigest()
                chunk_id = uuid5(run_id, f"{ordinal}:{content_hash}")
                chunk_rows.append(
                    {
                        "id": chunk_id,
                        "origin_workspace_id": document.origin_workspace_id,
                        "document_id": document.id,
                        "processing_run_id": run_id,
                        "ordinal": ordinal,
                        "text": chunk.text,
                        "token_count": chunk.token_count,
                        "section_path": chunk.section_path,
                        "section_key": chunk.section_key,
                        "is_heading_only": chunk.is_heading_only,
                        "page_numbers": chunk.page_numbers,
                        "provenance": chunk.provenance,
                        "content_hash": content_hash,
                    }
                )
                embedding_rows.append(
                    {
                        "chunk_id": chunk_id,
                        "embedding_profile": self._settings.embedding_profile,
                        "origin_workspace_id": document.origin_workspace_id,
                        "document_id": document.id,
                        "processing_run_id": run_id,
                        "model": self._settings.embedding_model,
                        "dimensions": self._settings.embedding_dimensions,
                        "content_hash": content_hash,
                        "status": EMBEDDING_PENDING,
                        "attempts": 0,
                        "last_error": None,
                        "embedded_at": None,
                    }
                )
            for start in range(0, len(chunk_rows), 500):
                await session.execute(insert(DocumentChunk), chunk_rows[start : start + 500])
            for start in range(0, len(embedding_rows), 500):
                await session.execute(insert(ChunkEmbedding), embedding_rows[start : start + 500])
            run.status = RUN_EMBEDDING
            run.artifact_bucket = self._settings.s3_artifact_bucket
            run.artifact_key = artifact_key
            run.manifest_key = manifest_key
            run.chunk_count = len(extraction.chunks)
            run.embedded_chunk_count = 0
            run.embedding_profile = self._settings.embedding_profile
            run.embedding_model = self._settings.embedding_model
            run.embedding_dimensions = self._settings.embedding_dimensions
            run.completed_at = None
            return True

    async def _extract_with_heartbeat(
        self,
        run_id: UUID,
        lease_token: UUID,
        path: Path,
        *,
        media_type: str,
    ) -> ExtractionResult:
        stop_event = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat_lease(run_id, lease_token, stop_event))
        try:
            with _tracer.start_as_current_span(
                "extract", attributes={"retriv.media_type": media_type}
            ) as span:
                try:
                    async with asyncio.timeout(self._settings.processing_timeout_seconds):
                        extract_async = getattr(self._extractor, "extract_async", None)
                        if callable(extract_async):
                            extraction = await extract_async(path, media_type=media_type)
                        else:
                            extraction = await to_thread.run_sync(
                                partial(self._extractor.extract, path, media_type=media_type),
                                abandon_on_cancel=True,
                            )
                except Exception as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    raise
                span.set_attribute("retriv.page_count", extraction.page_count)
                return extraction
        except TimeoutError as exc:
            raise ExtractionError("Document extraction exceeded the time limit") from exc
        finally:
            stop_event.set()
            await heartbeat

    async def _describe_images(
        self,
        run_id: UUID,
        lease_token: UUID,
        extraction: ExtractionResult,
    ) -> ExtractionResult:
        images: list[ExtractedImage] = []
        if self._settings.image_processing_enabled:
            images = extraction.images
            if self._settings.vlm_max_images_per_document:
                images = images[: self._settings.vlm_max_images_per_document]
        descriptions: dict[str, str] = {}
        model_name = self._settings.vlm_model
        if images:
            provider, model_name, owned = await self._resolve_vision_provider()
            if provider is None:
                raise PermanentProcessingError(
                    "Image processing is enabled but no vision provider or admin agent model "
                    "is configured"
                )
            await self._set_phase(run_id, lease_token, RUN_DESCRIBING)
            stop_event = asyncio.Event()
            heartbeat = asyncio.create_task(self._heartbeat_lease(run_id, lease_token, stop_event))
            try:
                descriptions = await self._describe_all(provider, extraction, images)
            finally:
                stop_event.set()
                await heartbeat
                if owned and hasattr(provider, "aclose"):
                    await provider.aclose()
        usable = {
            ref: description
            for ref, description in descriptions.items()
            if not is_no_figure_reply(description)
        }
        chunks = await to_thread.run_sync(
            partial(
                merge_descriptions,
                extraction.chunks,
                {
                    ref: ("" if is_no_figure_reply(description) else description)
                    for ref, description in descriptions.items()
                },
                images=images,
                tokenizer_name=self._settings.chunk_tokenizer,
                model=model_name,
            )
        )
        return replace(extraction, chunks=chunks, image_descriptions_by_ref=usable)

    async def _describe_all(
        self,
        provider: VisionProvider,
        extraction: ExtractionResult,
        images: list[ExtractedImage],
    ) -> dict[str, str]:
        section_paths_by_ref: dict[str, list[str]] = {}
        for chunk in extraction.chunks:
            for ref in picture_refs(chunk.text):
                section_paths_by_ref.setdefault(ref, chunk.section_path)

        async def describe_one(image: ExtractedImage) -> str:
            context = build_context(section_paths_by_ref.get(image.ref, []), image.caption)
            async with self._vlm_slots:
                return await provider.describe(image, context=context)

        with _tracer.start_as_current_span(
            "describe", attributes={"retriv.image_count": len(images)}
        ) as span:
            try:
                async with asyncio.timeout(self._settings.processing_timeout_seconds):
                    results = await asyncio.gather(
                        *(describe_one(image) for image in images),
                        return_exceptions=True,
                    )
            except TimeoutError as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                raise ExtractionError(
                    "Describing the document's pictures exceeded the time limit"
                ) from exc
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return {
            image.ref: str(description) for image, description in zip(images, results, strict=True)
        }

    async def _discard_previous_attempt_artifacts(
        self, run: ProcessingRun, lease_token: UUID
    ) -> None:
        if run.artifact_key is None and run.manifest_key is None:
            return
        prefix = next(
            (key.rsplit("/", 1)[0] for key in (run.artifact_key, run.manifest_key) if key),
            None,
        )
        if prefix is not None:
            await to_thread.run_sync(
                partial(
                    self._storage.delete_prefix,
                    bucket=self._settings.s3_artifact_bucket,
                    prefix=f"{prefix}/",
                )
            )
        async with self._session_factory() as session:
            result = await session.execute(
                update(ProcessingRun)
                .where(
                    ProcessingRun.id == run.id,
                    ProcessingRun.lease_token == lease_token,
                )
                .values(artifact_bucket=None, artifact_key=None, manifest_key=None)
            )
            await session.commit()
            if getattr(result, "rowcount", 0) != 1:
                raise LeaseLostError()

    async def _load_document(self, run: ProcessingRun) -> Document:
        async with self._session_factory() as session:
            document = await session.get(Document, run.document_id)
            if document is None:
                raise PermanentProcessingError("Source document metadata is missing")
            return document

    async def _cancel_run(self, run_id: UUID, lease_token: UUID) -> None:
        async with self._session_factory() as session:
            result = await session.execute(
                update(ProcessingRun)
                .where(
                    ProcessingRun.id == run_id,
                    ProcessingRun.lease_token == lease_token,
                )
                .values(
                    status=RUN_CANCELLED,
                    lease_until=None,
                    lease_token=None,
                    completed_at=utcnow(),
                    last_error="Document was deleted at the source",
                )
            )
            await session.commit()
            if getattr(result, "rowcount", 0) != 1:
                raise LeaseLostError()
