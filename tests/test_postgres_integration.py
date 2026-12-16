import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.dependencies import get_malware_scanner
from app.core.config import Settings, get_settings
from app.db.models import (
    EMBEDDING_INDEXED,
    JOB_EXTRACT,
    RUN_CHUNKING,
    RUN_EMBEDDING,
    RUN_READY,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentImage,
    DocumentProfile,
    DocumentRow,
    DocumentWorkspace,
    ProcessingRun,
    User,
    Workspace,
    WorkspaceMembership,
)
from app.db.session import get_session
from app.documents.versions import link_document_versions
from app.infrastructure.storage import ArtifactStorage, get_object_storage
from app.main import create_app
from app.processing.worker import ProcessingWorker
from app.retrieval.context import ContextRetriever
from app.retrieval.sql import CatalogueReader, RowQuery, RowQueryError
from app.sections import encode_section_key
from app.security.auth import hash_password
from tests.conftest import CleanScanner, InMemoryObjectStorage
from tests.test_worker import (
    FakeEmbeddingProvider,
    FakeExtractor,
    FakeStorage,
    FakeVisionProvider,
)

POSTGRES_URL = os.getenv("TEST_POSTGRES_URL")

_APPLICATION_URL = os.getenv("RETRIV_DATABASE_URL", "")
_TARGET_DATABASE = urlsplit(POSTGRES_URL).path.lstrip("/") if POSTGRES_URL else ""
_APPLICATION_DATABASE = urlsplit(_APPLICATION_URL).path.lstrip("/") if _APPLICATION_URL else ""

if POSTGRES_URL is not None and _TARGET_DATABASE == _APPLICATION_DATABASE:
    raise pytest.UsageError(
        f"TEST_POSTGRES_URL points at the application database "
        f"({_TARGET_DATABASE!r}). This suite deletes every user, workspace and "
        "document it can reach. Point it at a scratch database -- "
        "`createdb retriv_test` then "
        "TEST_POSTGRES_URL=postgresql+asyncpg://.../retriv_test."
    )

pytestmark = pytest.mark.skipif(POSTGRES_URL is None, reason="TEST_POSTGRES_URL is not configured")

Postgres = tuple[AsyncEngine, async_sessionmaker[AsyncSession]]

READER_TABLES = "document_rows, documents, document_workspaces, processing_runs"


def database_url() -> str:
    assert POSTGRES_URL is not None
    return POSTGRES_URL


def postgres_settings(**updates: Any) -> Settings:
    return get_settings().model_copy(
        update={
            "environment": "test",
            "database_url": database_url(),
            "antivirus_enabled": False,
            **updates,
        }
    )


async def clear_database(session: AsyncSession) -> None:
    for model in (
        DocumentWorkspace,
        ChunkEmbedding,
        DocumentRow,
        DocumentChunk,
        ProcessingRun,
        Document,
        WorkspaceMembership,
        Workspace,
        User,
    ):
        await session.execute(delete(model))
    await session.commit()


@pytest_asyncio.fixture
async def pg() -> AsyncIterator[Postgres]:
    engine = create_async_engine(database_url(), pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await clear_database(session)
        yield engine, factory
    finally:
        async with factory() as session:
            await clear_database(session)
        await engine.dispose()


async def seed_owner(
    session: AsyncSession, *, slug: str = "finance", username: str = "alice"
) -> tuple[UUID, dict[str, str]]:
    user = User(username=username, password_hash=hash_password("pw-12345678"), role="user")
    workspace = Workspace(slug=slug, name=slug.title())
    session.add_all([user, workspace])
    await session.flush()
    session.add(
        WorkspaceMembership(
            user_id=user.id,
            workspace_id=workspace.id,
            role="owner",
            granted_by_user_id=user.id,
        )
    )
    await session.commit()
    del username, slug
    return workspace.id, {"username": user.username, "password": "pw-12345678"}


async def seed_owner_now(
    factory: async_sessionmaker[AsyncSession], *, slug: str = "finance", username: str = "alice"
) -> tuple[UUID, dict[str, str]]:
    async with factory() as session:
        return await seed_owner(session, slug=slug, username=username)


def reader_url(url: str, role: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=f"{role}:rls-probe@{parts.hostname}:{parts.port}"))


def scope_literal(*workspace_ids: UUID) -> str:
    return "{" + ",".join(str(workspace_id) for workspace_id in workspace_ids) + "}"


async def create_reader_role(engine: AsyncEngine, role: str, *, grant_rows: bool = True) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(f"drop role if exists {role}"))
        await conn.execute(text(f"create role {role} login password 'rls-probe'"))
        await conn.execute(text(f"grant usage on schema public to {role}"))
        if grant_rows:
            await conn.execute(text(f"grant select on {READER_TABLES} to {role}"))


async def drop_reader_role(engine: AsyncEngine, role: str, *, grant_rows: bool = True) -> None:
    async with engine.connect() as conn:
        if grant_rows:
            await conn.execute(text(f"revoke all on {READER_TABLES} from {role}"))
        await conn.execute(text(f"revoke usage on schema public from {role}"))
        await conn.commit()
    async with engine.begin() as conn:
        await conn.execute(text(f"drop role if exists {role}"))


@asynccontextmanager
async def reader_role(
    engine: AsyncEngine, role: str, *, grant_rows: bool = True
) -> AsyncIterator[AsyncEngine]:
    await create_reader_role(engine, role, grant_rows=grant_rows)
    reader = create_async_engine(reader_url(database_url(), role))
    try:
        yield reader
    finally:
        await reader.dispose()
        await drop_reader_role(engine, role, grant_rows=grant_rows)


@asynccontextmanager
async def row_query() -> AsyncIterator[RowQuery]:
    engine = create_async_engine(database_url())
    query = RowQuery(engine, statement_timeout_ms=5_000, max_result_rows=100)
    try:
        yield query
    finally:
        await query.aclose()


