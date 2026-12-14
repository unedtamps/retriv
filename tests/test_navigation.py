import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.db.models import (
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentWorkspace,
    ProcessingRun,
)
from app.db.session import Base
from app.retrieval.format import format_outline
from app.retrieval.navigation import (
    DocumentNavigator,
    DocumentNotFound,
    DocumentNotNavigable,
    DocumentOutline,
    OutlineSection,
)
from app.sections import encode_section_key
from tests.conftest import SeededEntities

PENDING = "pending"


def make_settings() -> Settings:
    return Settings(
        environment="test",
        database_url="sqlite+aiosqlite://",
        embedding_api_key=SecretStr("embedding-api-key-for-tests-0123456789"),
        embedding_dimensions=2,
        embedding_profile="test-profile",
        embedding_model="test-embedding-model",
    )


@dataclass(frozen=True)
class Seeded:
    workspace_id: UUID
    document_id: UUID


async def seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    count: int = 5,
    tokens: int = 10,
    media_type: str = "application/pdf",
    filename: str = "regulations.pdf",
    deleted_at: datetime | None = None,
    indexed: bool = True,
    mismatched_embedding_hash_at: int | None = None,
    corrupt_text_at: int | None = None,
    section_paths: Sequence[Sequence[str]] | None = None,
) -> Seeded:
    workspace_id = uuid4()
    document_id = uuid4()
    async with factory() as session:
        document = Document(
            id=document_id,
            origin_workspace_id=workspace_id,
            original_filename=filename,
            detected_media_type=media_type,
            size_bytes=10,
            sha256=uuid4().hex * 2,
            bucket="raw-documents",
            object_key=f"raw-documents/{uuid4()}",
            created_by_user_id=uuid4(),
            deleted_at=deleted_at,
        )
        session.add(document)
        await session.flush()
        session.add(
            DocumentWorkspace(
                workspace_id=workspace_id,
                document_id=document.id,
                filename=filename,
                created_by_user_id=uuid4(),
                deleted_at=deleted_at,
            )
        )

        run = ProcessingRun(
            document_id=document_id,
            origin_workspace_id=workspace_id,
            job_kind="extract",
            pipeline_version="test",
            status="ready",
        )
        session.add(run)
        await session.flush()
        document.id = document_id
        document.active_processing_run_id = run.id

        for ordinal in range(count):
            text = f"Provision {ordinal} of the article."
            digest = hashlib.sha256(text.encode()).hexdigest()
            if corrupt_text_at == ordinal:
                text = f"Provision {ordinal}, edited in place."
            path = (
                list(section_paths[ordinal])
                if section_paths is not None
                else [f"Article {ordinal // 3}:"]
            )
            chunk = DocumentChunk(
                origin_workspace_id=workspace_id,
                document_id=document_id,
                processing_run_id=run.id,
                ordinal=ordinal,
                text=text,
                token_count=tokens,
                section_path=path,
                section_key=encode_section_key(path),
                is_heading_only=ordinal % 3 == 2,
                page_numbers=[ordinal + 1],
                content_hash=digest,
            )
            session.add(chunk)
            await session.flush()
            session.add(
                ChunkEmbedding(
                    chunk_id=chunk.id,
                    origin_workspace_id=workspace_id,
                    document_id=document_id,
                    processing_run_id=run.id,
                    embedding_profile="test-profile",
                    model="test-embedding-model",
                    dimensions=2,
                    status="indexed" if indexed else PENDING,
                    content_hash=(
                        digest
                        if mismatched_embedding_hash_at != ordinal
                        else hashlib.sha256(b"different").hexdigest()
                    ),
                )
            )
        await session.commit()
    return Seeded(workspace_id=workspace_id, document_id=document_id)


@dataclass(frozen=True)
class Env:
    navigator: DocumentNavigator
    seeded: Seeded
    factory: async_sessionmaker[AsyncSession]
    engine: AsyncEngine

    async def read(self, **kwargs: Any) -> Any:
        options: dict[str, Any] = {
            "document_id": self.seeded.document_id,
            "workspace_ids": [self.seeded.workspace_id],
        }
        options.update(kwargs)
        return await self.navigator.read_window(**options)


async def seeded_navigator(settings: Settings, **seed_kwargs: Any) -> Env:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    seeded = await seed(factory, **seed_kwargs)
    return Env(
        navigator=DocumentNavigator(settings, factory),
        seeded=seeded,
        factory=factory,
        engine=engine,
    )


