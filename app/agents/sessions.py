"""Persistence helpers for server-side agent sessions and messages."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.models import (
    AGENT_MESSAGE_ROLES,
    AgentMessage,
    AgentRun,
    AgentSession,
)

DEFAULT_SESSION_TITLE = "New conversation"
_MAX_TITLE_CHARS = 80


def derive_session_title(message: str) -> str:
    """Turn the first line of a user message into a concise session title."""
    first_line = message.strip().splitlines()[0].strip() if message.strip() else ""
    if not first_line:
        return DEFAULT_SESSION_TITLE
    return first_line[:_MAX_TITLE_CHARS]


async def create_agent_session(
    session: AsyncSession,
    *,
    user_id: UUID,
    title: str | None = None,
    commit: bool = True,
) -> AgentSession:
    cleaned_title = (title or "").strip()[:255] or DEFAULT_SESSION_TITLE
    now = datetime.now(UTC)
    row = AgentSession(
        user_id=user_id,
        title=cleaned_title,
        referenced_docs=[],
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    if commit:
        await session.commit()
        await session.refresh(row)
    else:
        await session.flush()
    return row


async def list_agent_sessions(
    session: AsyncSession,
    *,
    user_id: UUID,
    include_archived: bool = False,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[AgentSession], dict[UUID, AgentRun], int]:
    filters = [AgentSession.user_id == user_id]
    if not include_archived:
        filters.append(AgentSession.archived_at.is_(None))

    total = int(
        await session.scalar(select(func.count()).select_from(AgentSession).where(*filters)) or 0
    )
    rows = list(
        (
            await session.scalars(
                select(AgentSession)
                .where(*filters)
                .order_by(AgentSession.updated_at.desc(), AgentSession.created_at.desc())
                .offset(offset)
                .limit(limit)
            )
        ).all()
    )
    active_run_ids = [row.active_run_id for row in rows if row.active_run_id is not None]
    active_runs: dict[UUID, AgentRun] = {}
    if active_run_ids:
        run_rows = (
            await session.scalars(select(AgentRun).where(AgentRun.id.in_(active_run_ids)))
        ).all()
        active_runs = {run.id: run for run in run_rows}
    return rows, active_runs, total


async def require_owned_session(
    session: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    for_update: bool = False,
) -> AgentSession:
    stmt = select(AgentSession).where(
        AgentSession.id == session_id,
        AgentSession.user_id == user_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = await session.scalar(stmt)
    if row is None:
        raise AppError(
            status_code=404,
            code="agent_session_not_found",
            title="Session not found",
            detail="The requested conversation session does not exist.",
        )
    return row


async def load_session_detail(
    session: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
) -> tuple[AgentSession, list[AgentMessage], AgentRun | None]:
    row = await require_owned_session(session, session_id=session_id, user_id=user_id)
    messages = list(
        (
            await session.scalars(
                select(AgentMessage)
                .where(AgentMessage.session_id == row.id)
                .order_by(AgentMessage.seq.asc())
            )
        ).all()
    )
    active_run: AgentRun | None = None
    if row.active_run_id is not None:
        active_run = await session.get(AgentRun, row.active_run_id)
    return row, messages, active_run


async def update_agent_session(
    session: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    title: str | None = None,
    archived: bool | None = None,
    commit: bool = True,
) -> AgentSession:
    row = await require_owned_session(session, session_id=session_id, user_id=user_id)
    now = datetime.now(UTC)
    if title is not None:
        cleaned = title.strip()[:255]
        if not cleaned:
            raise AppError(
                status_code=422,
                code="invalid_session_title",
                title="Invalid session title",
                detail="Session title cannot be blank.",
            )
        row.title = cleaned
    if archived is not None:
        row.archived_at = now if archived else None
    row.updated_at = now
    if commit:
        await session.commit()
        await session.refresh(row)
    else:
        await session.flush()
    return row


async def delete_agent_session(
    session: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    commit: bool = True,
) -> None:
    row = await require_owned_session(session, session_id=session_id, user_id=user_id)
    await session.delete(row)
    if commit:
        await session.commit()
    else:
        await session.flush()


async def append_session_message(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    role: str,
    content: str,
    run_id: UUID | None = None,
    sources: list[dict[str, Any]] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    visuals: list[dict[str, Any]] | None = None,
    commit: bool = True,
) -> AgentMessage:
    if role not in AGENT_MESSAGE_ROLES:
        raise ValueError(f"Unsupported agent message role: {role!r}")
    next_seq = int(agent_session.last_message_seq or 0) + 1
    now = datetime.now(UTC)
    msg = AgentMessage(
        session_id=agent_session.id,
        seq=next_seq,
        run_id=run_id,
        role=role,
        content=content,
        sources=list(sources) if sources else [],
        tool_calls=list(tool_calls) if tool_calls else [],
        visuals=list(visuals) if visuals else [],
        created_at=now,
    )
    agent_session.last_message_seq = next_seq
    agent_session.updated_at = now
    session.add(msg)
    if commit:
        await session.commit()
        await session.refresh(msg)
    else:
        await session.flush()
    return msg