async def login(client: httpx.AsyncClient, credentials: dict[str, str]) -> dict[str, str]:
    token = await client.post("/v1/auth/token", data=credentials)
    assert token.status_code == 200
    return {"Authorization": f"Bearer {token.json()['access_token']}"}


async def upload_document(
    client: httpx.AsyncClient,
    workspace_id: UUID,
    headers: dict[str, str],
    *,
    filename: str,
    content: bytes,
    media_type: str,
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/workspaces/{workspace_id}/documents",
        headers=headers,
        files={"file": (filename, content, media_type)},
    )
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


@asynccontextmanager
async def api_client(
    factory: async_sessionmaker[AsyncSession],
    storage: InMemoryObjectStorage,
    settings: Settings,
) -> AsyncIterator[httpx.AsyncClient]:
    application = create_app(settings)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    application.dependency_overrides[get_settings] = lambda: settings
    application.dependency_overrides[get_session] = override_session
    application.dependency_overrides[get_object_storage] = lambda: storage
    application.dependency_overrides[get_malware_scanner] = lambda: CleanScanner()
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        application.dependency_overrides.clear()


async def add_document(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    filename: str = "report.csv",
    media_type: str = "text/csv",
    size_bytes: int = 10,
    sha256: str = "a" * 64,
    bucket: str = "raw",
    object_key: str | None = None,
    deleted_at: datetime | None = None,
) -> Document:
    document = Document(
        origin_workspace_id=workspace_id,
        original_filename=filename,
        detected_media_type=media_type,
        size_bytes=size_bytes,
        sha256=sha256,
        bucket=bucket,
        object_key=object_key if object_key is not None else f"k-{filename}",
        deleted_at=deleted_at,
    )
    session.add(document)
    await session.flush()
    session.add(
        DocumentWorkspace(
            workspace_id=workspace_id,
            document_id=document.id,
            filename=filename,
        )
    )
    return document


async def add_run(
    session: AsyncSession,
    document: Document,
    *,
    status: str = RUN_READY,
    job_kind: str = JOB_EXTRACT,
    pipeline_version: str = "2026.1",
    activate: bool = True,
    flush: bool = True,
    **fields: Any,
) -> ProcessingRun:
    run = ProcessingRun(
        document_id=document.id,
        origin_workspace_id=document.origin_workspace_id,
        job_kind=job_kind,
        pipeline_version=pipeline_version,
        status=status,
        **fields,
    )
    session.add(run)
    if flush:
        await session.flush()
    if activate:
        document.active_processing_run_id = run.id
    return run


def document_row(
    workspace_id: UUID,
    document: Document,
    run: ProcessingRun,
    number: int,
    data: dict[str, Any],
) -> DocumentRow:
    return DocumentRow(
        origin_workspace_id=workspace_id,
        document_id=document.id,
        processing_run_id=run.id,
        row_number=number,
        data=data,
    )


async def add_catalogue_file(
    session: AsyncSession,
    workspace_id: UUID,
    name: str,
    *,
    columns: list[str] | None = None,
    status: str = RUN_READY,
    row_count: int = 1,
    deleted_at: datetime | None = None,
) -> Document:
    document = await add_document(
        session,
        workspace_id,
        filename=name,
        sha256=hashlib.sha256(name.encode()).hexdigest(),
        object_key=f"k-{name}",
        deleted_at=deleted_at,
    )
    await add_run(
        session, document, status=status, row_count=row_count, csv_columns=columns or ["a"]
    )
    return document


def pending_run(document_id: UUID, workspace_id: UUID, job_kind: str, status: str) -> ProcessingRun:
    return ProcessingRun(
        id=uuid4(),
        document_id=document_id,
        origin_workspace_id=workspace_id,
        job_kind=job_kind,
        pipeline_version="2026.1",
        status=status,
    )


def build_worker(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    storage: ArtifactStorage | None = None,
    extractor: FakeExtractor | None = None,
    vision: FakeVisionProvider | None = None,
) -> ProcessingWorker:
    return ProcessingWorker(
        factory,
        storage or FakeStorage(),
        extractor or FakeExtractor(),
        settings,
        FakeEmbeddingProvider(dimensions=settings.embedding_dimensions),
        vision,
    )


async def seed_worker_document(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    run_id: UUID,
    lease_token: UUID,
    pipeline_version: str,
) -> Document:
    document = await add_document(
        session,
        workspace_id,
        filename="report.pdf",
        media_type="application/pdf",
        size_bytes=1024,
        bucket="raw-documents",
        object_key=f"workspaces/{workspace_id}/objects/{uuid4()}",
    )
    await add_run(
        session,
        document,
        status=RUN_CHUNKING,
        pipeline_version=pipeline_version,
        id=run_id,
        lease_token=lease_token,
    )
    return document


async def persist_chunks(
    worker: ProcessingWorker,
    extractor: FakeExtractor,
    document: Document,
    run_id: UUID,
    lease_token: UUID,
) -> bool:
    return await worker._persist_chunks(
        run_id,
        lease_token,
        document,
        extractor.extract(Path("unused.pdf"), media_type="application/pdf"),
        artifact_key="artifact.json.gz",
        manifest_key="manifest.json",
        stored_images=[],
    )


async def add_indexed_chunk(
    session: AsyncSession,
    *,
    settings: Settings,
    workspace_id: UUID,
    document_id: UUID,
    run_id: UUID,
    text: str,
    ordinal: int = 0,
    section: str = "Body",
    page: int = 1,
) -> None:
    chunk_id = uuid4()
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    session.add(
        DocumentChunk(
            id=chunk_id,
            origin_workspace_id=workspace_id,
            document_id=document_id,
            processing_run_id=run_id,
            ordinal=ordinal,
            text=text,
            token_count=len(text.split()),
            content_hash=content_hash,
            section_path=[section],
            section_key=encode_section_key([section]),
            is_heading_only=False,
            page_numbers=[page],
        )
    )
    await session.flush()
    session.add(
        ChunkEmbedding(
            chunk_id=chunk_id,
            embedding_profile=settings.embedding_profile,
            origin_workspace_id=workspace_id,
            document_id=document_id,
            processing_run_id=run_id,
            model=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            content_hash=content_hash,
            status=EMBEDDING_INDEXED,
        )
    )


