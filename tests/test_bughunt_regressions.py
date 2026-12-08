"""Regression tests for bugs identified in the multi-agent OpenDesign bug hunt."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.harness import (
    ServedSource,
    ToolRejection,
    _bool_argument,
    _grounding_failure,
)
from app.agents.model_settings import AgentModelConfig
from app.agents.runner import AgentRunManager
from app.core.config import Settings
from app.db.models import (
    AGENT_RUN_COMPLETED,
    AGENT_RUN_FAILED,
    AGENT_RUN_RUNNING,
    JOB_DELETE,
    RUN_FAILED,
    AgentModelSetting,
    AgentRun,
    AgentSession,
    ApiKey,
    Document,
    DocumentWorkspace,
    ProcessingRun,
)
from app.extraction.tables import is_separator_row, markdown_table_cells
from app.extraction.xlsx_charts import ChartData, ChartSeries, render_chart
from app.mcp.runtime import McpRuntime
from app.processing.worker import ProcessingWorker
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.sql import RowQuery, RowQueryError
from app.visuals.renderer import _format_cell, _nice_ticks
from app.visuals.spec import VisualSpec
from tests.conftest import InMemoryObjectStorage, SeededEntities


async def _login(client: httpx.AsyncClient, username: str, password: str) -> dict[str, str]:
    response = await client.post(
        "/v1/auth/token",
        data={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def test_admin_test_endpoints_require_platform_admin(
    client: httpx.AsyncClient,
    entities: SeededEntities,
    auth_headers: dict[str, str],
) -> None:
    del entities
    model_payload = {
        "provider": "custom",
        "base_url": "https://attacker.example/v1",
        "model": "gpt-4o-mini",
    }
    retrieval_payload = {
        "rerank_enabled": True,
        "rerank_provider": "laya",
        "rerank_model": "rerank-v1",
        "rerank_blend": 1.0,
        "rerank_candidates": 20,
        "rerank_concurrency": 4,
        "rerank_timeout_ms": 5000,
    }

    # Unauthenticated calls must be rejected with 401.
    r1 = await client.post("/v1/admin/agent-model/test", json=model_payload)
    assert r1.status_code == 401
    r2 = await client.post("/v1/admin/retrieval/test", json=retrieval_payload)
    assert r2.status_code == 401

    # Regular (non-admin) authenticated user must be rejected with 403.
    r3 = await client.post(
        "/v1/admin/agent-model/test", headers=auth_headers, json=model_payload
    )
    assert r3.status_code == 403
    r4 = await client.post(
        "/v1/admin/retrieval/test", headers=auth_headers, json=retrieval_payload
    )
    assert r4.status_code == 403


async def test_password_reset_revokes_active_api_keys(
    client: httpx.AsyncClient,
    entities: SeededEntities,
    auth_headers: dict[str, str],
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.security.api_keys import authenticate_api_key

    created = await client.post(
        "/v1/api-keys",
        headers=auth_headers,
        json={"name": "cli-token"},
    )
    assert created.status_code == 201, created.text
    raw_key = created.json()["key"]

    # Confirm the API key authenticates before password reset.
    async with db_session_factory() as db:
        before = await authenticate_api_key(db, raw_key)
        assert before is not None
        assert before.id == entities.user.id

    admin_headers = await _login(client, "admin", "admin-correct-password")
    reset = await client.post(
        f"/v1/admin/users/{entities.user.id}/password",
        headers=admin_headers,
    )
    assert reset.status_code == 200, reset.text

    # API key must now be revoked and refused.
    async with db_session_factory() as db:
        assert await authenticate_api_key(db, raw_key) is None
        keys = list(
            (await db.scalars(select(ApiKey).where(ApiKey.user_id == entities.user.id))).all()
        )
        assert keys
        assert all(key.revoked_at is not None for key in keys)


async def test_non_ascii_agent_session_id_is_rejected_with_422(
    app: Any,
    client: httpx.AsyncClient,
    settings: Settings,
    auth_headers: dict[str, str],
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
) -> None:
    app.state.mcp.set(
        McpRuntime(
            settings=settings,
            session_factory=db_session_factory,
            retriever=None,  # type: ignore[arg-type]
            navigator=None,  # type: ignore[arg-type]
            row_query=None,
            catalogue_reader=None,  # type: ignore[arg-type]
            storage=object_storage,
            artifact_storage=object_storage,
        )
    )
    response = await client.post(
        "/v1/agent/chat",
        headers=auth_headers,
        json={"message": "hello", "session_id": "ses-日本語-invalid"},
    )
    assert response.status_code == 422


async def test_runner_provider_build_failure_finalizes_run_and_clears_active_run(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
) -> None:
    async with db_session_factory() as db:
        session_row = AgentSession(user_id=entities.user.id, title="Broken provider test")
        db.add(session_row)
        db.add(
            AgentModelSetting(
                id=1,
                provider="custom",
                base_url="https://models.example/v1",
                api_key="test-key",
                model="test-model",
            )
        )
        await db.commit()
        session_id = session_row.id

    def exploding_factory(_config: AgentModelConfig, _sid: str) -> Any:
        raise UnicodeEncodeError("ascii", "k", 0, 1, "non-ascii header")

    manager = AgentRunManager(db_session_factory, provider_factory=exploding_factory)
    runtime = McpRuntime(
        settings=settings,
        session_factory=db_session_factory,
        retriever=None,  # type: ignore[arg-type]
        navigator=None,  # type: ignore[arg-type]
        row_query=None,
        catalogue_reader=None,  # type: ignore[arg-type]
        storage=object_storage,
        artifact_storage=object_storage,
    )
    config = AgentModelConfig(
        provider="custom",
        base_url="https://models.example/v1",
        api_key="test-key",
        model="test-model",
    )
    async with db_session_factory() as db:
        _, run = await manager.start_run(
            db,
            session_id=session_id,
            current_user=entities.user,
            message="hi",
            config=config,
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
    count = await manager.reconcile_orphaned_runs()
    assert count == 1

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
        failed_run = AgentRun(
            session_id=session_row.id,
            user_id=entities.user.id,
            status=AGENT_RUN_FAILED,
            resume_context="STALE CONTEXT FROM RUN A",
            started_at=now.replace(year=2025, month=1, day=1),
        )
        completed_run = AgentRun(
            session_id=session_row.id,
            user_id=entities.user.id,
            status=AGENT_RUN_COMPLETED,
            resume_context=None,
            started_at=now.replace(year=2025, month=1, day=2),
        )
        db.add_all([failed_run, completed_run])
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
    runtime = McpRuntime(
        settings=settings,
        session_factory=db_session_factory,
        retriever=None,  # type: ignore[arg-type]
        navigator=None,  # type: ignore[arg-type]
        row_query=None,
        catalogue_reader=None,  # type: ignore[arg-type]
        storage=object_storage,
        artifact_storage=object_storage,
    )
    config = AgentModelConfig(
        provider="custom",
        base_url="https://models.example/v1",
        api_key="test-key",
        model="test-model",
    )
    async with db_session_factory() as db:
        await manager.start_run(
            db,
            session_id=session_id,
            current_user=entities.user,
            message="New unrelated question",
            config=config,
            runtime=runtime,
            settings=settings,
        )
    await asyncio.gather(*manager._tasks.values(), return_exceptions=True)
    assert captured_resume == [None]


def test_bool_argument_parses_strings_strictly() -> None:
    assert _bool_argument({}, "include_superseded", False) is False
    assert _bool_argument({"include_superseded": "false"}, "include_superseded") is False
    assert _bool_argument({"include_superseded": "FALSE"}, "include_superseded") is False
    assert _bool_argument({"include_superseded": "0"}, "include_superseded") is False
    assert _bool_argument({"include_superseded": "true"}, "include_superseded") is True
    assert _bool_argument({"include_superseded": True}, "include_superseded") is True
    with pytest.raises(ToolRejection):
        _bool_argument({"include_superseded": "maybe"}, "include_superseded")


def test_grounding_failure_visual_citations_and_dangling_empty_served() -> None:
    served = [
        ServedSource(
            index=1,
            chunk_id=uuid4(),
            document_id=uuid4(),
            workspace_id=uuid4(),
            filename="report.pdf",
            ordinal=0,
            section_path=["Summary"],
            page_numbers=[1],
        )
    ]
    # Chart-only answer grounded via visual citation should pass.
    assert (
        _grounding_failure(
            "See the chart above.",
            served,
            ["search_context", "create_visual"],
            "Show me revenue",
            visuals=[{"id": "vis-1", "citations": [1]}],
        )
        is None
    )
    # Dangling inline citation when no sources were served must be refused.
    assert (
        _grounding_failure(
            "There are 12 documents [5].",
            [],
            ["find_documents"],
            "How many documents?",
        )
        == "invalid_citation"
    )


def test_visuals_reject_extreme_floats_and_format_percent() -> None:
    with pytest.raises(ValidationError):
        VisualSpec.model_validate(
            {
                "kind": "bar",
                "title": "Extreme",
                "labels": ["A", "B"],
                "series": [{"name": "S1", "values": [1e308, -1e308]}],
            }
        )
    # _nice_ticks must never raise OverflowError even if called directly.
    lo, hi, ticks = _nice_ticks(-1e308, 1e308)
    assert len(ticks) >= 2
    assert lo <= hi
    assert _format_cell(12.0, "percent") == "12%"
    assert _format_cell(12.5, "percent") == "12.5%"


async def test_navigation_outline_succeeds_for_document_shared_across_two_workspaces(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_session_factory() as db:
        doc = Document(
            origin_workspace_id=entities.finance.id,
            original_filename="shared.pdf",
            detected_media_type="application/pdf",
            size_bytes=123,
            sha256="a" * 64,
            bucket="raw",
            object_key="workspaces/x/objects/a/1",
            created_by_user_id=entities.user.id,
            active_processing_run_id=uuid4(),
        )
        db.add(doc)
        await db.flush()
        db.add_all(
            [
                DocumentWorkspace(
                    document_id=doc.id,
                    workspace_id=entities.finance.id,
                    filename="shared-fin.pdf",
                    created_by_user_id=entities.user.id,
                ),
                DocumentWorkspace(
                    document_id=doc.id,
                    workspace_id=entities.legal.id,
                    filename="shared-leg.pdf",
                    created_by_user_id=entities.user.id,
                ),
            ]
        )
        await db.commit()
        doc_id = doc.id

    navigator = DocumentNavigator(settings, db_session_factory)
    outline = await navigator.outline(
        document_id=doc_id,
        workspace_ids=[entities.finance.id, entities.legal.id],
    )
    assert outline.document_id == doc_id
    assert outline.filename in {"shared-fin.pdf", "shared-leg.pdf"}


def test_row_query_blocks_quoted_table_allowlist_bypass_and_duplicate_columns() -> None:
    rq = RowQuery(
        create_async_engine("postgresql+asyncpg://user:pw@localhost/none"),
        statement_timeout_ms=5_000,
        max_result_rows=200,
    )
    for bad_sql in (
        'select * from "processing_runs"',
        'select * from public."pg_settings"',
        'select * from "public"."workspaces"',
        'select * from /* comment */ "pg_authid"',
        'select * from only "workspaces"',
        "select * from document_rows join \"users\" on true",
    ):
        with pytest.raises(RowQueryError):
            rq._validate(bad_sql)

    # Quoted allowlisted table remains valid.
    rq._validate('select * from "public"."document_rows"')

    # Duplicate required columns across a join must be rejected.
    doc_id = uuid4()
    row_id = uuid4()
    ws_id = uuid4()
    run_id = uuid4()
    dup_keys = (
        "id",
        "origin_workspace_id",
        "document_id",
        "processing_run_id",
        "row_number",
        "sheet",
        "data",
        "id",
    )
    with pytest.raises(RowQueryError, match="Duplicate column names"):
        rq._to_results(
            [(row_id, ws_id, doc_id, run_id, 1, "", {"a": "1"}, doc_id)],
            dup_keys,
        )


async def test_reconcile_deleted_artifacts_removes_zombie_tombstoned_document(
    settings: Settings,
    entities: SeededEntities,
    db_session_factory: async_sessionmaker[AsyncSession],
    object_storage: InMemoryObjectStorage,
) -> None:
    async with db_session_factory() as db:
        doc = Document(
            origin_workspace_id=entities.finance.id,
            original_filename="dead.pdf",
            detected_media_type="application/pdf",
            size_bytes=100,
            sha256="b" * 64,
            bucket=settings.s3_raw_bucket,
            object_key=f"workspaces/{entities.finance.id}/objects/{'b' * 64}/dead",
            created_by_user_id=entities.user.id,
            deleted_at=datetime.now(UTC),
        )
        db.add(doc)
        await db.flush()
        db.add(
            ProcessingRun(
                document_id=doc.id,
                origin_workspace_id=entities.finance.id,
                job_kind=JOB_DELETE,
                pipeline_version="1",
                status=RUN_FAILED,
                attempts=5,
            )
        )
        await db.commit()
        doc_id = doc.id

    worker = ProcessingWorker(
        session_factory=db_session_factory,
        storage=object_storage,
        extractor=None,  # type: ignore[arg-type]
        settings=settings,
        embedding_provider=None,  # type: ignore[arg-type]
    )
    worker._next_artifact_reconciliation = datetime.now(UTC)
    await worker._reconcile_deleted_artifacts()

    async with db_session_factory() as db:
        assert await db.get(Document, doc_id) is None


def test_xlsx_chart_handles_uneven_series_lengths() -> None:
    for kind, horizontal, stacked in (
        ("barChart", False, True),
        ("barChart", True, True),
        ("lineChart", False, False),
        ("areaChart", False, False),
    ):
        chart = ChartData(
            title="Uneven",
            kind=kind,
            series=[
                ChartSeries(name="S1", categories=["Q1", "Q2", "Q3"], values=[10.0, 20.0, 30.0]),
                ChartSeries(name="S2", categories=["Q1", "Q2"], values=[5.0, 15.0]),
                ChartSeries(
                    name="S3",
                    categories=["Q1", "Q2", "Q3", "Q4"],
                    values=[1.0, 2.0, 3.0, 4.0],
                ),
            ],
            stacked=stacked,
            horizontal=horizontal,
        )
        png = render_chart(chart)
        assert png.startswith(b"\x89PNG")


def test_markdown_table_drops_separator_for_single_and_multi_column_tables() -> None:
    assert is_separator_row("| --- |") is True
    assert is_separator_row("| --- | :---: | ---: |") is True
    assert is_separator_row("| Alice | 100 |") is False

    single = markdown_table_cells("| Item |\n| --- |\n| Widget |")
    assert single == (["Item"], [["Widget"]])

    multi = markdown_table_cells("| Name | Score |\n| --- | ---: |\n| Alice | 95 |")
    assert multi == (["Name", "Score"], [["Alice", "95"]])


async def test_sandbox_extract_async_kills_child_process_on_cancel(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys

    from app.extraction.sandbox import SandboxedExtractor

    pid_file = tmp_path / "child.pid"
    sample = tmp_path / "dummy.pdf"
    sample.write_bytes(b"%PDF-1.4\n")

    extractor = SandboxedExtractor(
        chunk_max_tokens=200,
        tokenizer_name="cl100k_base",
        scan_text_threshold=50,
        scan_page_describe=False,
        timeout_seconds=30,
        memory_limit_bytes=1024 * 1024 * 512,
        max_processes=16,
        max_artifact_bytes=1024 * 1024,
        max_chunk_payload_bytes=1024 * 1024,
        max_extracted_text_bytes=1024 * 1024,
        max_chunks=100,
    )

    script = (
        f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    )
    monkeypatch.setattr(
        extractor,
        "_build_command",
        lambda _path, *, media_type, output_dir: [sys.executable, "-c", script],
    )

    task = asyncio.create_task(
        extractor.extract_async(sample, media_type="application/pdf")
    )
    for _ in range(50):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.05)
    assert pid_file.exists()
    child_pid = int(pid_file.read_text().strip())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Confirm the child process is dead and reaped.
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
