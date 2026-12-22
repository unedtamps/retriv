import json
import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.schemas import ProcessingActivityResponse, ProcessingRunSummary
from app.core.config import Settings, get_settings
from app.db.models import (
    NON_TERMINAL_RUN_STATUSES,
    DocumentWorkspace,
    ProcessingRun,
    User,
    WorkspaceMembership,
)
from app.db.session import get_session, session_factory
from app.processing.events import (
    ProcessingEventHub,
    engine_of,
    get_processing_event_hub,
)
from app.security.auth import (
    CurrentUser,
    authentication_error,
    decode_access_token,
    oauth2_scheme,
)
from app.security.authorization import ROLE_PERMISSIONS

router = APIRouter(prefix="/v1/processing-runs", tags=["processing-runs"])

# The stream re-reads the snapshot on this cadence while runs are in flight, so
# progress arrives even before a worker's notification does. It keeps the
# connection alive on this cadence while nothing is running.
STREAM_ACTIVE_INTERVAL_SECONDS = 2.0
STREAM_IDLE_INTERVAL_SECONDS = 15.0


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """A factory the stream uses to open one short-lived session per snapshot.

    Kept as a dependency, rather than reusing ``get_session``, because an SSE
    response outlives any single request-scoped session. Tests override it with
    their in-memory session factory.
    """
    return session_factory


SessionFactory = Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)]


@router.get("", response_model=ProcessingActivityResponse)
async def list_processing_activity(
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
    today: bool = False,
) -> ProcessingActivityResponse:
    """The caller's runs, across every readable workspace."""
    return await load_processing_activity(session, current_user.id, today=today)


@router.get("/stream")
async def stream_processing_activity(
    request: Request,
    token: Annotated[str, Depends(oauth2_scheme)],
    settings: Annotated[Settings, Depends(get_settings)],
    session_factory: SessionFactory,
) -> StreamingResponse:
    """Push the caller's processing activity as it changes.

    Authenticates using a short-lived session rather than ``CurrentUser``
    (which depends on request-scoped ``get_session`` and would otherwise keep a
    pooled Postgres connection ``idle in transaction`` for the entire SSE
    lifetime).
    """
    claims = decode_access_token(token, settings)
    async with session_factory() as auth_session:
        user = await auth_session.get(User, claims.sub)
        if user is None or not user.is_active or user.auth_version != claims.auth_version:
            raise authentication_error()
        user_id = user.id

    return StreamingResponse(
        processing_activity_events(
            request=request,
            user_id=user_id,
            session_factory=session_factory,
            hub=get_processing_event_hub(),
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def processing_activity_events(
    *,
    request: Request,
    user_id: UUID,
    session_factory: async_sessionmaker[AsyncSession],
    hub: ProcessingEventHub,
    active_interval: float = STREAM_ACTIVE_INTERVAL_SECONDS,
    idle_interval: float = STREAM_IDLE_INTERVAL_SECONDS,
) -> AsyncGenerator[bytes, None]:
    """Yield snapshot frames and keepalives until the caller disconnects.

    Every snapshot opens and closes its own session: an idle stream must never
    keep a pooled database connection checked out while it waits for a change.
    """
    engine = engine_of(session_factory)
    if engine is not None:
        hub.ensure_listener(engine)

    last_items: str | None = None
    last_emit = time.monotonic()
    async with hub.subscribe() as changes:
        while not await request.is_disconnected():
            async with session_factory() as session:
                activity = await load_processing_activity(session, user_id)
            snapshot = activity.model_dump(mode="json")
            items = json.dumps(snapshot["items"])
            if items != last_items:
                last_items = items
                last_emit = time.monotonic()
                frame = json.dumps({"type": "snapshot", **snapshot})
                yield f"data: {frame}\n\n".encode()
            elif time.monotonic() - last_emit >= idle_interval:
                last_emit = time.monotonic()
                yield b": keepalive\n\n"
            busy = any(item.status in NON_TERMINAL_RUN_STATUSES for item in activity.items)
            await hub.wait_for_change(changes, active_interval if busy else idle_interval)
        # The subscriber queue is discarded by ``subscribe`` on the way out, and
        # a cancelled stream unwinds through the same ``finally`` path.


async def load_processing_activity(
    session: AsyncSession, user_id: UUID, *, today: bool = False
) -> ProcessingActivityResponse:
    """Snapshot one caller's activity: the only place the wire shape is built."""
    workspace_ids = await readable_workspace_ids(session, user_id)
    if not workspace_ids:
        return ProcessingActivityResponse(items=[], total=0)

    link_workspace, link_filename = _link_columns(workspace_ids)
    filters: list[Any] = [link_workspace.is_not(None)]
    if today:
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        filters.append(ProcessingRun.created_at >= day_start)
    else:
        filters.append(ProcessingRun.status.in_(NON_TERMINAL_RUN_STATUSES))
    result = await session.execute(
        select(ProcessingRun, link_workspace, link_filename)
        .where(*filters)
        .order_by(ProcessingRun.created_at.desc(), ProcessingRun.id.desc())
        .limit(200)
    )
    items = [
        processing_run_summary(run, workspace_id, filename)
        for run, workspace_id, filename in result.all()
    ]
    return ProcessingActivityResponse(items=items, total=len(items))


def _link_columns(workspace_ids: list[UUID]) -> tuple[Any, Any]:
    workspace = (
        select(DocumentWorkspace.workspace_id)
        .where(
            DocumentWorkspace.document_id == ProcessingRun.document_id,
            DocumentWorkspace.workspace_id.in_(workspace_ids),
            DocumentWorkspace.deleted_at.is_(None),
        )
        .order_by(DocumentWorkspace.workspace_id)
        .limit(1)
        .scalar_subquery()
    )
    filename = (
        select(DocumentWorkspace.filename)
        .where(
            DocumentWorkspace.document_id == ProcessingRun.document_id,
            DocumentWorkspace.workspace_id.in_(workspace_ids),
            DocumentWorkspace.deleted_at.is_(None),
        )
        .order_by(DocumentWorkspace.workspace_id)
        .limit(1)
        .scalar_subquery()
    )
    return workspace, filename


async def readable_workspace_ids(session: AsyncSession, user_id: UUID) -> list[UUID]:
    readable_roles = [
        role for role, permissions in ROLE_PERMISSIONS.items() if "read" in permissions
    ]
    result = await session.scalars(
        select(WorkspaceMembership.workspace_id)
        .where(
            WorkspaceMembership.user_id == user_id,
            WorkspaceMembership.role.in_(readable_roles),
        )
        .order_by(WorkspaceMembership.workspace_id)
    )
    return list(result.all())


def processing_run_summary(
    run: ProcessingRun, workspace_id: UUID, filename: str | None
) -> ProcessingRunSummary:
    return ProcessingRunSummary(
        id=run.id,
        workspace_id=workspace_id,
        document_id=run.document_id,
        filename=filename,
        job_kind=run.job_kind,
        status=run.status,
        attempts=run.attempts,
        chunk_count=run.chunk_count,
        embedded_chunk_count=run.embedded_chunk_count,
        row_count=run.row_count,
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
    )