async def copy_embedding(
    factory: async_sessionmaker[AsyncSession], *, source_run: UUID, target_run: UUID
) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE chunk_embeddings SET embedding = "
                "(SELECT embedding FROM chunk_embeddings "
                "WHERE processing_run_id = :source LIMIT 1) "
                "WHERE processing_run_id = :target"
            ),
            {"source": source_run, "target": target_run},
        )


def mock_embedding_client(settings: Settings) -> httpx.AsyncClient:
    payload = {"data": [{"index": 0, "embedding": [1.0] * settings.embedding_dimensions}]}
    return httpx.AsyncClient(
        base_url="http://embedding.test/v1/",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
    )


Uploaded = tuple[
    async_sessionmaker[AsyncSession],
    UUID,
    UUID,
    dict[str, Any],
    InMemoryObjectStorage,
    ProcessingWorker,
]


async def upload_and_process(
    pg: Postgres,
    *,
    filename: str,
    content: bytes,
    media_type: str,
    vision: FakeVisionProvider | None = None,
) -> Uploaded:
    _, factory = pg
    settings = postgres_settings(processing_temp_dir=Path("/tmp"))
    storage = InMemoryObjectStorage()
    worker = build_worker(
        factory,
        settings.model_copy(update={"processing_poll_interval_seconds": 0.0}),
        storage=storage,
        vision=vision,
    )
    async with api_client(factory, storage, settings) as client:
        workspace_id, credentials = await seed_owner_now(factory)
        headers = await login(client, credentials)
        body = await upload_document(
            client,
            workspace_id,
            headers,
            filename=filename,
            content=content,
            media_type=media_type,
        )
    return factory, workspace_id, UUID(body["id"]), body, storage, worker


async def test_concurrent_identical_uploads_converge_in_postgresql(pg: Postgres) -> None:
    from tests.document_samples import pdf_bytes

    _, factory = pg
    settings = postgres_settings()
    storage = InMemoryObjectStorage()

    async with api_client(factory, storage, settings) as client:
        workspace_id, credentials = await seed_owner_now(factory)
        headers = await login(client, credentials)
        content = pdf_bytes()
        responses = await asyncio.gather(
            *(
                client.post(
                    f"/v1/workspaces/{workspace_id}/documents",
                    headers=headers,
                    files={"file": ("report.pdf", content, "application/pdf")},
                )
                for _ in range(2)
            )
        )

        assert sorted(response.status_code for response in responses) == [200, 202], [
            response.text for response in responses
        ]
        assert sorted(response.json().get("duplicate", False) for response in responses) == [
            False,
            True,
        ]

        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(Document)) == 1
            assert await session.scalar(select(func.count()).select_from(ProcessingRun)) == 1


async def test_chunk_and_embedding_rows_commit_in_foreign_key_order(
    pg: Postgres, settings: Settings
) -> None:
    _, factory = pg
    worker_settings = settings.model_copy(update={"database_url": database_url()})
    extractor = FakeExtractor()
    worker = build_worker(factory, worker_settings, extractor=extractor)
    run_id, lease_token = uuid4(), uuid4()

    async with factory() as session:
        user = User(username="chunking", password_hash=hash_password("pw-12345678"))
        workspace = Workspace(slug="chunking", name="Chunking")
        session.add_all([user, workspace])
        await session.flush()
        document = await seed_worker_document(
            session,
            workspace.id,
            run_id=run_id,
            lease_token=lease_token,
            pipeline_version=worker_settings.pipeline_version,
        )
        await session.commit()

    persisted = await persist_chunks(worker, extractor, document, run_id, lease_token)

    async with factory() as session:
        run = await session.get(ProcessingRun, run_id)
        chunks = (
            await session.scalars(
                select(DocumentChunk).where(DocumentChunk.processing_run_id == run_id)
            )
        ).all()
    assert persisted is True
    assert run is not None
    assert run.status == RUN_EMBEDDING
    assert [chunk.ordinal for chunk in chunks] == sorted(chunk.ordinal for chunk in chunks)


async def test_rls_scopes_csv_rows_to_the_reader_workspace(pg: Postgres) -> None:
    engine, factory = pg
    role = "rls_probe_reader"
    async with reader_role(engine, role) as reader:
        async with factory() as session:
            first, _ = await seed_owner(session, slug="alpha", username="alice")
            second, _ = await seed_owner(session, slug="beta", username="bob")
            document = await add_document(session, first, filename="s.csv")
            run = await add_run(session, document, activate=False)
            other_document = await add_document(
                session, second, filename="other.csv", sha256="e" * 64, object_key="other"
            )
            other_run = await add_run(session, other_document, activate=False)
            session.add_all(
                [
                    document_row(first, document, run, number, {"status": "OPEN"})
                    for number in (1, 2, 3)
                ]
                + [
                    document_row(second, other_document, other_run, number, {"status": "OPEN"})
                    for number in (4, 5)
                ]
            )
            await session.commit()

        async def visible_rows(scope: str | None) -> int:
            async with reader.connect() as conn:
                await conn.execute(text("begin"))
                if scope is not None:
                    await conn.execute(
                        text("select set_config('retriv.workspace_scope', :s, true)"),
                        {"s": scope},
                    )
                count = await conn.scalar(text("select count(*) from document_rows"))
                await conn.execute(text("commit"))
                return int(count or 0)

        assert await visible_rows(None) == 0
        assert await visible_rows(scope_literal(first)) == 3
        assert await visible_rows(scope_literal(second)) == 2
        assert await visible_rows(scope_literal(first, second)) == 5
        assert await visible_rows("{}") == 0


