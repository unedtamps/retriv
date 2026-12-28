"""Tabular extraction: CSV, XLSX and JSON rows, plus workbook picture description."""

import asyncio
import csv
import hashlib
import io
import json
import os
import tempfile
from collections.abc import Iterator, Sequence
from functools import partial
from pathlib import Path
from uuid import UUID, uuid5

from anyio import to_thread
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import delete, insert, select

from app.db.models import (
    RUN_AWAITING_PARSER,
    RUN_CANCELLED,
    RUN_CHUNKING,
    RUN_DESCRIBING,
    RUN_EXTRACTING,
    RUN_READY,
    RUN_STORING_ARTIFACT,
    Document,
    DocumentImage,
    DocumentRow,
    ProcessingRun,
)
from app.documents.json_protocol import (
    JsonLimits,
    JsonProtocolError,
    validate_json_protocol,
)
from app.documents.validation import (
    CSV_ENCODINGS,
    sniff_delimiter,
    uniquify_columns,
)
from app.extraction.base import ExtractionError, TabularTable
from app.extraction.xlsx_reader import (
    SheetPicture,
    SheetTable,
    WorkbookError,
    WorkbookTooLargeError,
    read_workbook,
)
from app.observability.tracing import get_tracer
from app.processing.base import (
    LeaseLostError,
    PermanentProcessingError,
    WorkerStage,
    utcnow,
)

_tracer = get_tracer(__name__)

_ROW_INSERT_BATCH = 1_000
_JSON_ROW_BATCH_BYTES = 8 * 1024 * 1024
"""JSON rows can carry nested values, so a thousand-row batch can be large.

Flush a JSON batch once its serialised rows reach this size; CSV and workbook
rows keep the count-only batching they have always used."""


