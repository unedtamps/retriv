from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatProvider
from app.agents.context import (
    build_session_context_parts,
    maybe_compact_session_summary,
    merge_referenced_docs,
)
from app.agents.harness import run_agent
from app.agents.model_settings import AgentModelConfig, provider_for
from app.agents.sessions import (
    DEFAULT_SESSION_TITLE,
    append_session_message,
    derive_session_title,
    require_owned_session,
)
from app.agents.toolkit import AgentToolKit
from app.core.config import Settings
from app.core.errors import AppError
from app.db.models import (
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_ERROR,
    AGENT_MESSAGE_USER,
    AGENT_RUN_CANCELLED,
    AGENT_RUN_COMPLETED,
    AGENT_RUN_FAILED,
    AGENT_RUN_RUNNING,
    AgentMessage,
    AgentRun,
    AgentRunEvent,
    AgentSession,
    User,
)
from app.mcp.auth import McpPrincipal
from app.mcp.runtime import McpRuntime
from app.retrieval.scope import searchable_workspace_ids

logger = logging.getLogger(__name__)

_DELTA_FLUSH_CHARS = 120
_DELTA_FLUSH_SECONDS = 0.15
_DELTA_DB_FLUSH_SECONDS = 1.5
_POLL_INTERVAL_SECONDS = 0.25
_EVENT_RETENTION_HOURS = 24
_RETENTION_SWEEP_INTERVAL_SECONDS = 900.0
_MAX_CACHED_STREAMS = 64


@dataclass
class _RunStreamBuffer:
    """Per-run in-memory SSE event buffer so live viewers stream with zero DB polling."""

    user_id: UUID
    events: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    closed: bool = False
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)