async def test_the_reader_role_cannot_write_or_reach_other_tables(pg: Postgres) -> None:
    engine, factory = pg
    role = "rls_probe_writer"
    async with reader_role(engine, role) as reader:
        async with factory() as session:
            workspace, _ = await seed_owner(session, slug="gamma", username="carol")
            document = await add_document(session, workspace, filename="s.csv", sha256="b" * 64)
            run = await add_run(session, document)
            session.add(document_row(workspace, document, run, 1, {"status": "OPEN"}))
            await session.commit()

        statements = [
            "insert into document_rows (id, origin_workspace_id, document_id, "
            "processing_run_id, row_number, data, created_at) values "
            "(gen_random_uuid(), null, null, null, 1, '{}', now())",
            "delete from document_rows",
            "update document_rows set row_number = 2",
            "select count(*) from workspaces",
            "select count(*) from document_chunks",
            "select count(*) from pg_shadow",
        ]
        for statement in statements:
            async with reader.connect() as conn:
                await conn.execute(text("begin"))
                await conn.execute(
                    text("select set_config('retriv.workspace_scope', :s, true)"),
                    {"s": scope_literal(workspace)},
                )
                with pytest.raises(DBAPIError):
                    await conn.execute(text(statement))
                await conn.rollback()


async def test_a_connection_that_can_bypass_rls_is_refused(pg: Postgres) -> None:
    engine, _ = pg
    role = RowQuery(engine, statement_timeout_ms=1_000, max_result_rows=10)
    async with engine.connect() as conn:
        is_superuser = await conn.scalar(
            text("select rolsuper from pg_roles where rolname = current_user")
        )
    if not is_superuser:
        pytest.skip("The application role is not a superuser on this server")
    with pytest.raises(RowQueryError, match="bypass"):
        await role.verify_reader()


async def test_a_plain_reader_role_passes_the_guard(pg: Postgres) -> None:
    engine, _ = pg
    role = "rls_probe_ok"
    async with reader_role(engine, role, grant_rows=False) as reader:
        query = RowQuery(reader, statement_timeout_ms=1_000, max_result_rows=10)
        await query.verify_reader()


async def test_rows_survive_the_limit_wrapper_and_render_with_column_names(
    pg: Postgres,
) -> None:
    engine, factory = pg
    role = "rls_probe_run"
    async with reader_role(engine, role) as reader:
        async with factory() as session:
            workspace, _ = await seed_owner(session, slug="rows", username="dana")
            document = await add_document(session, workspace, filename="sales.csv", sha256="d" * 64)
            run = await add_run(session, document, csv_columns=["id", "status", "amount"])
            session.add_all(
                document_row(workspace, document, run, number, data)
                for number, data in (
                    (1, {"id": "1", "status": "OPEN", "amount": "1500"}),
                    (2, {"id": "2", "status": "CLOSED", "amount": "250"}),
                    (3, {"id": "3", "status": "OPEN", "amount": "9800"}),
                )
            )
            await session.commit()

        query = RowQuery(reader, statement_timeout_ms=5_000, max_result_rows=200)
        catalogue_reader = CatalogueReader(factory)
        scope = (workspace,)

        outcome = await query.run(
            "select * from document_rows order by row_number", workspace_ids=scope
        )
        rows = outcome.sources
        assert outcome.values == []
        assert len(rows) == 3
        assert [row.row_number for row in rows] == [1, 2, 3]
        assert rows[0].as_source("sales.csv").text == "id=1 | amount=1500 | status=OPEN"

        filtered = await query.run(
            "select * from document_rows where data->>'status' = 'OPEN' order by row_number",
            workspace_ids=scope,
        )
        assert [row.row_number for row in filtered.sources] == [1, 3]

        aggregated = await query.run(
            "select count(*) as n, sum((data->>'amount')::numeric) as total "
            f"from document_rows where document_id = '{document.id}'",
            workspace_ids=scope,
        )
        assert aggregated.sources == []
        assert set(aggregated.columns) == {"n", "total"}
        assert aggregated.values[0]["n"] == 3
        assert aggregated.values[0]["total"] is not None

        grouped = await query.run(
            "select data->>'status' as status, count(*) as n from document_rows "
            f"where document_id = '{document.id}' group by 1 order by 1",
            workspace_ids=scope,
        )
        assert grouped.sources == []
        assert {row["status"] for row in grouped.values} == {"CLOSED", "OPEN"}
        empty = await query.run(
            "select count(*) as n from document_rows "
            f"where document_id = '{document.id}' and data->>'status' = 'nope'",
            workspace_ids=scope,
        )
        assert empty.sources == []
        assert empty.values[0]["n"] == 0

        catalogue = await catalogue_reader.queryable_files(workspace_ids=scope)
        assert [entry.filename for entry in catalogue.entries] == ["sales.csv"]
        assert sorted(catalogue.entries[0].columns) == ["amount", "id", "status"]
        assert catalogue.hidden == 0