class TabularStage(WorkerStage):
    """Persists spreadsheet-style documents as rows instead of text chunks."""

    async def _process_csv_extract(
        self, claimed_run: ProcessingRun, lease_token: UUID, document: Document
    ) -> None:
        if document.bucket != self._settings.s3_raw_bucket:
            raise PermanentProcessingError("Document references an unapproved raw bucket")
        expected_key = (
            f"workspaces/{document.origin_workspace_id}/objects/{document.sha256}/{document.id}"
        )
        if document.object_key != expected_key:
            raise PermanentProcessingError("Object key does not match document identity")
        if document.size_bytes > self._settings.max_source_bytes:
            raise PermanentProcessingError("Document exceeds the processing size limit")

        self._settings.processing_temp_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="context-source-",
            suffix=".csv",
            dir=self._settings.processing_temp_dir,
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        manifest_key: str | None = None
        rows_persisted = False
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
                csv_text = await to_thread.run_sync(partial(self._decode_csv, temporary_path))
                columns, delimiter = await to_thread.run_sync(partial(self._inspect_csv, csv_text))

            artifact_prefix = (
                f"workspaces/{document.origin_workspace_id}/documents/{document.id}/"
                f"runs/{claimed_run.id}/attempts/{lease_token}"
            )
            manifest_key = f"{artifact_prefix}/manifest.json"
            manifest_bytes = json.dumps(
                {
                    "columns": columns,
                    "delimiter": delimiter,
                    "encoding": CSV_ENCODINGS[0],
                    "media_type": document.detected_media_type,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
            await self._set_artifact_keys(
                claimed_run.id,
                lease_token,
                artifact_key=None,
                manifest_key=manifest_key,
            )
            await self._set_phase(claimed_run.id, lease_token, RUN_STORING_ARTIFACT)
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

            await self._set_phase(claimed_run.id, lease_token, RUN_CHUNKING)
            rows_persisted = await self._persist_tabular_rows(
                claimed_run.id,
                lease_token,
                document,
                [
                    SheetTable(
                        name="",
                        columns=columns,
                        header_row=1,
                        rows=self._iter_csv_rows(csv_text, columns, delimiter),
                    )
                ],
                manifest_key=manifest_key,
                stored_images=[],
            )
            if not rows_persisted:
                await self._delete_artifacts(None, manifest_key)
            else:
                await self._sweep_superseded_artifacts(document.id, claimed_run.id)
        except Exception:
            if manifest_key is not None:
                await self._delete_artifacts(None, manifest_key)
            raise
        finally:
            await to_thread.run_sync(partial(temporary_path.unlink, missing_ok=True))

    async def _process_xlsx_extract(
        self, claimed_run: ProcessingRun, lease_token: UUID, document: Document
    ) -> None:
        if document.bucket != self._settings.s3_raw_bucket:
            raise PermanentProcessingError("Document references an unapproved raw bucket")
        expected_key = (
            f"workspaces/{document.origin_workspace_id}/objects/{document.sha256}/{document.id}"
        )
        if document.object_key != expected_key:
            raise PermanentProcessingError("Object key does not match document identity")
        if document.size_bytes > self._settings.max_source_bytes:
            raise PermanentProcessingError("Document exceeds the processing size limit")

        self._settings.processing_temp_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="context-source-",
            suffix=".xlsx",
            dir=self._settings.processing_temp_dir,
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        manifest_key: str | None = None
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
                try:
                    reading = await to_thread.run_sync(
                        partial(
                            read_workbook,
                            temporary_path,
                            max_sheets=self._settings.max_xlsx_sheets,
                            max_rows=self._settings.max_csv_rows,
                            max_columns=self._settings.max_csv_columns,
                            max_images=self._settings.max_xlsx_images,
                        )
                    )
                except WorkbookTooLargeError as exc:
                    raise PermanentProcessingError(str(exc)) from exc
                except WorkbookError as exc:
                    raise PermanentProcessingError(
                        f"The workbook could not be read: {exc}"
                    ) from exc

            artifact_prefix = (
                f"workspaces/{document.origin_workspace_id}/documents/{document.id}/"
                f"runs/{claimed_run.id}/attempts/{lease_token}"
            )
            manifest_key = f"{artifact_prefix}/manifest.json"
            manifest_bytes = json.dumps(
                {
                    "artifact_type": "retriv-spreadsheet",
                    "sheets": [
                        {
                            "sheet": table.name,
                            "columns": table.columns,
                            "header_row": table.header_row,
                        }
                        for table in reading.tables
                    ],
                    "skipped": [
                        {"sheet": sheet.name, "reason": sheet.reason} for sheet in reading.skipped
                    ],
                    "visuals_skipped": reading.visuals_skipped,
                    "media_type": document.detected_media_type,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
            await self._set_artifact_keys(
                claimed_run.id,
                lease_token,
                artifact_key=None,
                manifest_key=manifest_key,
            )
            await self._set_phase(claimed_run.id, lease_token, RUN_STORING_ARTIFACT)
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

            descriptions: dict[str, str] = {}
            if reading.pictures and self._settings.image_processing_enabled:
                descriptions = await self._describe_xlsx_images(
                    claimed_run.id, lease_token, reading.pictures
                )
            await self._ensure_active(claimed_run.id, lease_token)

            stored_images = await self._store_images(
                claimed_run.id,
                document,
                [picture.image for picture in reading.pictures],
                descriptions,
                artifact_prefix,
            )

            await self._set_phase(claimed_run.id, lease_token, RUN_CHUNKING)
            rows_persisted = await self._persist_tabular_rows(
                claimed_run.id,
                lease_token,
                document,
                reading.tables,
                manifest_key=manifest_key,
                stored_images=stored_images,
            )
            if not rows_persisted:
                await self._delete_artifacts(None, manifest_key)
            else:
                await self._sweep_superseded_artifacts(document.id, claimed_run.id)
        except Exception:
            if manifest_key is not None:
                await self._delete_artifacts(None, manifest_key)
            raise
        finally:
            await to_thread.run_sync(partial(temporary_path.unlink, missing_ok=True))

    async def _process_json_extract(
        self, claimed_run: ProcessingRun, lease_token: UUID, document: Document
    ) -> None:
        if document.bucket != self._settings.s3_raw_bucket:
            raise PermanentProcessingError("Document references an unapproved raw bucket")
        expected_key = (
            f"workspaces/{document.origin_workspace_id}/objects/{document.sha256}/{document.id}"
        )
        if document.object_key != expected_key:
            raise PermanentProcessingError("Object key does not match document identity")
        if document.size_bytes > self._settings.max_json_bytes:
            raise PermanentProcessingError("Document exceeds the JSON processing size limit")

        self._settings.processing_temp_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="context-source-",
            suffix=".json",
            dir=self._settings.processing_temp_dir,
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        manifest_key: str | None = None
        rows_persisted = False
        try:
            downloaded = await to_thread.run_sync(
                partial(
                    self._storage.download_file,
                    temporary_path,
                    bucket=document.bucket,
                    key=document.object_key,
                    max_bytes=self._settings.max_json_bytes,
                )
            )
            if downloaded.size_bytes != document.size_bytes:
                raise PermanentProcessingError("Downloaded object size does not match the event")
            if downloaded.sha256 != document.sha256:
                raise PermanentProcessingError("Downloaded object hash does not match the event")

            await self._set_phase(claimed_run.id, lease_token, RUN_AWAITING_PARSER)
            async with self._extraction_slots:
                await self._set_phase(claimed_run.id, lease_token, RUN_EXTRACTING)
                raw = await to_thread.run_sync(temporary_path.read_bytes)
                try:
                    parsed = await to_thread.run_sync(
                        partial(
                            validate_json_protocol,
                            raw,
                            JsonLimits.from_settings(self._settings),
                        )
                    )
                except JsonProtocolError as exc:
                    raise PermanentProcessingError(
                        f"The JSON data does not follow the retriv-json v1 protocol: {exc.detail}"
                    ) from exc

            artifact_prefix = (
                f"workspaces/{document.origin_workspace_id}/documents/{document.id}/"
                f"runs/{claimed_run.id}/attempts/{lease_token}"
            )
            manifest_key = f"{artifact_prefix}/manifest.json"
            manifest_bytes = json.dumps(
                {
                    "artifact_type": "retriv-json",
                    "protocol": "retriv-json",
                    "protocol_version": 1,
                    "tables": [
                        {
                            "sheet": table.name,
                            "columns": table.schema,
                            "rows": len(table.rows),
                        }
                        for table in parsed.tables
                    ],
                    "media_type": document.detected_media_type,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
            await self._set_artifact_keys(
                claimed_run.id,
                lease_token,
                artifact_key=None,
                manifest_key=manifest_key,
            )
            await self._set_phase(claimed_run.id, lease_token, RUN_STORING_ARTIFACT)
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

            await self._set_phase(claimed_run.id, lease_token, RUN_CHUNKING)
            rows_persisted = await self._persist_tabular_rows(
                claimed_run.id,
                lease_token,
                document,
                parsed.tables,
                manifest_key=manifest_key,
                stored_images=[],
                batch_bytes_limit=_JSON_ROW_BATCH_BYTES,
            )
            if not rows_persisted:
                await self._delete_artifacts(None, manifest_key)
            else:
                await self._sweep_superseded_artifacts(document.id, claimed_run.id)
        except Exception:
            if manifest_key is not None:
                await self._delete_artifacts(None, manifest_key)
            raise
        finally:
            await to_thread.run_sync(partial(temporary_path.unlink, missing_ok=True))

    async def _describe_xlsx_images(
        self, run_id: UUID, lease_token: UUID, pictures: list[SheetPicture]
    ) -> dict[str, str]:
        provider, _model_name, owned = await self._resolve_vision_provider()
        if provider is None:
            raise PermanentProcessingError(
                "Image processing is enabled but no vision provider or admin agent model "
                "is configured"
            )
        await self._set_phase(run_id, lease_token, RUN_DESCRIBING)
        stop_event = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat_lease(run_id, lease_token, stop_event))

        async def describe_one(picture: SheetPicture) -> str:
            async with self._vlm_slots:
                context = (
                    f'The picture appears on the sheet "{picture.sheet}" '
                    "of a spreadsheet workbook.\n"
                )
                if picture.image.caption.strip():
                    context += f"The chart is titled: {picture.image.caption.strip()}\n"
                return await provider.describe(picture.image, context=context)

        try:
            with _tracer.start_as_current_span(
                "describe", attributes={"retriv.image_count": len(pictures)}
            ) as span:
                try:
                    async with asyncio.timeout(self._settings.processing_timeout_seconds):
                        results = await asyncio.gather(
                            *(describe_one(picture) for picture in pictures),
                            return_exceptions=True,
                        )
                except TimeoutError as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    raise ExtractionError(
                        "Describing the workbook's pictures exceeded the time limit"
                    ) from exc
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            return {
                picture.image.ref: str(description)
                for picture, description in zip(pictures, results, strict=True)
            }
        finally:
            stop_event.set()
            await heartbeat
            if owned and hasattr(provider, "aclose"):
                await provider.aclose()

    def _decode_csv(self, path: Path) -> str:
        raw = path.read_bytes()
        for encoding in CSV_ENCODINGS:
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise PermanentProcessingError("CSV could not be decoded as UTF-8 text")

    def _inspect_csv(self, text: str) -> tuple[list[str], str]:
        delimiter = sniff_delimiter(text)
        try:
            header = next(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
        except (StopIteration, csv.Error) as exc:
            raise PermanentProcessingError("CSV header could not be read") from exc
        return uniquify_columns([name.strip() for name in header]), delimiter

    def _iter_csv_rows(
        self, text: str, columns: list[str], delimiter: str
    ) -> Iterator[dict[str, str]]:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        next(reader, None)
        for row in reader:
            if not row:
                continue
            yield dict(zip(columns, row, strict=False))

    async def _persist_tabular_rows(
        self,
        run_id: UUID,
        lease_token: UUID,
        document: Document,
        tables: Sequence[TabularTable],
        *,
        manifest_key: str,
        stored_images: list[DocumentImage],
        batch_bytes_limit: int | None = None,
    ) -> bool:
        stop_event = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat_lease(run_id, lease_token, stop_event))
        activated = False
        try:
            now = utcnow()
            async with self._session_factory() as session, session.begin():
                run = await session.get(ProcessingRun, run_id)
                if run is None or run.lease_token != lease_token:
                    raise LeaseLostError()
                stored_document = await session.scalar(
                    select(Document).where(Document.id == document.id).with_for_update()
                )
                if stored_document is None:
                    raise PermanentProcessingError("Processing document disappeared")
                if stored_document.deleted_at is not None or run.status == RUN_CANCELLED:
                    run.status = RUN_CANCELLED
                    run.lease_until = None
                    run.lease_token = None
                    run.completed_at = now
                    return False

                await session.execute(
                    delete(DocumentRow).where(DocumentRow.processing_run_id == run_id)
                )
                inserted_total = 0
                catalogue: list[dict[str, object]] = []
                for table in tables:
                    inserted = 0
                    batch: list[dict[str, object]] = []
                    batch_bytes = 0
                    for row_number, row in enumerate(table.rows, start=1):
                        row_data = dict(row)
                        row_bytes = 0
                        if batch_bytes_limit is not None:
                            row_bytes = len(
                                json.dumps(
                                    row_data,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                    default=str,
                                ).encode()
                            )
                            if batch and batch_bytes + row_bytes > batch_bytes_limit:
                                await session.execute(insert(DocumentRow), batch)
                                inserted += len(batch)
                                batch.clear()
                                batch_bytes = 0
                                await asyncio.sleep(0)
                        seed = str(row_number) if not table.name else f"{table.name}:{row_number}"
                        batch.append(
                            {
                                "id": uuid5(run_id, seed),
                                "origin_workspace_id": stored_document.origin_workspace_id,
                                "document_id": stored_document.id,
                                "processing_run_id": run_id,
                                "sheet": table.name,
                                "row_number": row_number,
                                "data": row_data,
                            }
                        )
                        batch_bytes += row_bytes
                        if len(batch) >= _ROW_INSERT_BATCH:
                            await session.execute(insert(DocumentRow), batch)
                            inserted += len(batch)
                            batch.clear()
                            batch_bytes = 0
                            await asyncio.sleep(0)
                    if batch:
                        await session.execute(insert(DocumentRow), batch)
                        inserted += len(batch)
                    inserted_total += inserted
                    catalogue.append(
                        {"sheet": table.name, "columns": table.columns, "rows": inserted}
                    )

                await session.execute(
                    delete(DocumentRow).where(
                        DocumentRow.document_id == stored_document.id,
                        DocumentRow.processing_run_id != run_id,
                    )
                )
                await session.execute(
                    delete(DocumentImage).where(DocumentImage.document_id == stored_document.id)
                )
                session.add_all(stored_images)

                run.status = RUN_READY
                run.lease_until = None
                run.lease_token = None
                run.artifact_bucket = self._settings.s3_artifact_bucket
                run.artifact_key = None
                run.manifest_key = manifest_key
                run.chunk_count = 0
                run.embedded_chunk_count = 0
                run.row_count = inserted_total
                run.csv_columns = catalogue
                run.embedding_profile = None
                run.embedding_model = None
                run.embedding_dimensions = None
                run.completed_at = now
                stored_document.active_processing_run_id = run_id
                activated = True
        finally:
            stop_event.set()
            await heartbeat
        if activated:
            await self._enrich_and_detect_versions(document.id, run_id)
        return activated