async def test_a_window_reads_forward_from_the_requested_ordinal() -> None:
    env = await seeded_navigator(make_settings(), count=10)

    window = await env.read(start_ordinal=3)

    assert [source.ordinal for source in window.sources] == [3, 4, 5, 6, 7, 8, 9]
    assert window.total == 10
    assert window.next_ordinal is None, "the window reached the end of the document"
    assert window.sources[0].text == "Provision 3 of the article."


async def test_a_truncated_window_reports_where_to_resume() -> None:
    env = await seeded_navigator(make_settings(), count=20)

    window = await env.read(limit=5)

    assert len(window.sources) == 5
    assert window.total == 20
    assert window.next_ordinal == 5


async def test_the_token_budget_bounds_the_window_not_the_count() -> None:
    settings = make_settings().model_copy(update={"navigation_token_budget": 100})
    env = await seeded_navigator(settings, count=20, tokens=30)

    window = await env.read(limit=50)

    assert len(window.sources) == 3, "100 tokens at 30 each admits three"
    assert sum(source.token_count for source in window.sources) <= 100
    assert window.next_ordinal == 3


async def test_a_window_always_advances_even_over_budget() -> None:
    settings = make_settings().model_copy(update={"navigation_token_budget": 500})
    env = await seeded_navigator(settings, count=4, tokens=900)

    window = await env.read()

    assert len(window.sources) == 1, "one chunk over budget is still returned"
    assert window.sources[0].token_count > settings.navigation_token_budget
    assert window.next_ordinal == 1, "the caller can still make progress"


async def test_a_document_outside_the_scope_is_not_readable() -> None:
    env = await seeded_navigator(make_settings())

    with pytest.raises(DocumentNotFound):
        await env.read(workspace_ids=[uuid4()])


async def test_a_deleted_document_is_not_readable() -> None:
    env = await seeded_navigator(make_settings(), deleted_at=datetime(2026, 1, 1, tzinfo=UTC))

    with pytest.raises(DocumentNotFound):
        await env.read()


async def test_a_csv_is_refused_with_the_tool_that_can_read_it() -> None:
    env = await seeded_navigator(make_settings(), media_type="text/csv", filename="ledger.csv")

    with pytest.raises(DocumentNotNavigable, match="query_rows"):
        await env.read()


async def test_an_unindexed_embedding_is_not_returned_as_text() -> None:
    env = await seeded_navigator(make_settings(), count=4, indexed=False)

    window = await env.read()

    assert window.sources == []


async def test_a_chunk_whose_text_was_edited_is_refused() -> None:
    env = await seeded_navigator(make_settings(), count=4, corrupt_text_at=1)

    with pytest.raises(DocumentNotFound):
        await env.read()


async def test_a_stale_embedding_hash_filters_the_chunk_out() -> None:
    env = await seeded_navigator(make_settings(), count=4, mismatched_embedding_hash_at=1)

    window = await env.read()

    assert [source.ordinal for source in window.sources] == [0, 2, 3]


async def test_a_superseded_run_is_not_read() -> None:
    env = await seeded_navigator(make_settings(), count=4)
    async with env.factory() as session:
        document = await session.get(Document, env.seeded.document_id)
        assert document is not None
        document.active_processing_run_id = uuid4()
        await session.commit()

    window = await env.read()

    assert window.sources == []
    assert window.total == 0


async def test_an_empty_scope_is_refused() -> None:
    env = await seeded_navigator(make_settings())

    with pytest.raises(DocumentNotFound):
        await env.read(workspace_ids=[])


async def test_a_duplicated_scope_is_refused() -> None:
    env = await seeded_navigator(make_settings())
    duplicated = [env.seeded.workspace_id, env.seeded.workspace_id]

    with pytest.raises(DocumentNotFound):
        await env.read(workspace_ids=duplicated)


async def test_a_window_preserves_heading_flags_and_section_paths() -> None:
    env = await seeded_navigator(make_settings(), count=6)

    window = await env.read()

    assert [source.ordinal for source in window.sources] == [0, 1, 2, 3, 4, 5]
    assert [source.is_heading_only for source in window.sources] == [
        False,
        False,
        True,
        False,
        False,
        True,
    ]
    assert window.sources[0].section_path == ["Article 0:"]
    assert window.sources[0].section_key == encode_section_key(["Article 0:"])
    assert all(source.score == 1.0 for source in window.sources), "positioned, not ranked"