async def test_the_catalogue_is_scoped_and_the_model_cannot_name_processing_runs(
    pg: Postgres,
) -> None:
    engine, factory = pg
    role = "rls_probe_catalogue"
    async with reader_role(engine, role) as reader:
        async with factory() as session:
            mine, _ = await seed_owner(session, slug="mine", username="mine")
            theirs, _ = await seed_owner(session, slug="theirs", username="theirs")
            mine_document = await add_catalogue_file(
                session, mine, "sales.csv", columns=["id", "status", "amount"]
            )
            await add_catalogue_file(session, theirs, "theirs.csv", columns=["secret"])
            await session.commit()

        query = RowQuery(reader, statement_timeout_ms=5_000, max_result_rows=200)
        catalogue_reader = CatalogueReader(factory)

        catalogue = await catalogue_reader.queryable_files(workspace_ids=(mine,))
        assert [entry.filename for entry in catalogue.entries] == ["sales.csv"]
        assert catalogue.entries[0].columns == ["id", "status", "amount"]
        assert catalogue.entries[0].row_count == 1
        assert catalogue.filenames == {mine_document.id: "sales.csv"}

        other = await catalogue_reader.queryable_files(workspace_ids=(theirs,))
        assert [entry.filename for entry in other.entries] == ["theirs.csv"]

        assert (
            await catalogue_reader.queryable_files(workspace_ids=(mine,), pattern="sales")
        ).entries
        with pytest.raises(RowQueryError, match="may only read"):
            await query.run(
                "select lease_token from processing_runs where document_id = :d",
                workspace_ids=(mine,),
            )


async def test_the_catalogue_omits_deleted_and_unfinished_documents(pg: Postgres) -> None:
    engine, factory = pg
    role = "rls_probe_inflight"
    async with reader_role(engine, role):
        async with factory() as session:
            workspace, _ = await seed_owner(session, slug="mixed", username="mixed")
            now = datetime.now(UTC)
            for name, status, deleted in (
                ("ready.csv", "ready", None),
                ("gone.csv", "ready", now),
                ("inflight.csv", "embedding", None),
            ):
                await add_catalogue_file(
                    session,
                    workspace,
                    name,
                    status=status,
                    row_count=5,
                    deleted_at=deleted,
                )
            await session.commit()

        catalogue = await CatalogueReader(factory).queryable_files(workspace_ids=(workspace,))
        assert [entry.filename for entry in catalogue.entries] == ["ready.csv"]


async def test_the_catalogue_reports_files_it_hid_and_pages_past_them(pg: Postgres) -> None:
    engine, factory = pg
    role = "rls_probe_paging"
    async with reader_role(engine, role):
        async with factory() as session:
            workspace, _ = await seed_owner(session, slug="many", username="many")
            for index in range(5):
                await add_catalogue_file(session, workspace, f"file-{index:02d}.csv")
            await session.commit()

        catalogue_reader = CatalogueReader(factory)

        first = await catalogue_reader.queryable_files(workspace_ids=(workspace,), limit=2)
        assert [entry.filename for entry in first.entries] == [
            "file-00.csv",
            "file-01.csv",
        ]
        assert first.hidden == 3

        second = await catalogue_reader.queryable_files(
            workspace_ids=(workspace,), offset=2, limit=2
        )
        assert [entry.filename for entry in second.entries] == [
            "file-02.csv",
            "file-03.csv",
        ]
        assert second.hidden == 3

        literal = await catalogue_reader.queryable_files(
            workspace_ids=(workspace,), pattern="file-0_"
        )
        assert [entry.filename for entry in literal.entries] == []
        exact = await catalogue_reader.queryable_files(
            workspace_ids=(workspace,), pattern="file-03"
        )
        assert [entry.filename for entry in exact.entries] == ["file-03.csv"]


async def test_a_csv_uploaded_over_http_lands_in_storage_then_rows(pg: Postgres) -> None:
    from tests.document_samples import csv_bytes

    factory, workspace_id, document_id, body, storage, worker = await upload_and_process(
        pg, filename="sales.csv", content=csv_bytes(), media_type="text/csv"
    )
    assert body["detected_media_type"] == "text/csv"
    assert body["status"] == "processing"

    async with factory() as session:
        document = await session.get(Document, document_id)
    assert document is not None
    assert storage.objects[(document.bucket, document.object_key)] == csv_bytes()

    assert await worker.run_once() is True

    async with factory() as session:
        run = await session.scalar(
            select(ProcessingRun).where(ProcessingRun.document_id == document_id)
        )
        rows = (
            await session.scalars(select(DocumentRow).where(DocumentRow.document_id == document_id))
        ).all()
    assert run is not None
    assert run.status == "ready"
    assert run.row_count == 3
    assert run.chunk_count == 0
    assert run.csv_columns == [
        {"sheet": "", "columns": ["id", "status", "amount", "currency"], "rows": 3}
    ]

    assert [row.row_number for row in rows] == [1, 2, 3]
    assert rows[0].data == {
        "id": "1001",
        "status": "OPEN",
        "amount": "1500.00",
        "currency": "USD",
    }

    async with row_query():
        listed = await CatalogueReader(factory).queryable_files(workspace_ids=(workspace_id,))
        assert [entry.filename for entry in listed.entries] == ["sales.csv"]
        assert listed.entries[0].document_id == document_id
        assert sorted(listed.entries[0].columns) == ["amount", "currency", "id", "status"]


