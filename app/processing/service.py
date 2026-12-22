from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    ACTIVE_RUN_STATUSES,
    JOB_DELETE,
    JOB_EXTRACT,
    RUN_CANCELLED,
    RUN_QUEUED,
    RUN_UNSUPPORTED,
    Document,
    ProcessingRun,
)
from app.documents.validation import (
    CSV_MEDIA_TYPE,
    DOCX_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    PPTX_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
)
from app.processing.events import notify_processing_change

SUPPORTED_MEDIA_TYPES = frozenset(
    {
        PDF_MEDIA_TYPE,
        DOCX_MEDIA_TYPE,
        PPTX_MEDIA_TYPE,
        XLSX_MEDIA_TYPE,
        CSV_MEDIA_TYPE,
        JSON_MEDIA_TYPE,
    }
)


def initial_extract_status(media_type: str) -> str:
    return RUN_QUEUED if media_type in SUPPORTED_MEDIA_TYPES else RUN_UNSUPPORTED


async def enqueue_extract(
    session: AsyncSession, document: Document, settings: Settings
) -> ProcessingRun:
    existing_run = await session.scalar(
        select(ProcessingRun).where(
            ProcessingRun.document_id == document.id,
            ProcessingRun.job_kind == JOB_EXTRACT,
        )
    )
    if existing_run is not None:
        return existing_run

    status = initial_extract_status(document.detected_media_type)
    run = ProcessingRun(
        id=uuid4(),
        document_id=document.id,
        origin_workspace_id=document.origin_workspace_id,
        job_kind=JOB_EXTRACT,
        pipeline_version=settings.pipeline_version,
        status=status,
        completed_at=datetime.now(UTC) if status == RUN_UNSUPPORTED else None,
        last_error=(
            None
            if status == RUN_QUEUED
            else f"Media type {document.detected_media_type!r} is not processed by this pipeline"
        ),
    )
    session.add(run)
    document.active_processing_run_id = run.id
    await notify_processing_change(session)
    return run


async def enqueue_reextract(
    session: AsyncSession, document: Document, settings: Settings
) -> ProcessingRun:
    run = ProcessingRun(
        id=uuid4(),
        document_id=document.id,
        origin_workspace_id=document.origin_workspace_id,
        job_kind=JOB_EXTRACT,
        pipeline_version=settings.pipeline_version,
        status=RUN_QUEUED,
    )
    session.add(run)
    document.active_processing_run_id = run.id
    await notify_processing_change(session)
    return run


async def enqueue_delete(
    session: AsyncSession, document: Document, settings: Settings
) -> ProcessingRun | None:
    if document.deleted_at is None:
        document.deleted_at = datetime.now(UTC)
    document.active_processing_run_id = None

    await session.execute(
        update(ProcessingRun)
        .where(
            ProcessingRun.document_id == document.id,
            ProcessingRun.job_kind == JOB_EXTRACT,
            ProcessingRun.status.in_((*ACTIVE_RUN_STATUSES, RUN_QUEUED)),
        )
        .values(
            status=RUN_CANCELLED,
            lease_until=None,
            lease_token=None,
            completed_at=datetime.now(UTC),
            last_error="Document was deleted",
        )
    )

    existing_delete_run = await session.scalar(
        select(ProcessingRun.id).where(
            ProcessingRun.document_id == document.id,
            ProcessingRun.job_kind == JOB_DELETE,
            ProcessingRun.status.in_((RUN_QUEUED, *ACTIVE_RUN_STATUSES)),
        )
    )
    if existing_delete_run is not None:
        await notify_processing_change(session)
        return None

    run = ProcessingRun(
        id=uuid4(),
        document_id=document.id,
        origin_workspace_id=document.origin_workspace_id,
        job_kind=JOB_DELETE,
        pipeline_version=settings.pipeline_version,
        status=RUN_QUEUED,
    )
    session.add(run)
    await notify_processing_change(session)
    return run


def derived_document_status(document: Document, run: ProcessingRun | None) -> str:
    if document.deleted_at is not None:
        return "deleting"
    if run is None:
        return "ready"
    if run.status == "ready":
        return "ready"
    if run.status in {"failed", "cancelled", "unsupported_format"}:
        return run.status
    return "processing"


async def load_active_run(session: AsyncSession, document: Document) -> ProcessingRun | None:
    if document.active_processing_run_id is None:
        return None
    return await session.get(ProcessingRun, document.active_processing_run_id)