async def test_a_document_with_no_active_run_is_not_readable() -> None:
    env = await seeded_navigator(make_settings(), count=2)
    async with env.factory() as session:
        document = await session.get(Document, env.seeded.document_id)
        assert document is not None
        document.active_processing_run_id = None
        await session.commit()

    with pytest.raises(DocumentNotFound):
        await env.read()


async def test_an_outline_lists_sections_with_their_first_ordinal_and_page() -> None:
    env = await seeded_navigator(make_settings(), count=9)

    outline = await env.navigator.outline(
        document_id=env.seeded.document_id,
        workspace_ids=[env.seeded.workspace_id],
    )

    assert [section.section_key for section in outline.sections] == [
        encode_section_key(["Article 0:"]),
        encode_section_key(["Article 1:"]),
        encode_section_key(["Article 2:"]),
    ]
    assert [section.ordinal for section in outline.sections] == [0, 3, 6]
    assert [section.page for section in outline.sections] == [1, 4, 7]
    assert [section.chunks for section in outline.sections] == [3, 3, 3]
    assert outline.total_chunks == 9
    assert outline.page_count == 9
    assert outline.section_count == 3
    assert outline.truncated is False
    await env.engine.dispose()


async def test_an_outline_says_when_a_document_has_no_headings() -> None:
    env = await seeded_navigator(make_settings(), count=3, section_paths=[[], [], []])

    outline = await env.navigator.outline(
        document_id=env.seeded.document_id,
        workspace_ids=[env.seeded.workspace_id],
    )

    assert outline.has_headings is False
    assert outline.sections == []
    assert outline.section_count == 0
    assert outline.total_chunks == 3
    await env.engine.dispose()


async def test_an_outline_is_capped_by_the_callers_limit() -> None:
    env = await seeded_navigator(make_settings(), count=12)

    outline = await env.navigator.outline(
        document_id=env.seeded.document_id,
        workspace_ids=[env.seeded.workspace_id],
        limit=2,
    )

    assert len(outline.sections) == 2
    assert outline.section_count == 4
    assert outline.truncated is True
    await env.engine.dispose()


async def test_a_csv_has_no_outline_and_the_error_names_query_rows() -> None:
    env = await seeded_navigator(make_settings(), media_type="text/csv")

    with pytest.raises(DocumentNotNavigable, match="query_rows"):
        await env.navigator.outline(
            document_id=env.seeded.document_id,
            workspace_ids=[env.seeded.workspace_id],
        )
    await env.engine.dispose()


async def test_an_outline_outside_the_scope_is_not_readable() -> None:
    env = await seeded_navigator(make_settings())

    with pytest.raises(DocumentNotFound):
        await env.navigator.outline(
            document_id=env.seeded.document_id,
            workspace_ids=[uuid4()],
        )
    await env.engine.dispose()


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


def test_the_outline_formatter_indents_nested_sections_and_says_what_is_hidden() -> None:
    outline = DocumentOutline(
        filename="manual.pdf",
        document_id=uuid4(),
        sections=[
            OutlineSection("a", ["1. Introduction"], 0, 1, 4),
            OutlineSection("b", ["2. Methods"], 12, 5, 6),
            OutlineSection("c", ["2. Methods", "2.1 Open tendering"], 15, 6, 3),
        ],
        section_count=4,
        total_chunks=40,
        page_count=9,
        truncated=True,
    )

    body = format_outline(outline)

    assert "  1. Introduction  [ordinal 0, page 1, 4 chunk(s)]" in body
    assert "  2. Methods  [ordinal 12, page 5, 6 chunk(s)]" in body
    assert "    2.1 Open tendering  [ordinal 15, page 6, 3 chunk(s)]" in body
    assert "showing 3 of 4 sections" in body


def test_the_outline_formatter_points_at_reading_order_when_there_are_no_headings() -> None:
    outline = DocumentOutline(
        filename="scan.pdf",
        document_id=uuid4(),
        sections=[],
        section_count=0,
        total_chunks=7,
        page_count=0,
        truncated=False,
    )

    body = format_outline(outline)

    assert "No section headings" in body
    assert "read_document" in body