async def test_an_xlsx_upload_lands_as_named_sheets_with_visuals(pg: Postgres) -> None:
    from tests.document_samples import xlsx_visual_bytes

    factory, workspace_id, document_id, body, _, worker = await upload_and_process(
        pg,
        filename="visual.xlsx",
        content=xlsx_visual_bytes(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        vision=FakeVisionProvider(),
    )
    assert body["detected_media_type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert body["status"] == "processing"

    assert await worker.run_once() is True

    async with factory() as session:
        run = await session.scalar(
            select(ProcessingRun).where(ProcessingRun.document_id == document_id)
        )
        rows = (
            await session.scalars(
                select(DocumentRow)
                .where(DocumentRow.document_id == document_id)
                .order_by(DocumentRow.row_number)
            )
        ).all()
        images = (
            await session.scalars(
                select(DocumentImage).where(DocumentImage.document_id == document_id)
            )
        ).all()
    assert run is not None
    assert run.status == "ready"
    assert run.row_count == 4
    assert run.chunk_count == 0
    assert run.csv_columns is not None
    assert run.csv_columns[0]["sheet"] == "Data"
    assert run.csv_columns[0]["columns"] == ["Month", "Revenue"]
    assert run.csv_columns[0]["rows"] == 4

    assert [row.sheet for row in rows] == ["Data"] * 4
    assert rows[0].data == {"Month": "Jan", "Revenue": "100"}
    assert sorted(image.ref for image in images) == ["chart-1", "picture-1"]
    assert all(image.described for image in images)

    async with row_query() as catalogue:
        listed = await CatalogueReader(factory).queryable_files(workspace_ids=(workspace_id,))
        assert [entry.filename for entry in listed.entries] == ["visual.xlsx"]
        assert listed.entries[0].sheet == "Data"
        assert "Revenue" in listed.entries[0].columns

        spanning = await catalogue.run(
            "select * from document_rows order by row_number",
            workspace_ids=(workspace_id,),
        )
        assert [row.sheet for row in spanning.sources] == ["Data"] * 4


async def test_a_row_query_is_served_by_the_document_index(pg: Postgres) -> None:
    engine, factory = pg
    async with factory() as session:
        workspace, _ = await seed_owner(session, slug="indexprobe", username="indexprobe-user")
        target = await add_document(
            session, workspace, filename="target.csv", sha256="1" * 64, object_key="target"
        )
        target_run = await add_run(
            session, target, activate=False, csv_columns=["region", "amount"]
        )
        for row_number in range(1, 21):
            session.add(
                DocumentRow(
                    origin_workspace_id=workspace,
                    document_id=target.id,
                    processing_run_id=target_run.id,
                    row_number=row_number,
                    data={"region": f"r{row_number % 7}", "amount": row_number},
                )
            )

        for index in range(5):
            other = await add_document(
                session,
                workspace,
                filename=f"other-{index}.csv",
                sha256=str(index + 2) * 64,
                object_key=f"other-{index}",
            )
            other_run = await add_run(
                session, other, activate=False, csv_columns=["region", "amount"]
            )
            session.add_all(
                DocumentRow(
                    origin_workspace_id=workspace,
                    document_id=other.id,
                    processing_run_id=other_run.id,
                    row_number=row_number,
                    data={"region": "noise", "amount": row_number},
                )
                for row_number in range(1, 1_001)
            )
        await session.commit()

    async with engine.begin() as conn:
        await conn.execute(text("ANALYZE document_rows"))
        plan = await conn.execute(
            text(
                "EXPLAIN (FORMAT JSON) SELECT count(*) FROM document_rows "
                "WHERE document_id = :document_id AND data->>'region' = 'r1'"
            ),
            {"document_id": target.id},
        )
        node = plan.scalar_one()[0]["Plan"]
        methods = _plan_methods(node)

    assert "ix_document_rows_document_sheet" in methods, (
        "the document_id index is no longer part of the plan; a per-file "
        f"row query has fallen back to a scan ({methods})"
    )


def _plan_methods(node: Any) -> set[str]:
    found: set[str] = set()
    pending: list[Any] = [node]
    while pending:
        current = pending.pop()
        if not isinstance(current, dict):
            continue
        for key in ("Index Name", "Node Type"):
            value = current.get(key)
            if isinstance(value, str):
                found.add(value)
        children = current.get("Plans")
        if isinstance(children, list):
            pending.extend(children)
    return found


async def test_the_database_allows_only_one_in_flight_extract_per_document(
    pg: Postgres,
) -> None:
    _, factory = pg
    async with factory() as session:
        workspace_id = uuid4()
        session.add(Workspace(id=workspace_id, slug="index-probe", name="Index probe"))
        await session.flush()
        document = await add_document(
            session,
            workspace_id,
            filename="probe.pdf",
            media_type="application/pdf",
            bucket="raw-documents",
            object_key="probe",
        )
        document_id = document.id
        session.add(pending_run(document_id, workspace_id, "extract", "queued"))
        await session.commit()

        session.add(pending_run(document_id, workspace_id, "extract", "extracting"))
        with pytest.raises(DBAPIError, match="uq_processing_runs_one_active_extract"):
            await session.commit()
        await session.rollback()

        first = await session.scalar(
            select(ProcessingRun).where(
                ProcessingRun.document_id == document_id,
                ProcessingRun.job_kind == "extract",
            )
        )
        assert first is not None
        first.status = "ready"
        await session.commit()
        session.add(pending_run(document_id, workspace_id, "extract", "queued"))
        await session.commit()


class VectorCorpus(NamedTuple):
    factory: async_sessionmaker[AsyncSession]
    settings: Settings
    workspace: Workspace
    elsewhere: Workspace
    document: Document
    run_id: UUID
    retriever: ContextRetriever


@pytest_asyncio.fixture
async def vector_corpus(pg: Postgres) -> AsyncIterator[VectorCorpus]:
    engine, factory = pg
    settings = postgres_settings()
    extractor = FakeExtractor(
        chunk_texts=["Alpha body paragraph.", "Beta body paragraph."],
    )
    worker = build_worker(factory, settings, extractor=extractor)
    run_id, lease_token = uuid4(), uuid4()

    async with factory() as session:
        user = User(username="vectors", password_hash=hash_password("pw-12345678"))
        workspace = Workspace(slug="vectors", name="Vectors")
        elsewhere = Workspace(slug="elsewhere", name="Elsewhere")
        session.add_all([user, workspace, elsewhere])
        await session.flush()
        document = await seed_worker_document(
            session,
            workspace.id,
            run_id=run_id,
            lease_token=lease_token,
            pipeline_version=settings.pipeline_version,
        )
        await session.commit()

    assert await persist_chunks(worker, extractor, document, run_id, lease_token)

    async with factory() as session:
        claimed = await session.get(ProcessingRun, run_id)
    assert claimed is not None
    await worker._process_embeddings(claimed, lease_token)

    retriever = ContextRetriever(settings, engine, embedding_client=mock_embedding_client(settings))
    try:
        yield VectorCorpus(factory, settings, workspace, elsewhere, document, run_id, retriever)
    finally:
        await retriever.aclose()


async def test_embeddings_are_indexed_and_activated_in_postgres(
    vector_corpus: VectorCorpus,
) -> None:
    factory, _, _, _, document, run_id, _ = vector_corpus
    async with factory() as session:
        active = await session.get(Document, document.id)
        vectors = (
            await session.scalars(
                select(ChunkEmbedding).where(ChunkEmbedding.processing_run_id == run_id)
            )
        ).all()
    assert active is not None
    assert active.active_processing_run_id == run_id, "activation ran"
    assert len(vectors) == 2
    assert all(vector.status == EMBEDDING_INDEXED for vector in vectors)

    async with factory() as session:
        installed = await session.scalar(
            text("SELECT 1 FROM pg_indexes WHERE indexname = 'ix_chunk_embeddings_hnsw'")
        )
    assert installed == 1, "the HNSW index backs the ordering"


async def test_vector_search_serves_only_the_active_scoped_run(
    vector_corpus: VectorCorpus,
) -> None:
    _, _, workspace, elsewhere, _, _, retriever = vector_corpus
    sources = await retriever.retrieve("alpha", [workspace.id], 5)
    assert {source.text for source in sources} == {
        "Alpha body paragraph.",
        "Beta body paragraph.",
    }
    assert all(source.score == pytest.approx(1.0) for source in sources), (
        "identical vectors sit at cosine distance zero"
    )
    assert all(source.workspace_id == workspace.id for source in sources)

    elsewhere_sources = await retriever.retrieve("alpha", [elsewhere.id], 5)
    assert elsewhere_sources == [], "a workspace without the link sees nothing"


async def test_vector_search_scopes_to_a_document(vector_corpus: VectorCorpus) -> None:
    factory, settings, workspace, _, document, run_id, retriever = vector_corpus
    other_text = "Other document paragraph."
    async with factory() as session, session.begin():
        other = await add_document(
            session,
            workspace.id,
            filename="other.pdf",
            media_type="application/pdf",
            size_bytes=1024,
            sha256="b" * 64,
            bucket="raw-documents",
            object_key=f"workspaces/{workspace.id}/objects/{uuid4()}",
        )
        other_run = await add_run(
            session,
            other,
            status=RUN_READY,
            pipeline_version=settings.pipeline_version,
            chunk_count=1,
            embedded_chunk_count=1,
            embedding_profile=settings.embedding_profile,
            embedding_model=settings.embedding_model,
            embedding_dimensions=settings.embedding_dimensions,
        )
        await add_indexed_chunk(
            session,
            settings=settings,
            workspace_id=workspace.id,
            document_id=other.id,
            run_id=other_run.id,
            text=other_text,
            section="Other",
        )
    await copy_embedding(factory, source_run=run_id, target_run=other_run.id)

    scoped = await retriever.retrieve("alpha", [workspace.id], 5, document_id=document.id)
    assert all(source.document_id == document.id for source in scoped)
    assert other_text not in {source.text for source in scoped}

    other_scoped = await retriever.retrieve("alpha", [workspace.id], 5, document_id=other.id)
    assert {source.text for source in other_scoped} == {other_text}


async def test_vector_search_excludes_superseded_runs(vector_corpus: VectorCorpus) -> None:
    factory, settings, workspace, _, document, run_id, retriever = vector_corpus
    stale_text = "Stale superseded text."
    async with factory() as session, session.begin():
        stale_run = await add_run(
            session,
            document,
            status=RUN_READY,
            pipeline_version=settings.pipeline_version,
            activate=False,
        )
        await add_indexed_chunk(
            session,
            settings=settings,
            workspace_id=workspace.id,
            document_id=document.id,
            run_id=stale_run.id,
            text=stale_text,
            ordinal=9,
            page=2,
        )
    await copy_embedding(factory, source_run=run_id, target_run=stale_run.id)

    sources = await retriever.retrieve("stale", [workspace.id], 5)
    assert all(source.text != stale_text for source in sources), (
        "the active-run join is what excludes a superseded run's vectors"
    )


async def test_text_search_matches_literals_under_postgres(pg: Postgres) -> None:
    engine, factory = pg
    settings = postgres_settings()
    workspace_id = uuid4()
    texts = [
        "Invoice INV-2024-001 was settled in March.",
        "Invoice INV-2024-002 is still overdue.",
    ]
    async with factory() as session:
        session.add(Workspace(id=workspace_id, slug="text-search", name="Text search"))
        await session.flush()
        document = await add_document(
            session,
            workspace_id,
            filename="invoices.pdf",
            media_type="application/pdf",
            size_bytes=1024,
            sha256="c" * 64,
            bucket="raw-documents",
            object_key=f"workspaces/{workspace_id}/objects/{uuid4()}",
        )
        run = await add_run(
            session, document, status=RUN_READY, pipeline_version=settings.pipeline_version
        )
        for ordinal, chunk_text in enumerate(texts):
            session.add(
                DocumentChunk(
                    origin_workspace_id=workspace_id,
                    document_id=document.id,
                    processing_run_id=run.id,
                    ordinal=ordinal,
                    text=chunk_text,
                    token_count=len(chunk_text.split()),
                    content_hash=hashlib.sha256(chunk_text.encode()).hexdigest(),
                    section_path=["Billing"],
                    section_key=encode_section_key(["Billing"]),
                    is_heading_only=False,
                    page_numbers=[ordinal + 1],
                )
            )
        await session.commit()

    retriever = ContextRetriever(settings, engine)
    try:
        matches = await retriever.search_text("INV-2024-001", [workspace_id], 10)
        assert [source.text for source in matches] == [texts[0]]

        lowered = await retriever.search_text("invoice inv-2024-001", [workspace_id], 10)
        assert [source.text for source in lowered] == [texts[0]]

        if not await retriever._has_bm25():
            pytest.skip("pg_search BM25 index is not available")

        terms = await retriever.search_text("settled March", [workspace_id], 10)
        assert [source.text for source in terms] == [texts[0]]

        assert await retriever.search_text("%", [workspace_id], 10) == []
        assert await retriever.search_text("INV-2024-001", [uuid4()], 10) == []
    finally:
        await retriever.aclose()


async def test_bitemporal_as_of_vector_and_text_search_under_postgres(
    vector_corpus: VectorCorpus,
) -> None:
    factory, settings, workspace, _, seed_doc, seed_run_id, retriever = vector_corpus
    ws_id = workspace.id

    async def _seed_version(
        session: AsyncSession,
        *,
        filename: str,
        sha_char: str,
        body: str,
        effective_date: str | None,
    ) -> tuple[Document, ProcessingRun]:
        doc = await add_document(
            session,
            ws_id,
            filename=filename,
            media_type="application/pdf",
            size_bytes=512,
            sha256=sha_char * 64,
            bucket="raw-documents",
            object_key=f"workspaces/{ws_id}/objects/{uuid4()}",
        )
        run = await add_run(
            session,
            doc,
            status=RUN_READY,
            pipeline_version=settings.pipeline_version,
            chunk_count=1,
            embedded_chunk_count=1,
            embedding_profile=settings.embedding_profile,
            embedding_model=settings.embedding_model,
            embedding_dimensions=settings.embedding_dimensions,
        )
        await add_indexed_chunk(
            session,
            settings=settings,
            workspace_id=ws_id,
            document_id=doc.id,
            run_id=run.id,
            text=body,
            section="Policy",
        )
        if effective_date is not None:
            session.add(
                DocumentProfile(
                    document_id=doc.id,
                    processing_run_id=run.id,
                    title=filename,
                    effective_date=effective_date,
                )
            )
        return doc, run

    async with factory() as session, session.begin():
        v1, run1 = await _seed_version(
            session,
            filename="policy-v1.pdf",
            sha_char="1",
            body="BitemporalPolicy clause version 1.",
            effective_date="2026-06-28",
        )
        v2, run2 = await _seed_version(
            session,
            filename="policy-v2.pdf",
            sha_char="2",
            body="BitemporalPolicy clause version 2.",
            effective_date="2026-07-02",
        )
        v3, run3 = await _seed_version(
            session,
            filename="policy-v3.pdf",
            sha_char="3",
            body="BitemporalPolicy clause version 3.",
            effective_date="2026-07-07",
        )
        future_ungrouped, run_future = await _seed_version(
            session,
            filename="future-memo.pdf",
            sha_char="4",
            body="BitemporalPolicy future ungrouped memo.",
            effective_date="2026-07-10",
        )
        await session.flush()
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v2.id,
            older_document_id=v1.id,
            relation_kind="supersedes",
            commit=False,
        )
        await link_document_versions(
            session,
            workspace_id=ws_id,
            newer_document_id=v3.id,
            older_document_id=v2.id,
            relation_kind="supersedes",
            commit=False,
        )

    for target_run in (run1, run2, run3, run_future):
        await copy_embedding(factory, source_run=seed_run_id, target_run=target_run.id)

    # Point-in-time vector search at 2026-07-05: V2 active, V1 retired, V3 & future_ungrouped future
    at_july_5 = await retriever.retrieve(
        "BitemporalPolicy",
        [ws_id],
        10,
        as_of=date(2026, 7, 5),
    )
    july_5_ids = {s.document_id for s in at_july_5 if s.document_id != seed_doc.id}
    assert july_5_ids == {v2.id}
    v2_hit = next(s for s in at_july_5 if s.document_id == v2.id)
    assert v2_hit.temporal_status == "ACTIVE @ 2026-07-05"
    assert v2_hit.valid_from == date(2026, 7, 2)
    assert v2_hit.valid_to == date(2026, 7, 7)

    # Exact transition boundary 2026-07-02 excludes V1 (valid_to == 2026-07-02) and includes V2
    at_boundary = await retriever.retrieve(
        "BitemporalPolicy",
        [ws_id],
        10,
        as_of=date(2026, 7, 2),
    )
    assert {s.document_id for s in at_boundary if s.document_id != seed_doc.id} == {v2.id}

    # Before V1 existed: 0 policy versions match
    before_v1 = await retriever.retrieve(
        "BitemporalPolicy",
        [ws_id],
        10,
        as_of=date(2026, 6, 1),
    )
    assert {s.document_id for s in before_v1 if s.document_id != seed_doc.id} == set()

    # On 2026-07-10: V3 is active and future_ungrouped is now visible; V1 & V2 stay retired
    at_july_10 = await retriever.retrieve(
        "BitemporalPolicy",
        [ws_id],
        10,
        as_of=date(2026, 7, 10),
    )
    assert {s.document_id for s in at_july_10 if s.document_id != seed_doc.id} == {
        v3.id,
        future_ungrouped.id,
    }

    # Default search (no as_of) keeps legacy behavior: latest V3 + ungrouped doc
    default_hits = await retriever.retrieve("BitemporalPolicy", [ws_id], 10)
    assert {s.document_id for s in default_hits if s.document_id != seed_doc.id} == {
        v3.id,
        future_ungrouped.id,
    }

    # Text search with as_of under Postgres matches ONLY V2
    text_hits = await retriever.search_text(
        "BitemporalPolicy",
        [ws_id],
        10,
        as_of=date(2026, 7, 5),
    )
    assert [s.document_id for s in text_hits] == [v2.id]
    assert text_hits[0].temporal_status == "ACTIVE @ 2026-07-05"
