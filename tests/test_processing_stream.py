import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from app.db.models import (
    JOB_EXTRACT,
    RUN_EMBEDDING,
    RUN_QUEUED,
    RUN_READY,
    Document,
    DocumentWorkspace,
    ProcessingRun,
    Workspace,
)
from app.processing.events import (
    get_processing_event_hub,
    notify_processing_change,
)
from app.routes import processing_runs
from app.routes.processing_runs import (
    get_session_factory,
    load_processing_activity,
    processing_activity_events,
)
from tests.conftest import SeededEntities

# Short enough that the fallback tick, not wall time, drives the assertions.
TICK = 0.02


@pytest.fixture(autouse=True)
def _stream_uses_the_in_memory_session_factory(
    app: Any,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> Iterator[None]:
    """The stream opens its own sessions, so it must be handed the test factory."""
    app.dependency_overrides[get_session_factory] = lambda: db_session_factory
    yield


async def seed_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    filename: str = "report.pdf",
    status: str = RUN_EMBEDDING,
) -> ProcessingRun:
    document = Document(
        id=uuid4(),
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type="application/pdf",
        size_bytes=2048,
        sha256=uuid4().hex * 2,
        bucket="raw-documents",
        object_key=f"workspaces/{workspace_id}/objects/{uuid4().hex}/{uuid4()}",
    )
    run = ProcessingRun(
        id=uuid4(),
        document_id=document.id,
        origin_workspace_id=workspace_id,
        job_kind=JOB_EXTRACT,
        pipeline_version="2026.1",
        status=status,
        chunk_count=5,
        embedded_chunk_count=0,
        started_at=datetime.now(UTC),
    )
    link = DocumentWorkspace(
        workspace_id=workspace_id,
        document_id=document.id,
        filename=filename,
    )
    async with session_factory() as session:
        session.add_all([document, link, run])
        await session.commit()
    return run


async def seed_workspace(
    session_factory: async_sessionmaker[AsyncSession], *, slug: str
) -> Workspace:
    workspace = Workspace(slug=slug, name=slug.title())
    async with session_factory() as session:
        session.add(workspace)
        await session.commit()
    return workspace


def connected_request() -> Request:
    """A request whose client never goes away, as far as ``is_disconnected`` can tell."""
    never: asyncio.Event = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await never.wait()
        return {"type": "http.request"}

    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/v1/processing-runs/stream",
            "headers": [],
        },
        receive,
    )


def parse_snapshot(frame: bytes | str) -> dict[str, Any]:
    text = frame.decode() if isinstance(frame, bytes) else frame
    assert text.startswith("data: ")
    assert text.endswith("\n\n")
    return json.loads(text[len("data: ") :])


def stream_events(
    session_factory: async_sessionmaker[AsyncSession], user_id: UUID
) -> AsyncGenerator[bytes, None]:
    return processing_activity_events(
        request=connected_request(),
        user_id=user_id,
        session_factory=session_factory,
        hub=get_processing_event_hub(),
        active_interval=TICK,
        idle_interval=TICK,
    )


