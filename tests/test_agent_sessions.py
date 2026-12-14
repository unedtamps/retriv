from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatTurn, ToolCall
from app.agents.context import (
    build_session_context,
    maybe_compact_session_summary,
    merge_referenced_docs,
)
from app.agents.model_settings import AgentModelConfig
from app.agents.runner import AgentRunManager
from app.agents.sessions import append_session_message
from app.core.config import Settings
from app.db.models import (
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_USER,
    AGENT_RUN_CANCELLED,
    AGENT_RUN_COMPLETED,
    AGENT_RUN_FAILED,
    AGENT_RUN_RUNNING,
    AgentMessage,
    AgentRun,
    AgentRunEvent,
    AgentSession,
)
from tests.conftest import InMemoryObjectStorage, SeededEntities
from tests.helpers import login_headers, make_mcp_runtime, seed_model_config
from tests.test_agent import FakeChatProvider, FakeRetriever, seed_retrieval_result

OWNER_PASSWORD = "correct-horse-battery-staple"
OUTSIDER_PASSWORD = "another-correct-password"

# Kept as aliases: tests/test_visuals.py imports these names from this module.
_login = login_headers
_seed_model_config = seed_model_config


def _parse_sse(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


async def _create_session(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    title: str | None = None,
) -> str:
    response = await client.post(
        "/v1/agent/sessions",
        headers=headers,
        json={"title": title} if title else {},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_agent_sessions_crud_lifecycle_and_isolation(
    client: httpx.AsyncClient,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner_headers = await login_headers(client, entities.user.username, OWNER_PASSWORD)
    other_headers = await login_headers(client, entities.second_user.username, OUTSIDER_PASSWORD)

    created = await client.post(
        "/v1/agent/sessions",
        headers=owner_headers,
        json={"title": "Q4 Financial Review"},
    )
    assert created.status_code == 201, created.text
    session_data = created.json()
    session_id = UUID(session_data["id"])
    assert session_data["title"] == "Q4 Financial Review"
    assert session_data["message_count"] == 0
    assert session_data["has_active_run"] is False

    async with db_session_factory() as db:
        row = await db.get(AgentSession, session_id)
        assert row is not None
        user_msg = await append_session_message(
            db,
            agent_session=row,
            role=AGENT_MESSAGE_USER,
            content="Compare 2024 and 2025 revenue.",
            commit=False,
        )
        run = AgentRun(
            session_id=row.id,
            user_id=row.user_id,
            status=AGENT_RUN_RUNNING,
            user_message_id=user_msg.id,
            last_seq=1,
        )
        db.add(run)
        await db.flush()
        row.active_run_id = run.id
        db.add(
            AgentRunEvent(
                run_id=run.id,
                seq=1,
                event_type="turn_start",
                payload={"type": "turn_start", "turns_allowed": 50},
            )
        )
        await append_session_message(
            db,
            agent_session=row,
            role=AGENT_MESSAGE_ASSISTANT,
            content="Revenue increased 12% [1].",
            run_id=run.id,
            sources=[{"index": 1, "filename": "10-K.pdf"}],
            tool_calls=[{"name": "search_context", "arguments": {"query": "revenue"}}],
            commit=True,
        )

    listed = await client.get("/v1/agent/sessions", headers=owner_headers)
    assert listed.status_code == 200
    list_body = listed.json()
    assert list_body["total"] == 1
    assert list_body["items"][0]["id"] == str(session_id)
    assert list_body["items"][0]["has_active_run"] is True
    assert list_body["items"][0]["message_count"] == 2

    detail = await client.get(f"/v1/agent/sessions/{session_id}", headers=owner_headers)
    assert detail.status_code == 200
    detail_body = detail.json()
    assert len(detail_body["messages"]) == 2
    assert [m["seq"] for m in detail_body["messages"]] == [1, 2]
    assert detail_body["messages"][1]["sources"][0]["filename"] == "10-K.pdf"
    assert detail_body["active_run"]["status"] == AGENT_RUN_RUNNING

    assert (await client.get("/v1/agent/sessions", headers=other_headers)).json()["total"] == 0
    assert (
        await client.get(f"/v1/agent/sessions/{session_id}", headers=other_headers)
    ).status_code == 404
    assert (
        await client.patch(
            f"/v1/agent/sessions/{session_id}",
            headers=other_headers,
            json={"title": "Hijacked"},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/v1/agent/sessions/{session_id}", headers=other_headers)
    ).status_code == 404

    assert (
        await client.patch(
            f"/v1/agent/sessions/{session_id}",
            headers=owner_headers,
            json={"title": "   "},
        )
    ).status_code == 422

    renamed = await client.patch(
        f"/v1/agent/sessions/{session_id}",
        headers=owner_headers,
        json={"title": "FY2025 Revenue Analysis"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "FY2025 Revenue Analysis"

    archived = await client.patch(
        f"/v1/agent/sessions/{session_id}",
        headers=owner_headers,
        json={"archived": True},
    )
    assert archived.status_code == 200
    assert archived.json()["archived_at"] is not None
    assert (await client.get("/v1/agent/sessions", headers=owner_headers)).json()["total"] == 0
    assert (
        await client.get("/v1/agent/sessions?include_archived=true", headers=owner_headers)
    ).json()["total"] == 1

    deleted = await client.delete(f"/v1/agent/sessions/{session_id}", headers=owner_headers)
    assert deleted.status_code == 204
    assert (
        await client.get(f"/v1/agent/sessions/{session_id}", headers=owner_headers)
    ).status_code == 404

    async with db_session_factory() as db:
        assert (
            await db.scalars(select(AgentMessage).where(AgentMessage.session_id == session_id))
        ).all() == []
        assert (
            await db.scalars(select(AgentRun).where(AgentRun.session_id == session_id))
        ).all() == []
        assert (await db.scalars(select(AgentRunEvent))).all() == []


async def test_background_run_streams_persists_and_supports_after_seq_resume(
    client: httpx.AsyncClient,
    app: Any,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    await seed_model_config(db_session_factory)
    retriever = FakeRetriever()
    await seed_retrieval_result(retriever, entities.finance.id)
    app.state.mcp.set(make_mcp_runtime(settings, db_session_factory, retriever=retriever))
    fake_provider = FakeChatProvider(
        [
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(id="call-1", name="search_context", arguments={"query": "revenue"})
                ],
            ),
            ChatTurn(content="Revenue grew 10% year over year [1].", tool_calls=[]),
        ]
    )
    manager = AgentRunManager(
        db_session_factory,
        provider_factory=lambda _cfg, _sid: fake_provider,
    )
    app.state.agent_runs = manager

    owner_headers = await login_headers(client, entities.user.username, OWNER_PASSWORD)
    other_headers = await login_headers(client, entities.second_user.username, OUTSIDER_PASSWORD)
    session_id = await _create_session(client, owner_headers)

    started = await client.post(
        f"/v1/agent/sessions/{session_id}/messages",
        headers=owner_headers,
        json={"message": "How did revenue change?"},
    )
    assert started.status_code == 202, started.text
    run_id = started.json()["run"]["id"]

    stream_resp = await client.get(f"/v1/agent/runs/{run_id}/events", headers=owner_headers)
    assert stream_resp.status_code == 200
    events = _parse_sse(stream_resp.text)
    event_types = [e["type"] for e in events]
    assert "turn_start" in event_types
    assert "tool_call" in event_types
    assert "tool_result" in event_types
    assert event_types[-1] == "final"
    final_event = events[-1]
    assert final_event["content"] == "Revenue grew 10% year over year [1]."
    assert len(final_event["sources"]) == 1

    resumed = await client.get(f"/v1/agent/runs/{run_id}/events?after_seq=2", headers=owner_headers)
    assert resumed.status_code == 200
    resumed_events = _parse_sse(resumed.text)
    assert all(e["seq"] > 2 for e in resumed_events)
    assert resumed_events[-1]["type"] == "final"

    assert (
        await client.get(f"/v1/agent/runs/{run_id}/events", headers=other_headers)
    ).status_code == 404
    assert (
        await client.post(f"/v1/agent/runs/{run_id}/cancel", headers=other_headers)
    ).status_code == 404

    detail = await client.get(f"/v1/agent/sessions/{session_id}", headers=owner_headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["title"] == "How did revenue change?"
    assert body["has_active_run"] is False
    assert len(body["messages"]) == 2
    assert body["messages"][1]["role"] == AGENT_MESSAGE_ASSISTANT
    assert body["messages"][1]["content"] == "Revenue grew 10% year over year [1]."
    assert len(body["messages"][1]["tool_calls"]) == 1
    assert len(body["referenced_docs"]) == 1

    async with db_session_factory() as db:
        run_row = await db.get(AgentRun, UUID(run_id))
        assert run_row is not None
        assert run_row.status == AGENT_RUN_COMPLETED
    await manager.aclose()


async def test_background_run_cancel_and_concurrent_conflict(
    client: httpx.AsyncClient,
    app: Any,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    await seed_model_config(db_session_factory)
    gate = asyncio.Event()

    class BlockingProvider:
        async def complete(self, *, messages: Any, tools: Any, **kwargs: Any) -> ChatTurn:
            del messages, tools, kwargs
            await gate.wait()
            return ChatTurn(content="Never reached", tool_calls=[])

        async def aclose(self) -> None:
            return None

    app.state.mcp.set(make_mcp_runtime(settings, db_session_factory, retriever=FakeRetriever()))
    manager = AgentRunManager(
        db_session_factory,
        provider_factory=lambda _cfg, _sid: BlockingProvider(),
    )
    app.state.agent_runs = manager

    owner_headers = await login_headers(client, entities.user.username, OWNER_PASSWORD)
    session_id = await _create_session(client, owner_headers)

    first = await client.post(
        f"/v1/agent/sessions/{session_id}/messages",
        headers=owner_headers,
        json={"message": "Long analysis"},
    )
    assert first.status_code == 202
    run_id = first.json()["run"]["id"]

    second = await client.post(
        f"/v1/agent/sessions/{session_id}/messages",
        headers=owner_headers,
        json={"message": "Another question"},
    )
    assert second.status_code == 409
    assert second.json()["code"] == "agent_run_in_progress"

    cancelled = await client.post(
        f"/v1/agent/runs/{run_id}/cancel",
        headers=owner_headers,
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == AGENT_RUN_CANCELLED

    detail = await client.get(f"/v1/agent/sessions/{session_id}", headers=owner_headers)
    assert detail.json()["has_active_run"] is False
    await manager.aclose()


async def test_context_builder_and_rolling_summary_compaction(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as db:
        row = AgentSession(
            user_id=entities.user.id,
            title="Long research",
            referenced_docs=merge_referenced_docs(
                [],
                [
                    {
                        "document_id": "doc-1",
                        "workspace_id": "ws-1",
                        "filename": "DDIA_2026.pdf",
                    }
                ],
            ),
        )
        db.add(row)
        await db.flush()
        for i in range(1, 25):
            await append_session_message(
                db,
                agent_session=row,
                role=AGENT_MESSAGE_USER if i % 2 == 1 else AGENT_MESSAGE_ASSISTANT,
                content=f"Turn {i}: " + ("detailed analysis " * 25),
                commit=False,
            )
        await db.commit()
        session_id = row.id

    compaction_provider = FakeChatProvider(
        [ChatTurn(content="- Discussed DDIA 2026 simplicity section.", tool_calls=[])]
    )
    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=AgentModelConfig(
            provider="custom",
            base_url="https://models.example/v1",
            api_key="test-key",
            model="test-model",
        ),
        provider_factory=lambda _cfg, _sid: compaction_provider,
    )
    assert compacted is True

    async with db_session_factory() as db:
        refreshed = await db.get(AgentSession, session_id)
        assert refreshed is not None
        assert refreshed.summary == "- Discussed DDIA 2026 simplicity section."
        assert refreshed.summary_through_seq == 16
        messages = list(
            (
                await db.scalars(
                    select(AgentMessage)
                    .where(AgentMessage.session_id == session_id)
                    .order_by(AgentMessage.seq.asc())
                )
            ).all()
        )
        history, preamble = build_session_context(refreshed, messages, token_budget=600)
        assert len(history) >= 8
        assert preamble is not None
        assert "DDIA 2026 simplicity" in preamble
        assert "DDIA_2026.pdf" in preamble


# --- agent-domain regressions folded from tests/test_bughunt_regressions.py ---


async def test_non_ascii_agent_session_id_is_rejected_with_422(
    app: Any,
    client: httpx.AsyncClient,
    settings: Settings,
    auth_headers: dict[str, str],
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
) -> None:
    app.state.mcp.set(
        make_mcp_runtime(
            settings, db_session_factory, storage=object_storage, artifact_storage=object_storage
        )
    )
    response = await client.post(
        "/v1/agent/chat",
        headers=auth_headers,
        json={"message": "hello", "session_id": "ses-日本語-invalid"},
    )
    assert response.status_code == 422


def _model_config() -> AgentModelConfig:
    return AgentModelConfig(
        provider="custom",
        base_url="https://models.example/v1",
        api_key="test-key",
        model="test-model",
    )


async def test_runner_provider_build_failure_finalizes_run_and_clears_active_run(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
) -> None:
    await seed_model_config(db_session_factory)
    async with db_session_factory() as db:
        session_row = AgentSession(user_id=entities.user.id, title="Broken provider test")
        db.add(session_row)
        await db.commit()
        session_id = session_row.id

    def exploding_factory(_config: AgentModelConfig, _sid: str) -> Any:
        raise UnicodeEncodeError("ascii", "k", 0, 1, "non-ascii header")

    manager = AgentRunManager(db_session_factory, provider_factory=exploding_factory)
    runtime = make_mcp_runtime(
        settings, db_session_factory, storage=object_storage, artifact_storage=object_storage
    )
    async with db_session_factory() as db:
        _, run = await manager.start_run(
            db,
            session_id=session_id,
            current_user=entities.user,
            message="hi",
            config=_model_config(),
            runtime=runtime,
            settings=settings,
        )

    await asyncio.gather(*manager._tasks.values(), return_exceptions=True)

    async with db_session_factory() as db:
        refreshed_run = await db.get(AgentRun, run.id)
        refreshed_session = await db.get(AgentSession, session_id)
        assert refreshed_run is not None
        assert refreshed_run.status == AGENT_RUN_FAILED
        assert refreshed_session is not None
        assert refreshed_session.active_run_id is None


async def test_runner_reconciles_orphaned_running_runs_on_startup(
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as db:
        session_row = AgentSession(user_id=entities.user.id, title="Orphan test")
        db.add(session_row)
        await db.flush()
        run = AgentRun(
            session_id=session_row.id,
            user_id=entities.user.id,
            status=AGENT_RUN_RUNNING,
            last_seq=1,
            started_at=datetime.now(UTC),
        )
        db.add(run)
        await db.flush()
        session_row.active_run_id = run.id
        await db.commit()
        run_id, session_id = run.id, session_row.id

    manager = AgentRunManager(db_session_factory)
    assert await manager.reconcile_orphaned_runs() == 1

    async with db_session_factory() as db:
        refreshed_run = await db.get(AgentRun, run_id)
        refreshed_session = await db.get(AgentSession, session_id)
        assert refreshed_run is not None
        assert refreshed_run.status == AGENT_RUN_FAILED
        assert refreshed_session is not None
        assert refreshed_session.active_run_id is None


async def test_runner_does_not_carry_stale_resume_context_after_completed_run(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
) -> None:
    now = datetime.now(UTC)
    async with db_session_factory() as db:
        session_row = AgentSession(user_id=entities.user.id, title="Resume context test")
        db.add(session_row)
        await db.flush()
        db.add_all(
            [
                AgentRun(
                    session_id=session_row.id,
                    user_id=entities.user.id,
                    status=AGENT_RUN_FAILED,
                    resume_context="STALE CONTEXT FROM RUN A",
                    started_at=now.replace(year=2025, month=1, day=1),
                ),
                AgentRun(
                    session_id=session_row.id,
                    user_id=entities.user.id,
                    status=AGENT_RUN_COMPLETED,
                    resume_context=None,
                    started_at=now.replace(year=2025, month=1, day=2),
                ),
            ]
        )
        await db.commit()
        session_id = session_row.id

    captured_resume: list[str | None] = []

    class CapturingManager(AgentRunManager):
        async def _execute_run(self, **kwargs: Any) -> None:
            captured_resume.append(kwargs["resume_context"])
            await self._finalize_failure(
                run_id=kwargs["run_id"],
                session_id=kwargs["session_id"],
                seq=1,
                error_message="done",
                resume_context=None,
                event_payload={"type": "error", "message": "done"},
            )

    manager = CapturingManager(db_session_factory)
    runtime = make_mcp_runtime(
        settings, db_session_factory, storage=object_storage, artifact_storage=object_storage
    )
    async with db_session_factory() as db:
        await manager.start_run(
            db,
            session_id=session_id,
            current_user=entities.user,
            message="New unrelated question",
            config=_model_config(),
            runtime=runtime,
            settings=settings,
        )
    await asyncio.gather(*manager._tasks.values(), return_exceptions=True)
    assert captured_resume == [None]
