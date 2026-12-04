"""Tests for server-persisted agent sessions and messages CRUD API."""

from __future__ import annotations

from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.sessions import append_session_message
from app.db.models import (
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_USER,
    AGENT_RUN_RUNNING,
    AgentMessage,
    AgentRun,
    AgentRunEvent,
    AgentSession,
)
from tests.conftest import SeededEntities

OWNER_PASSWORD = "correct-horse-battery-staple"
OUTSIDER_PASSWORD = "another-correct-password"


async def _login(client: httpx.AsyncClient, username: str, password: str) -> dict[str, str]:
    response = await client.post(
        "/v1/auth/token",
        data={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def test_agent_sessions_crud_lifecycle_and_isolation(
    client: httpx.AsyncClient,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner_headers = await _login(client, entities.user.username, OWNER_PASSWORD)
    other_headers = await _login(client, entities.second_user.username, OUTSIDER_PASSWORD)

    # Create a session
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

    # Seed messages + active run + event to verify detail loading & cascade delete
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

    # Owner sees session in list with active_run summary
    listed = await client.get("/v1/agent/sessions", headers=owner_headers)
    assert listed.status_code == 200
    list_body = listed.json()
    assert list_body["total"] == 1
    assert list_body["items"][0]["id"] == str(session_id)
    assert list_body["items"][0]["has_active_run"] is True
    assert list_body["items"][0]["message_count"] == 2

    # Owner reads full session detail with ordered messages and citations
    detail = await client.get(f"/v1/agent/sessions/{session_id}", headers=owner_headers)
    assert detail.status_code == 200
    detail_body = detail.json()
    assert len(detail_body["messages"]) == 2
    assert [m["seq"] for m in detail_body["messages"]] == [1, 2]
    assert detail_body["messages"][1]["sources"][0]["filename"] == "10-K.pdf"
    assert detail_body["active_run"]["status"] == AGENT_RUN_RUNNING

    # Another user cannot read, rename, or delete this session
    other_list = await client.get("/v1/agent/sessions", headers=other_headers)
    assert other_list.status_code == 200
    assert other_list.json()["total"] == 0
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

    # Rename & reject blank title
    bad_patch = await client.patch(
        f"/v1/agent/sessions/{session_id}",
        headers=owner_headers,
        json={"title": "   "},
    )
    assert bad_patch.status_code == 422

    renamed = await client.patch(
        f"/v1/agent/sessions/{session_id}",
        headers=owner_headers,
        json={"title": "FY2025 Revenue Analysis"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "FY2025 Revenue Analysis"

    # Archive hides from default listing; include_archived=true shows it
    archived = await client.patch(
        f"/v1/agent/sessions/{session_id}",
        headers=owner_headers,
        json={"archived": True},
    )
    assert archived.status_code == 200
    assert archived.json()["archived_at"] is not None
    assert (await client.get("/v1/agent/sessions", headers=owner_headers)).json()["total"] == 0
    assert (
        await client.get(
            "/v1/agent/sessions?include_archived=true",
            headers=owner_headers,
        )
    ).json()["total"] == 1

    # Delete cascades messages, runs, and run events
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
