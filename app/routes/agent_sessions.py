from __future__ import annotations

from typing import Annotated, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.model_settings import load_agent_model_config
from app.agents.runner import AgentRunManager
from app.agents.sessions import (
    create_agent_session,
    delete_agent_session,
    list_agent_sessions,
    load_session_detail,
    update_agent_session,
)
from app.api.dependencies import CurrentUser
from app.api.schemas import (
    AgentMessageResponse,
    AgentMessageStartResponse,
    AgentRunSummaryResponse,
    AgentSessionCreateRequest,
    AgentSessionDetailResponse,
    AgentSessionListResponse,
    AgentSessionMessageCreateRequest,
    AgentSessionSummaryResponse,
    AgentSessionUpdateRequest,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.models import (
    AGENT_RUN_RUNNING,
    AgentMessage,
    AgentRun,
    AgentSession,
)
from app.db.session import get_session
from app.mcp.runtime import McpNotReadyError, McpRuntime

router = APIRouter(prefix="/v1/agent/sessions", tags=["agent"])
runs_router = APIRouter(prefix="/v1/agent/runs", tags=["agent"])

RunStatusLiteral = Literal["running", "completed", "failed", "cancelled"]
MessageRoleLiteral = Literal["user", "assistant", "error"]


async def _runtime(request: Request) -> McpRuntime:
    try:
        return request.app.state.mcp.runtime
    except McpNotReadyError as exc:
        raise AppError(
            status_code=503,
            code="mcp_not_ready",
            title="Retrieval not ready",
            detail="The retrieval layer is not accepting requests yet.",
        ) from exc


def _run_manager(request: Request) -> AgentRunManager:
    manager = getattr(request.app.state, "agent_runs", None)
    if isinstance(manager, AgentRunManager):
        return manager
    runtime = request.app.state.mcp.runtime
    manager = AgentRunManager(runtime.session_factory)
    request.app.state.agent_runs = manager
    return manager


def run_summary_response(run: AgentRun | None) -> AgentRunSummaryResponse | None:
    if run is None:
        return None
    return AgentRunSummaryResponse(
        id=run.id,
        session_id=run.session_id,
        status=cast(RunStatusLiteral, run.status),
        last_seq=run.last_seq,
        error_message=run.error_message,
        started_at=run.started_at,
        completed_at=run.completed_at,
    )


def message_response(message: AgentMessage) -> AgentMessageResponse:
    return AgentMessageResponse(
        id=message.id,
        seq=message.seq,
        run_id=message.run_id,
        role=cast(MessageRoleLiteral, message.role),
        content=message.content,
        sources=list(message.sources or []),
        tool_calls=list(message.tool_calls or []),
        visuals=list(message.visuals or []),
        created_at=message.created_at,
    )


def session_summary_response(
    row: AgentSession,
    *,
    active_run: AgentRun | None = None,
) -> AgentSessionSummaryResponse:
    run_payload = run_summary_response(active_run)
    return AgentSessionSummaryResponse(
        id=row.id,
        title=row.title,
        summary=row.summary,
        has_active_run=active_run is not None and active_run.status == AGENT_RUN_RUNNING,
        active_run=run_payload,
        message_count=int(row.last_message_seq or 0),
        created_at=row.created_at,
        updated_at=row.updated_at,
        archived_at=row.archived_at,
    )


@router.get("", response_model=AgentSessionListResponse)
async def list_sessions(
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
    include_archived: bool = Query(default=False),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> AgentSessionListResponse:
    rows, active_runs, total = await list_agent_sessions(
        session,
        user_id=current_user.id,
        include_archived=include_archived,
        offset=offset,
        limit=limit,
    )
    items = [
        session_summary_response(
            row,
            active_run=active_runs.get(row.active_run_id)
            if row.active_run_id is not None
            else None,
        )
        for row in rows
    ]
    return AgentSessionListResponse(items=items, total=total, offset=offset, limit=limit)


@router.post("", response_model=AgentSessionSummaryResponse, status_code=status.HTTP_201_CREATED)
async def create_session(
    body: AgentSessionCreateRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AgentSessionSummaryResponse:
    row = await create_agent_session(session, user_id=current_user.id, title=body.title)
    return session_summary_response(row)


@router.get("/{session_id}", response_model=AgentSessionDetailResponse)
async def get_session_detail(
    session_id: UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AgentSessionDetailResponse:
    row, messages, active_run = await load_session_detail(
        session,
        session_id=session_id,
        user_id=current_user.id,
    )
    summary = session_summary_response(row, active_run=active_run)
    return AgentSessionDetailResponse(
        **summary.model_dump(),
        referenced_docs=list(row.referenced_docs or []),
        messages=[message_response(msg) for msg in messages],
    )


@router.patch("/{session_id}", response_model=AgentSessionSummaryResponse)
async def patch_session(
    session_id: UUID,
    body: AgentSessionUpdateRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AgentSessionSummaryResponse:
    row = await update_agent_session(
        session,
        session_id=session_id,
        user_id=current_user.id,
        title=body.title,
        archived=body.archived,
    )
    active_run = (
        await session.get(AgentRun, row.active_run_id) if row.active_run_id is not None else None
    )
    return session_summary_response(row, active_run=active_run)


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_id: UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await delete_agent_session(session, session_id=session_id, user_id=current_user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{session_id}/messages",
    response_model=AgentMessageStartResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def post_session_message(
    session_id: UUID,
    body: AgentSessionMessageCreateRequest,
    current_user: CurrentUser,
    runtime: Annotated[McpRuntime, Depends(_runtime)],
    manager: Annotated[AgentRunManager, Depends(_run_manager)],
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AgentMessageStartResponse:
    config = await load_agent_model_config(session)
    if config is None:
        raise AppError(
            status_code=409,
            code="agent_not_configured",
            title="Agent not configured",
            detail="An administrator has not configured the chat model for the harness yet.",
        )
    user_msg, run = await manager.start_run(
        session,
        session_id=session_id,
        current_user=current_user,
        message=body.message,
        runtime=runtime,
        settings=settings,
        config=config,
    )
    run_summary = run_summary_response(run)
    assert run_summary is not None
    return AgentMessageStartResponse(
        session_id=session_id,
        user_message=message_response(user_msg),
        run=run_summary,
    )


@runs_router.get("/{run_id}/events")
async def stream_run_events(
    run_id: UUID,
    current_user: CurrentUser,
    manager: Annotated[AgentRunManager, Depends(_run_manager)],
    session: Annotated[AsyncSession, Depends(get_session)],
    after_seq: int = Query(default=0, ge=0),
) -> StreamingResponse:
    run = await session.scalar(
        select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == current_user.id)
    )
    if run is None:
        raise AppError(
            status_code=404,
            code="agent_run_not_found",
            title="Run not found",
            detail="The requested agent run does not exist.",
        )
    # Release the pooled DB connection before entering the long-lived SSE stream.
    user_id = current_user.id
    await session.close()
    return StreamingResponse(
        manager.stream_events(run_id=run_id, user_id=user_id, after_seq=after_seq),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@runs_router.post("/{run_id}/cancel", response_model=AgentRunSummaryResponse)
async def cancel_agent_run(
    run_id: UUID,
    current_user: CurrentUser,
    manager: Annotated[AgentRunManager, Depends(_run_manager)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AgentRunSummaryResponse:
    run = await manager.cancel_run(session, run_id=run_id, user_id=current_user.id)
    summary = run_summary_response(run)
    assert summary is not None
    return summary
