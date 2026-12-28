#!/usr/bin/env python
"""Reproducible micro + integration benchmark for Goal 1 (API, MCP, Retrieval, Agent Loop).

Runs against an isolated in-memory SQLite DB with realistic document/chunk/entity
volumes (and realistic I/O delays for multi-tool agent turns) so before/after numbers
are 100% deterministic, apples-to-apples, and side-effect free.

Usage:
    uv run python scripts/benchmark_perf_goals.py --label baseline
    uv run python scripts/benchmark_perf_goals.py --label after
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agents.chat import ChatProvider, ChatTurn, ToolCall  # noqa: E402
from app.agents.harness import run_agent  # noqa: E402
from app.agents.model_settings import AgentModelConfig  # noqa: E402
from app.agents.runner import AgentRunManager  # noqa: E402
from app.agents.toolkit import AgentToolKit  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.models import (  # noqa: E402
    RUN_READY,
    AgentSession,
    ApiKey,
    Document,
    DocumentChunk,
    DocumentEntity,
    DocumentImage,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentWorkspace,
    ProcessingRun,
    User,
    Workspace,
    WorkspaceEntity,
    WorkspaceMembership,
)
from app.db.session import Base  # noqa: E402
from app.documents.filters import build_document_filter, resolve_filtered_document_ids  # noqa: E402
from app.documents.search import find_documents  # noqa: E402
from app.mcp.auth import (  # noqa: E402
    INTERNAL_PRINCIPAL_TOKEN_HEADER,
    McpPrincipal,
    discard_request_principal,
    principal_from_authorization,
    principal_from_headers,
    stash_request_principal,
)
from app.mcp.runtime import McpRuntime  # noqa: E402
from app.retrieval.context import ContextRetriever  # noqa: E402
from app.retrieval.navigation import DocumentNavigator  # noqa: E402
from app.retrieval.sql import CatalogueReader, RowQuery  # noqa: E402
from app.sections import encode_section_key  # noqa: E402
from app.security.api_keys import generate_api_key, hash_api_key  # noqa: E402


@dataclass
class BenchResult:
    name: str
    iterations: int
    median_ms: float
    mean_ms: float
    p95_ms: float
    sql_queries_per_op: float


class _QueryCounter:
    def __init__(self, sync_engine: Any) -> None:
        self._engine = sync_engine
        self.count = 0

    def _on_before_cursor(self, *_args: Any) -> None:
        self.count += 1

    def __enter__(self) -> _QueryCounter:
        self.count = 0
        event.listen(self._engine, "before_cursor_execute", self._on_before_cursor)
        return self

    def __exit__(self, *_args: Any) -> None:
        event.remove(self._engine, "before_cursor_execute", self._on_before_cursor)


class _MultiToolProvider(ChatProvider):
    """Emits 5 tool calls in turn 1 and a streamed final answer in turn 2."""

    def __init__(self, doc_ids: list[UUID]) -> None:
        self._doc_ids = doc_ids
        self._turn = 0

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
    ) -> ChatTurn:
        del messages, tools, temperature
        self._turn += 1
        if self._turn == 1:
            return ChatTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"call-{i}",
                        name="describe_document",
                        arguments={"document_id": str(doc_id)},
                    )
                    for i, doc_id in enumerate(self._doc_ids)
                ],
            )
        return ChatTurn(content="All 5 documents reviewed.", tool_calls=[])

    async def stream_complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        del tool_choice
        turn = await self.complete(messages=messages, tools=tools)
        if turn.tool_calls:
            yield {"kind": "turn", "turn": turn}
            return
        chunk = "Revenue grew 22% YoY across all segments. "
        for _ in range(60):
            yield {"kind": "delta", "text": chunk}
        yield {"kind": "turn", "turn": ChatTurn(content=chunk * 60, tool_calls=[])}

    async def aclose(self) -> None:
        return None


class _StreamOnlyProvider(ChatProvider):
    """Streams ~2,400 chars in 80 chunks to measure AgentRunManager streaming overhead."""

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
    ) -> ChatTurn:
        del messages, tools, temperature
        return ChatTurn(content="Done.", tool_calls=[])

    async def stream_complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        del messages, tools, tool_choice
        piece = "Detailed financial analysis. "  # 29 chars x 80 = 2320 chars
        for _ in range(80):
            yield {"kind": "delta", "text": piece}
            await asyncio.sleep(0)
        yield {"kind": "turn", "turn": ChatTurn(content=piece * 80, tool_calls=[])}

    async def aclose(self) -> None:
        return None


async def _seed_fixture(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    now = datetime.now(UTC)
    user_id = uuid4()
    ws_id = uuid4()
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)

    big_doc_id = uuid4()
    multi_doc_ids: list[UUID] = []

    async with session_factory() as db:
        user = User(
            id=user_id,
            username="bench-user",
            password_hash="not-used",
            role="member",
            is_active=True,
            created_at=now,
        )
        ws = Workspace(
            id=ws_id,
            slug="finance",
            name="Finance",
            description="Benchmark workspace",
            created_at=now,
        )
        db.add_all([user, ws])
        await db.flush()
        db.add(
            WorkspaceMembership(
                workspace_id=ws_id,
                user_id=user_id,
                role="owner",
                granted_by_user_id=user_id,
                created_at=now,
            )
        )
        db.add(
            ApiKey(
                id=uuid4(),
                user_id=user_id,
                name="bench-key",
                key_prefix=raw_key[:12],
                key_hash=key_hash,
                created_at=now,
            )
        )

        # Create 30 workspace entities
        entity_ids: list[UUID] = []
        for idx in range(30):
            eid = uuid4()
            entity_ids.append(eid)
            db.add(
                WorkspaceEntity(
                    id=eid,
                    workspace_id=ws_id,
                    canonical_name=f"Acme Division {idx}",
                    normalized_name=f"acme division {idx}",
                    entity_type="company",
                    aliases=[f"AD{idx}", f"Division {idx}"],
                    created_at=now,
                    updated_at=now,
                )
            )

        # Create 1 big document with 3,000 chunks across 40 sections
        big_run_id = uuid4()
        db.add(
            Document(
                id=big_doc_id,
                origin_workspace_id=ws_id,
                original_filename="ACME_10K_FY2025.pdf",
                detected_media_type="application/pdf",
                size_bytes=8_500_000,
                sha256="a" * 64,
                bucket="bench",
                object_key="bench/big.pdf",
                created_by_user_id=user_id,
                created_at=now,
                active_processing_run_id=big_run_id,
            )
        )
        db.add(
            DocumentWorkspace(
                workspace_id=ws_id,
                document_id=big_doc_id,
                filename="ACME_10K_FY2025.pdf",
                created_by_user_id=user_id,
                created_at=now,
            )
        )
        db.add(
            ProcessingRun(
                id=big_run_id,
                document_id=big_doc_id,
                origin_workspace_id=ws_id,
                job_kind="extract",
                pipeline_version="1",
                status=RUN_READY,
                chunk_count=3000,
                created_at=now,
                completed_at=now,
            )
        )
        db.add(
            DocumentProfile(
                document_id=big_doc_id,
                status="enriched",
                title="Acme Corp Form 10-K FY2025",
                doc_category="financial_report",
                doc_subtype="Form 10-K",
                primary_entities=[{"name": "Acme Division 0", "normalized": "acme division 0"}],
                period_label="FY2025",
                effective_date="2025-12-31",
                document_number="10K-2025",
                search_text="acme corp form 10-k fy2025 financial report revenue",
                updated_at=now,
            )
        )
        db.add(
            DocumentEntity(
                workspace_id=ws_id,
                document_id=big_doc_id,
                entity_id=entity_ids[0],
                role="primary",
                created_at=now,
            )
        )

        chunk_batch: list[DocumentChunk] = []
        for ordinal in range(3000):
            sec_idx = ordinal // 75
            path = [f"PART {sec_idx // 10 + 1}", f"Item {sec_idx + 1}. Section {sec_idx + 1}"]
            page_no = (ordinal // 10) + 1
            chunk_batch.append(
                DocumentChunk(
                    id=uuid4(),
                    origin_workspace_id=ws_id,
                    document_id=big_doc_id,
                    processing_run_id=big_run_id,
                    ordinal=ordinal,
                    text=f"Section {sec_idx + 1} paragraph {ordinal}: revenue metrics and commentary.",
                    token_count=42,
                    content_hash=f"{ordinal:064x}",
                    section_path=path,
                    section_key=encode_section_key(path),
                    is_heading_only=(ordinal % 75 == 0),
                    page_numbers=[page_no],
                    provenance={"regions": []},
                    created_at=now,
                )
            )
        db.add_all(chunk_batch)

        for img_idx in range(20):
            db.add(
                DocumentImage(
                    id=uuid4(),
                    document_id=big_doc_id,
                    ref=f"image-p{img_idx + 1}-0",
                    page_number=img_idx + 1,
                    media_type="image/png",
                    size_bytes=50_000,
                    bucket="bench",
                    object_key=f"bench/img-{img_idx}.png",
                    description="Chart" if img_idx < 15 else None,
                    described=img_idx < 15,
                    created_at=now,
                )
            )

        # Create 199 additional documents with profiles, entities, and a version group
        grp_id = uuid4()
        db.add(
            DocumentVersionGroup(
                id=grp_id,
                workspace_id=ws_id,
                name="Acme Annual Filings",
                relation_kind="supersedes",
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            DocumentVersionMember(
                workspace_id=ws_id,
                document_id=big_doc_id,
                group_id=grp_id,
                version_rank=2,
                is_latest=True,
                linked_at=now,
            )
        )

        for idx in range(199):
            doc_id = uuid4()
            if idx < 5:
                multi_doc_ids.append(doc_id)
            run_id = uuid4()
            ent_idx = idx % 30
            cat = ["financial_report", "contract_agreement", "policy_sop", "technical_spec"][idx % 4]
            db.add(
                Document(
                    id=doc_id,
                    origin_workspace_id=ws_id,
                    original_filename=f"Doc_{idx:03d}_{cat}.pdf",
                    detected_media_type="application/pdf",
                    size_bytes=120_000,
                    sha256=f"{idx + 10000:064x}",
                    bucket="bench",
                    object_key=f"bench/doc-{idx}.pdf",
                    created_by_user_id=user_id,
                    created_at=now,
                    active_processing_run_id=run_id,
                )
            )
            db.add(
                DocumentWorkspace(
                    workspace_id=ws_id,
                    document_id=doc_id,
                    filename=f"Doc_{idx:03d}_{cat}.pdf",
                    created_by_user_id=user_id,
                    created_at=now,
                )
            )
            db.add(
                ProcessingRun(
                    id=run_id,
                    document_id=doc_id,
                    origin_workspace_id=ws_id,
                    job_kind="extract",
                    pipeline_version="1",
                    status=RUN_READY,
                    chunk_count=12,
                    created_at=now,
                    completed_at=now,
                )
            )
            db.add(
                DocumentProfile(
                    document_id=doc_id,
                    status="enriched",
                    title=f"Document {idx} {cat.replace('_', ' ')}",
                    doc_category=cat,
                    doc_subtype="Form 10-Q" if cat == "financial_report" else "Standard",
                    primary_entities=[
                        {"name": f"Acme Division {ent_idx}", "normalized": f"acme division {ent_idx}"}
                    ],
                    period_label=f"Q{(idx % 4) + 1} 2025",
                    effective_date=f"2025-{(idx % 12) + 1:02d}-15",
                    document_number=f"DOC-{idx:04d}",
                    search_text=f"document {idx} acme division {ent_idx} {cat}",
                    updated_at=now,
                )
            )
            db.add(
                DocumentEntity(
                    workspace_id=ws_id,
                    document_id=doc_id,
                    entity_id=entity_ids[ent_idx],
                    role="primary",
                    created_at=now,
                )
            )
            if idx == 0:
                db.add(
                    DocumentVersionMember(
                        workspace_id=ws_id,
                        document_id=doc_id,
                        group_id=grp_id,
                        version_rank=1,
                        is_latest=False,
                        linked_at=now,
                    )
                )
            # 12 chunks each for the 5 multi-tool docs
            if idx < 5:
                for c_ord in range(12):
                    path = [f"Section {c_ord // 4 + 1}"]
                    db.add(
                        DocumentChunk(
                            id=uuid4(),
                            origin_workspace_id=ws_id,
                            document_id=doc_id,
                            processing_run_id=run_id,
                            ordinal=c_ord,
                            text=f"Sample chunk {c_ord} for doc {idx}.",
                            token_count=20,
                            content_hash=f"{(idx + 1) * 1000 + c_ord:064x}",
                            section_path=path,
                            section_key=encode_section_key(path),
                            is_heading_only=False,
                            page_numbers=[c_ord // 2 + 1],
                            provenance={"regions": []},
                            created_at=now,
                        )
                    )

        agent_session = AgentSession(
            id=uuid4(),
            user_id=user_id,
            title="Bench session",
            created_at=now,
            updated_at=now,
        )
        db.add(agent_session)
        await db.commit()

    return {
        "user_id": user_id,
        "workspace_id": ws_id,
        "raw_key": raw_key,
        "big_doc_id": big_doc_id,
        "multi_doc_ids": multi_doc_ids,
        "session_id": agent_session.id,
    }


async def _measure(
    name: str,
    iterations: int,
    sync_engine: Any,
    fn: Any,
    cleanup: Any = None,
) -> BenchResult:
    # Warmup
    await fn()
    if cleanup is not None:
        await cleanup()
    times_ms: list[float] = []
    with _QueryCounter(sync_engine) as qc:
        for _ in range(iterations):
            t0 = time.perf_counter()
            await fn()
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            if cleanup is not None:
                await cleanup()
    times_ms.sort()
    p95_idx = min(len(times_ms) - 1, int(len(times_ms) * 0.95))
    return BenchResult(
        name=name,
        iterations=iterations,
        median_ms=round(statistics.median(times_ms), 2),
        mean_ms=round(statistics.mean(times_ms), 2),
        p95_ms=round(times_ms[p95_idx], 2),
        sql_queries_per_op=round(qc.count / iterations, 2),
    )


async def run_benchmarks(label: str) -> dict[str, Any]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    fx = await _seed_fixture(session_factory)
    settings = Settings()

    async with session_factory() as db:
        user = await db.get(User, fx["user_id"])
        assert user is not None

    principal = McpPrincipal(user=user, workspace_ids=[fx["workspace_id"]])
    navigator = DocumentNavigator(settings, session_factory)
    retriever = ContextRetriever(settings, engine)
    catalogue = CatalogueReader(session_factory)
    runtime = McpRuntime(
        settings=settings,
        session_factory=session_factory,
        retriever=retriever,
        navigator=navigator,
        catalogue_reader=catalogue,
        row_query=None,
        storage=None,  # type: ignore[arg-type]
        artifact_storage=None,  # type: ignore[arg-type]
    )
    kit = AgentToolKit(runtime, principal)
    headers = {"authorization": f"Bearer {fx['raw_key']}"}
    results: list[BenchResult] = []

    # 1. MCP Auth roundtrip (middleware verifies key once, stashes nonce, tool pops it)
    async def bench_mcp_auth() -> None:
        nonce = uuid4().hex
        async with session_factory() as db:
            p = await principal_from_authorization(headers["authorization"], db)
        stash_request_principal(nonce, p)
        try:
            call_headers = {**headers, INTERNAL_PRINCIPAL_TOKEN_HEADER: nonce}
            # Tool calls principal() which pops nonce without opening a DB session
            await principal_from_headers(call_headers, None)  # type: ignore[arg-type]
        finally:
            discard_request_principal(nonce)

    results.append(await _measure("mcp_auth_per_call", 40, engine.sync_engine, bench_mcp_auth))

    # 2. describe_document on 3,000-chunk doc
    async def bench_describe() -> None:
        await kit.describe_document_structured(document_id=fx["big_doc_id"])

    results.append(
        await _measure("describe_document_3k_chunks", 15, engine.sync_engine, bench_describe)
    )

    # 3. get_document_outline on 3,000-chunk doc
    async def bench_outline() -> None:
        await navigator.outline(
            document_id=fx["big_doc_id"],
            workspace_ids=[fx["workspace_id"]],
            limit=50,
        )

    results.append(
        await _measure("get_document_outline_3k_chunks", 15, engine.sync_engine, bench_outline)
    )

    # 4. read_document window on 3,000-chunk doc
    async def bench_read_window() -> None:
        await navigator.read_window(
            document_id=fx["big_doc_id"],
            workspace_ids=[fx["workspace_id"]],
            start_ordinal=100,
            limit=20,
        )

    results.append(
        await _measure("read_document_window", 30, engine.sync_engine, bench_read_window)
    )

    # 5. resolve_filtered_document_ids across 200 docs (category + entity)
    doc_filter = build_document_filter(doc_category="financial_report", entity="Acme Division 0")

    async def bench_filters() -> None:
        async with session_factory() as db:
            ids = await resolve_filtered_document_ids(db, [fx["workspace_id"]], doc_filter)
            assert ids is not None and len(ids) > 0

    results.append(
        await _measure("resolve_filtered_doc_ids_200docs", 30, engine.sync_engine, bench_filters)
    )

    # 6. find_documents across 200 docs
    async def bench_find_docs() -> None:
        async with session_factory() as db:
            await find_documents(
                db,
                [fx["workspace_id"]],
                pattern="acme",
                doc_category="financial_report",
                limit=20,
            )

    results.append(await _measure("find_documents_200docs", 20, engine.sync_engine, bench_find_docs))

    # 7. Agent loop multi-tool turn (5 tool calls with realistic 30ms I/O each)
    orig_describe = kit.describe_document

    async def delayed_describe(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.03)
        return await orig_describe(*args, **kwargs)

    kit.describe_document = delayed_describe  # type: ignore[method-assign]

    async def bench_agent_multi_tool() -> None:
        provider = _MultiToolProvider(fx["multi_doc_ids"])
        async for _ev in run_agent(
            provider=provider,
            kit=kit,
            history=[],
            message="Compare all 5 docs",
            max_turns=4,
        ):
            pass

    results.append(
        await _measure("agent_loop_5_parallel_tools", 8, engine.sync_engine, bench_agent_multi_tool)
    )
    kit.describe_document = orig_describe  # type: ignore[method-assign]

    # 8. AgentRunManager streaming 2,320 chars with live SSE listener
    model_cfg = AgentModelConfig(
        provider="custom",
        base_url="http://localhost:1234/v1",
        api_key="test",
        model="bench",
    )
    manager = AgentRunManager(
        session_factory,
        provider_factory=lambda _cfg, _sid: _StreamOnlyProvider(),
    )

    last_run_id: list[UUID] = []

    async def bench_runner_stream() -> None:
        async with session_factory() as db:
            _msg, run = await manager.start_run(
                db,
                session_id=fx["session_id"],
                current_user=user,
                message="Give detailed financial analysis",
                runtime=runtime,
                settings=settings,
                config=model_cfg,
            )
        last_run_id[:] = [run.id]
        events_seen = 0
        async for _raw in manager.stream_events(run_id=run.id, user_id=user.id):
            events_seen += 1
        assert events_seen > 0

    async def cleanup_runner_stream() -> None:
        if last_run_id:
            task = manager._tasks.get(last_run_id[0])
            if task is not None:
                await task

    results.append(
        await _measure(
            "agent_runner_sse_stream_2300c",
            6,
            engine.sync_engine,
            bench_runner_stream,
            cleanup=cleanup_runner_stream,
        )
    )

    await engine.dispose()
    return {"label": label, "results": [asdict(r) for r in results]}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    payload = asyncio.run(run_benchmarks(args.label))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2))
    print(f"\n=== Goal 1 Benchmark ({args.label}) ===")
    print(f"{'Operation':<34} {'Median ms':>10} {'P95 ms':>10} {'SQL/op':>10}")
    print("-" * 68)
    for r in payload["results"]:
        print(
            f"{r['name']:<34} {r['median_ms']:>10.2f} {r['p95_ms']:>10.2f} {r['sql_queries_per_op']:>10.1f}"
        )


if __name__ == "__main__":
    main()