class AgentRunManager:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        provider_factory: Callable[[AgentModelConfig, str], ChatProvider] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._provider_factory = provider_factory
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._streams: dict[UUID, _RunStreamBuffer] = {}
        self._last_retention_sweep = 0.0

    def _stream_for(self, run_id: UUID, user_id: UUID) -> _RunStreamBuffer:
        buf = self._streams.get(run_id)
        if buf is None:
            if len(self._streams) >= _MAX_CACHED_STREAMS:
                for old_id, old_buf in list(self._streams.items()):
                    if old_buf.closed:
                        self._streams.pop(old_id, None)
                        if len(self._streams) < _MAX_CACHED_STREAMS:
                            break
            buf = _RunStreamBuffer(user_id=user_id)
            self._streams[run_id] = buf
        return buf

    async def _push_live_event(
        self,
        run_id: UUID,
        seq: int,
        payload: dict[str, Any],
        *,
        close: bool = False,
    ) -> None:
        buf = self._streams.get(run_id)
        if buf is None:
            return
        async with buf.cond:
            buf.events.append((seq, {**payload, "seq": seq}))
            if close:
                buf.closed = True
            buf.cond.notify_all()

    async def _close_live_stream(self, run_id: UUID) -> None:
        buf = self._streams.get(run_id)
        if buf is None:
            return
        async with buf.cond:
            buf.closed = True
            buf.cond.notify_all()

    async def start_run(
        self,
        db: AsyncSession,
        *,
        session_id: UUID,
        current_user: User,
        message: str,
        runtime: McpRuntime,
        settings: Settings,
        config: AgentModelConfig,
    ) -> tuple[AgentMessage, AgentRun]:
        """Persist the user message, create an ``AgentRun``, and launch it in the background."""
        workspace_ids = await searchable_workspace_ids(db, current_user.id)
        if not workspace_ids:
            raise AppError(
                status_code=403,
                code="no_searchable_workspaces",
                title="No searchable workspaces",
                detail="The caller is not a member of any workspace the agent could search.",
            )

        agent_session = await require_owned_session(
            db,
            session_id=session_id,
            user_id=current_user.id,
            for_update=True,
        )
        if agent_session.active_run_id is not None:
            existing_run = await db.get(AgentRun, agent_session.active_run_id)
            if existing_run is not None and existing_run.status == AGENT_RUN_RUNNING:
                raise AppError(
                    status_code=409,
                    code="agent_run_in_progress",
                    title="Run already in progress",
                    detail="Wait for the active response to finish or cancel it first.",
                )

        if (
            int(agent_session.last_message_seq or 0) == 0
            and agent_session.title == DEFAULT_SESSION_TITLE
        ):
            agent_session.title = derive_session_title(message)

        user_msg = await append_session_message(
            db,
            agent_session=agent_session,
            role=AGENT_MESSAGE_USER,
            content=message,
            commit=False,
        )

        latest_run = await db.scalar(
            select(AgentRun)
            .where(AgentRun.session_id == agent_session.id)
            .order_by(AgentRun.started_at.desc(), AgentRun.id.desc())
            .limit(1)
        )
        prior_resume = (
            latest_run.resume_context
            if latest_run is not None and latest_run.status == AGENT_RUN_FAILED
            else None
        )

        now = datetime.now(UTC)
        run = AgentRun(
            session_id=agent_session.id,
            user_id=current_user.id,
            status=AGENT_RUN_RUNNING,
            user_message_id=user_msg.id,
            last_seq=0,
            started_at=now,
        )
        db.add(run)
        await db.flush()
        user_msg.run_id = run.id
        agent_session.active_run_id = run.id
        agent_session.updated_at = now
        await db.commit()

        self._stream_for(run.id, current_user.id)
        task = asyncio.create_task(
            self._execute_run(
                run_id=run.id,
                session_id=agent_session.id,
                user=current_user,
                workspace_ids=workspace_ids,
                session_snapshot=agent_session,
                user_message_id=user_msg.id,
                message=message,
                resume_context=prior_resume,
                runtime=runtime,
                settings=settings,
                config=config,
            ),
            name=f"agent-run-{run.id}",
        )
        self._tasks[run.id] = task
        run_id_key = run.id

        def _cleanup(_t: asyncio.Task[None]) -> None:
            self._tasks.pop(run_id_key, None)

        task.add_done_callback(_cleanup)
        return user_msg, run

    async def _persist_events(
        self,
        run_id: UUID,
        rows: list[tuple[int, str, dict[str, Any]]],
    ) -> None:
        if not rows:
            return
        last_seq = rows[-1][0]
        async with self._session_factory() as db:
            db.add_all(
                [
                    AgentRunEvent(
                        run_id=run_id,
                        seq=seq,
                        event_type=event_type,
                        payload={**payload, "seq": seq},
                    )
                    for seq, event_type, payload in rows
                ]
            )
            await db.execute(
                update(AgentRun).where(AgentRun.id == run_id).values(last_seq=last_seq)
            )
            await db.commit()

    async def _execute_run(
        self,
        *,
        run_id: UUID,
        session_id: UUID,
        user: User,
        workspace_ids: list[UUID],
        session_snapshot: AgentSession,
        user_message_id: UUID,
        message: str,
        resume_context: str | None,
        runtime: McpRuntime,
        settings: Settings,
        config: AgentModelConfig,
    ) -> None:
        seq = 0
        delta_buf: list[str] = []
        delta_started = 0.0
        pending_db_events: list[tuple[int, str, dict[str, Any]]] = []
        last_db_flush = time.monotonic()
        tool_calls: list[dict[str, Any]] = []

        async def flush_deltas(*, persist_now: bool = False) -> None:
            nonlocal seq, delta_buf, delta_started, last_db_flush
            if delta_buf:
                combined = "".join(delta_buf)
                delta_buf = []
                delta_started = 0.0
                seq += 1
                payload = {"type": "message_delta", "content": combined}
                await self._push_live_event(run_id, seq, payload)
                pending_db_events.append((seq, "message_delta", payload))
            if pending_db_events and (
                persist_now or (time.monotonic() - last_db_flush) >= _DELTA_DB_FLUSH_SECONDS
            ):
                to_write = pending_db_events[:]
                pending_db_events.clear()
                last_db_flush = time.monotonic()
                await self._persist_events(run_id, to_write)

        provider: ChatProvider | None = None
        try:
            provider = (
                self._provider_factory(config, str(session_id))
                if self._provider_factory is not None
                else provider_for(config, str(session_id))
            )
            async with self._session_factory() as db:
                min_seq = max(0, int(session_snapshot.summary_through_seq or 0))
                messages = list(
                    (
                        await db.scalars(
                            select(AgentMessage)
                            .where(
                                AgentMessage.session_id == session_id,
                                AgentMessage.seq > min_seq,
                            )
                            .order_by(AgentMessage.seq.asc())
                        )
                    ).all()
                )
                ctx = build_session_context_parts(
                    session_snapshot,
                    messages,
                    exclude_message_id=user_message_id,
                )

            kit = AgentToolKit(
                runtime,
                McpPrincipal(user=user, workspace_ids=workspace_ids),
            )

            completed = False
            async for event in run_agent(
                provider=provider,
                kit=kit,
                history=ctx.history,
                message=message,
                max_turns=settings.agent_max_turns,
                resume_context=resume_context,
                session_summary=ctx.summary_prompt,
                turn_context=ctx.turn_context,
            ):
                event_type = str(event.get("type") or "")
                if event_type == "message_delta":
                    chunk = str(event.get("content") or "")
                    if not chunk:
                        continue
                    if not delta_buf:
                        delta_started = time.monotonic()
                    delta_buf.append(chunk)
                    total_len = sum(len(part) for part in delta_buf)
                    if (
                        total_len >= _DELTA_FLUSH_CHARS
                        or (time.monotonic() - delta_started) >= _DELTA_FLUSH_SECONDS
                    ):
                        await flush_deltas()
                    continue

                await flush_deltas()

                if event_type == "tool_call":
                    tool_calls.append(
                        {
                            "name": event.get("name") or "tool",
                            "arguments": event.get("arguments") or {},
                            "preview": "",
                            "truncated": False,
                        }
                    )
                elif event_type == "tool_result" and tool_calls:
                    tool_calls[-1]["preview"] = str(event.get("preview") or "")
                    tool_calls[-1]["truncated"] = bool(event.get("truncated", False))

                if event_type == "final":
                    completed = True
                    usage = event.get("usage")
                    if isinstance(usage, dict):
                        logger.info(
                            "Agent run usage",
                            extra={"run_id": str(run_id), "session_id": str(session_id), **usage},
                        )
                    content = str(event.get("content") or "")
                    sources = list(event.get("sources") or [])
                    visuals = list(event.get("visuals") or [])
                    seq += 1
                    assistant_msg_id = uuid4()
                    final_payload = {
                        **event,
                        "seq": seq,
                        "message_id": str(assistant_msg_id),
                    }
                    batched_events = pending_db_events[:]
                    pending_db_events.clear()
                    async with self._session_factory() as db:
                        agent_session = await db.get(AgentSession, session_id)
                        run = await db.get(AgentRun, run_id)
                        if agent_session is not None and run is not None:
                            now = datetime.now(UTC)
                            next_msg_seq = int(agent_session.last_message_seq or 0) + 1
                            db.add(
                                AgentMessage(
                                    id=assistant_msg_id,
                                    session_id=agent_session.id,
                                    seq=next_msg_seq,
                                    run_id=run_id,
                                    role=AGENT_MESSAGE_ASSISTANT,
                                    content=content,
                                    sources=sources,
                                    tool_calls=list(tool_calls),
                                    visuals=visuals,
                                    created_at=now,
                                )
                            )
                            agent_session.last_message_seq = next_msg_seq
                            agent_session.updated_at = now
                            agent_session.referenced_docs = merge_referenced_docs(
                                agent_session.referenced_docs or [], sources
                            )
                            run.status = AGENT_RUN_COMPLETED
                            run.assistant_message_id = assistant_msg_id
                            run.last_seq = seq
                            run.completed_at = now
                            if agent_session.active_run_id == run_id:
                                agent_session.active_run_id = None
                            if batched_events:
                                db.add_all(
                                    [
                                        AgentRunEvent(
                                            run_id=run_id,
                                            seq=ev_seq,
                                            event_type=ev_type,
                                            payload={**ev_payload, "seq": ev_seq},
                                        )
                                        for ev_seq, ev_type, ev_payload in batched_events
                                    ]
                                )
                            db.add(
                                AgentRunEvent(
                                    run_id=run_id,
                                    seq=seq,
                                    event_type="final",
                                    payload=final_payload,
                                )
                            )
                            await db.commit()
                    await self._push_live_event(run_id, seq, final_payload, close=True)
                    await self._post_run_maintenance(session_id=session_id, config=config)
                    return

                if event_type == "error":
                    completed = True
                    err_text = str(event.get("message") or "The agent run failed.")
                    next_resume = (
                        str(event["resume_context"])
                        if isinstance(event.get("resume_context"), str)
                        else None
                    )
                    if pending_db_events:
                        to_write = pending_db_events[:]
                        pending_db_events.clear()
                        await self._persist_events(run_id, to_write)
                    seq += 1
                    await self._finalize_failure(
                        run_id=run_id,
                        session_id=session_id,
                        seq=seq,
                        error_message=err_text,
                        resume_context=next_resume,
                        event_payload=event,
                    )
                    return

                seq += 1
                await self._push_live_event(run_id, seq, event)
                pending_db_events.append((seq, event_type or "event", event))
                await flush_deltas(persist_now=True)

            if not completed:
                await flush_deltas(persist_now=True)
                seq += 1
                await self._finalize_failure(
                    run_id=run_id,
                    session_id=session_id,
                    seq=seq,
                    error_message="The agent run ended without a final response.",
                    resume_context=None,
                    event_payload={
                        "type": "error",
                        "message": "The agent run ended without a final response.",
                        "retryable": True,
                    },
                )
        except asyncio.CancelledError:
            if pending_db_events:
                with suppress(Exception):
                    await self._persist_events(run_id, pending_db_events[:])
                pending_db_events.clear()
            await self._finalize_cancelled(run_id=run_id, session_id=session_id, seq=seq + 1)
            raise
        except Exception:
            logger.exception(
                "Unhandled error in background agent run",
                extra={"run_id": str(run_id)},
            )
            await self._finalize_failure(
                run_id=run_id,
                session_id=session_id,
                seq=seq + 1,
                error_message="An unexpected error occurred while running the agent.",
                resume_context=None,
                event_payload={
                    "type": "error",
                    "message": "An unexpected error occurred while running the agent.",
                    "retryable": True,
                },
            )
        finally:
            if provider is not None:
                await provider.aclose()
            await self._close_live_stream(run_id)

    async def _finalize_failure(
        self,
        *,
        run_id: UUID,
        session_id: UUID,
        seq: int,
        error_message: str,
        resume_context: str | None,
        event_payload: dict[str, Any],
    ) -> None:
        payload_with_seq = {**event_payload, "seq": seq}
        async with self._session_factory() as db:
            agent_session = await db.get(AgentSession, session_id)
            run = await db.get(AgentRun, run_id)
            if run is not None and run.status == AGENT_RUN_RUNNING:
                err_msg_id: UUID | None = None
                if agent_session is not None:
                    err_msg = await append_session_message(
                        db,
                        agent_session=agent_session,
                        role=AGENT_MESSAGE_ERROR,
                        content=error_message,
                        run_id=run_id,
                        commit=False,
                    )
                    err_msg_id = err_msg.id
                    if agent_session.active_run_id == run_id:
                        agent_session.active_run_id = None
                now = datetime.now(UTC)
                run.status = AGENT_RUN_FAILED
                run.assistant_message_id = err_msg_id
                run.error_message = error_message
                run.resume_context = resume_context
                run.last_seq = seq
                run.completed_at = now
                db.add(
                    AgentRunEvent(
                        run_id=run_id,
                        seq=seq,
                        event_type="error",
                        payload=payload_with_seq,
                    )
                )
                await db.commit()
        await self._push_live_event(run_id, seq, payload_with_seq, close=True)

    async def _finalize_cancelled(
        self,
        *,
        run_id: UUID,
        session_id: UUID,
        seq: int,
    ) -> None:
        cancel_payload = {"type": "cancelled", "seq": seq}
        async with self._session_factory() as db:
            agent_session = await db.get(AgentSession, session_id)
            run = await db.get(AgentRun, run_id)
            if run is not None and run.status == AGENT_RUN_RUNNING:
                now = datetime.now(UTC)
                run.status = AGENT_RUN_CANCELLED
                run.completed_at = now
                run.last_seq = seq
                if agent_session is not None and agent_session.active_run_id == run_id:
                    agent_session.active_run_id = None
                db.add(
                    AgentRunEvent(
                        run_id=run_id,
                        seq=seq,
                        event_type="cancelled",
                        payload=cancel_payload,
                    )
                )
                await db.commit()
        await self._push_live_event(run_id, seq, cancel_payload, close=True)

    async def _post_run_maintenance(self, *, session_id: UUID, config: AgentModelConfig) -> None:
        with suppress(Exception):
            await maybe_compact_session_summary(
                self._session_factory,
                session_id=session_id,
                config=config,
                provider_factory=self._provider_factory,
            )
        now_mono = time.monotonic()
        if (now_mono - self._last_retention_sweep) >= _RETENTION_SWEEP_INTERVAL_SECONDS:
            self._last_retention_sweep = now_mono
            with suppress(Exception):
                cutoff = datetime.now(UTC) - timedelta(hours=_EVENT_RETENTION_HOURS)
                async with self._session_factory() as db:
                    await db.execute(delete(AgentRunEvent).where(AgentRunEvent.created_at < cutoff))
                    await db.commit()

    async def cancel_run(
        self,
        db: AsyncSession,
        *,
        run_id: UUID,
        user_id: UUID,
    ) -> AgentRun:
        run = await db.scalar(
            select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id)
        )
        if run is None:
            raise AppError(
                status_code=404,
                code="agent_run_not_found",
                title="Run not found",
                detail="The requested agent run does not exist.",
            )
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await db.refresh(run)
            return run

        if run.status == AGENT_RUN_RUNNING:
            await self._finalize_cancelled(
                run_id=run.id,
                session_id=run.session_id,
                seq=int(run.last_seq or 0) + 1,
            )
            await db.refresh(run)
        return run

    async def stream_events(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        after_seq: int = 0,
    ) -> AsyncIterator[bytes]:
        """Replay missed events (``seq > after_seq``) and tail live events until terminal."""
        cursor = max(0, after_seq)

        # Fast path: stream directly from the in-memory per-run buffer (0 DB queries).
        buf = self._streams.get(run_id)
        if buf is not None:
            if buf.user_id != user_id:
                return
            read_idx = 0
            while True:
                batch: list[tuple[int, dict[str, Any]]] = []
                async with buf.cond:
                    while read_idx < len(buf.events):
                        ev_seq, ev_payload = buf.events[read_idx]
                        read_idx += 1
                        if ev_seq > cursor:
                            batch.append((ev_seq, ev_payload))
                    done = buf.closed and read_idx >= len(buf.events)
                    if not batch and not done:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(buf.cond.wait(), timeout=_POLL_INTERVAL_SECONDS)
                        continue
                for ev_seq, ev_payload in batch:
                    cursor = ev_seq
                    yield f"id: {ev_seq}\ndata: {json.dumps(ev_payload)}\n\n".encode()
                if done:
                    return

        # Fallback path: replay persisted events from DB (e.g. post-restart reconnect).
        while True:
            async with self._session_factory() as db:
                run = await db.scalar(
                    select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id)
                )
                if run is None:
                    return
                events = list(
                    (
                        await db.scalars(
                            select(AgentRunEvent)
                            .where(
                                AgentRunEvent.run_id == run_id,
                                AgentRunEvent.seq > cursor,
                            )
                            .order_by(AgentRunEvent.seq.asc())
                        )
                    ).all()
                )
                still_running = run.status == AGENT_RUN_RUNNING or cursor < int(run.last_seq or 0)

            for ev in events:
                cursor = ev.seq
                yield f"id: {ev.seq}\ndata: {json.dumps(ev.payload)}\n\n".encode()

            if not still_running:
                return

            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    async def reconcile_orphaned_runs(self) -> int:
        """Fail any runs still marked ``running`` without a live task (e.g. after a restart)."""
        async with self._session_factory() as db:
            orphans = list(
                (
                    await db.scalars(select(AgentRun).where(AgentRun.status == AGENT_RUN_RUNNING))
                ).all()
            )
        reconciled = 0
        for run in orphans:
            if run.id in self._tasks and not self._tasks[run.id].done():
                continue
            await self._finalize_failure(
                run_id=run.id,
                session_id=run.session_id,
                seq=int(run.last_seq or 0) + 1,
                error_message="The server restarted before this run completed.",
                resume_context=None,
                event_payload={
                    "type": "error",
                    "message": "The server restarted before this run completed.",
                    "retryable": True,
                },
            )
            reconciled += 1
        return reconciled

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._streams.clear()