async def test_the_stream_endpoint_requires_a_bearer_token(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/v1/processing-runs/stream")

    assert response.status_code == 401


async def test_the_stream_endpoint_pushes_the_snapshot_first(
    client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
    auth_headers: dict[str, str],
    entities: SeededEntities,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_run(
        db_session_factory,
        workspace_id=entities.finance.id,
        filename="finance.pdf",
    )
    original = processing_runs.processing_activity_events

    async def first_frame(**kwargs: Any) -> AsyncIterator[bytes]:
        events = original(**kwargs)
        try:
            yield await anext(events)
        finally:
            await events.aclose()

    monkeypatch.setattr(processing_runs, "processing_activity_events", first_frame)

    response = await client.get("/v1/processing-runs/stream", headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    snapshot = parse_snapshot(response.text)
    assert snapshot["type"] == "snapshot"
    assert snapshot["total"] == 1
    assert [item["filename"] for item in snapshot["items"]] == ["finance.pdf"]


async def test_the_first_snapshot_holds_only_readable_active_runs(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    await seed_run(
        db_session_factory,
        workspace_id=entities.finance.id,
        filename="finance.pdf",
        status=RUN_EMBEDDING,
    )
    await seed_run(
        db_session_factory,
        workspace_id=entities.legal.id,
        filename="legal.pdf",
        status=RUN_QUEUED,
    )
    await seed_run(
        db_session_factory,
        workspace_id=entities.finance.id,
        filename="finished.pdf",
        status=RUN_READY,
    )
    unreadable = await seed_workspace(db_session_factory, slug="ops")
    await seed_run(
        db_session_factory,
        workspace_id=unreadable.id,
        filename="secret.pdf",
        status=RUN_EMBEDDING,
    )

    events = stream_events(db_session_factory, entities.user.id)
    try:
        frame = await anext(events)
    finally:
        await events.aclose()

    snapshot = parse_snapshot(frame)
    assert snapshot["type"] == "snapshot"
    assert {item["filename"] for item in snapshot["items"]} == {"finance.pdf", "legal.pdf"}
    assert snapshot["total"] == 2


async def test_the_first_snapshot_matches_the_request_based_response(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    await seed_run(
        db_session_factory,
        workspace_id=entities.finance.id,
        filename="finance.pdf",
    )

    async with db_session_factory() as session:
        expected = (await load_processing_activity(session, entities.user.id)).model_dump(
            mode="json"
        )
    events = stream_events(db_session_factory, entities.user.id)
    try:
        snapshot = parse_snapshot(await anext(events))
    finally:
        await events.aclose()

    assert snapshot == {"type": "snapshot", **expected}


async def test_a_change_is_pushed_and_an_unchanged_snapshot_is_not(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    run = await seed_run(
        db_session_factory,
        workspace_id=entities.finance.id,
        filename="finance.pdf",
        status=RUN_QUEUED,
    )
    hub = get_processing_event_hub()

    events = stream_events(db_session_factory, entities.user.id)
    try:
        first = parse_snapshot(await anext(events))
        assert first["items"][0]["status"] == RUN_QUEUED

        # Nothing changed, so the stream stays silent apart from keepalives.
        for _ in range(3):
            assert await anext(events) == b": keepalive\n\n"

        async with db_session_factory() as session:
            stored = await session.get(ProcessingRun, run.id)
            assert stored is not None
            stored.status = RUN_EMBEDDING
            stored.embedded_chunk_count = 3
            await session.commit()
        hub.publish()

        second = parse_snapshot(await anext(events))
        assert second["items"][0]["status"] == RUN_EMBEDDING
        assert second["items"][0]["embedded_chunk_count"] == 3

        # A publish that finds no change wakes the stream without a snapshot.
        hub.publish()
        assert await anext(events) == b": keepalive\n\n"
    finally:
        await events.aclose()


async def test_notify_processing_change_wakes_local_streams(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    hub = get_processing_event_hub()

    async with hub.subscribe() as changes:
        async with db_session_factory() as session, session.begin():
            await notify_processing_change(session)
            # Must wait until commit before waking subscribers.
            assert changes.empty()

        assert await hub.wait_for_change(changes, 1.0) is True

        # A rolled-back transaction must not wake subscribers.
        async with db_session_factory() as session:
            try:
                async with session.begin():
                    await notify_processing_change(session)
                    raise RuntimeError("abort")
            except RuntimeError:
                pass

        assert changes.empty()


async def test_the_request_based_endpoint_still_serves_a_manual_refresh(
    client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
    auth_headers: dict[str, str],
    entities: SeededEntities,
) -> None:
    await seed_run(
        db_session_factory,
        workspace_id=entities.finance.id,
        filename="finance.pdf",
        status=RUN_EMBEDDING,
    )
    await seed_run(
        db_session_factory,
        workspace_id=entities.legal.id,
        filename="finished.pdf",
        status=RUN_READY,
    )

    response = await client.get("/v1/processing-runs", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert [item["filename"] for item in body["items"]] == ["finance.pdf"]
