from __future__ import annotations

from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatTurn
from app.agents.context import (
    DEFAULT_HISTORY_TOKEN_BUDGET,
    MIN_RECENT_MESSAGES,
    build_session_context,
    build_session_context_parts,
    estimate_tokens,
    maybe_compact_session_summary,
    merge_referenced_docs,
)
from app.agents.model_settings import AgentModelConfig
from app.agents.sessions import append_session_message
from app.db.models import (
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_USER,
    AgentMessage,
    AgentSession,
)
from tests.conftest import SeededEntities
from tests.test_agent import FakeChatProvider


def _source(document_id: str, filename: str, workspace_id: str = "ws-1") -> dict[str, str]:
    return {"document_id": document_id, "workspace_id": workspace_id, "filename": filename}


def _message(
    seq: int, *, role: str = AGENT_MESSAGE_USER, content: str | None = None
) -> AgentMessage:
    return AgentMessage(
        id=uuid4(),
        session_id=uuid4(),
        seq=seq,
        role=role,
        content=content if content is not None else f"Turn {seq}: " + ("detail " * 20),
    )


def _session(
    *,
    summary: str | None = None,
    summary_through_seq: int = 0,
    referenced_docs: list[dict[str, str]] | None = None,
) -> AgentSession:
    return AgentSession(
        user_id=uuid4(),
        title="Cache stability",
        summary=summary,
        summary_through_seq=summary_through_seq,
        referenced_docs=referenced_docs or [],
    )


def test_estimate_tokens_uses_tightened_ratio() -> None:
    assert estimate_tokens("") == 0
    # (len + 2) // 3, never below 1 for non-empty text.
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 2
    assert estimate_tokens("a" * 100) == 34
    assert estimate_tokens("a" * 320) == (320 + 2) // 3
    # UUID-shaped text: 36 characters -> 12 tokens instead of the old 9.
    assert estimate_tokens(str(uuid4())) == (36 + 2) // 3


def test_merge_referenced_docs_preserves_stable_append_order() -> None:
    existing = [_source("doc-1", "first.pdf"), _source("doc-2", "second.pdf")]

    merged = merge_referenced_docs(
        existing,
        [
            _source("doc-2", "second-renamed.pdf"),
            _source("doc-3", "third.pdf"),
        ],
    )

    assert [entry["document_id"] for entry in merged] == ["doc-1", "doc-2", "doc-3"]
    assert merged[1]["filename"] == "second-renamed.pdf"
    assert merged[2]["filename"] == "third.pdf"


def test_merge_referenced_docs_does_not_reorder_on_recite() -> None:
    existing = [_source("doc-1", "first.pdf"), _source("doc-2", "second.pdf")]

    merged = merge_referenced_docs(existing, [_source("doc-1", "first.pdf")])

    assert [entry["document_id"] for entry in merged] == ["doc-1", "doc-2"]


def test_merge_referenced_docs_keeps_most_recent_when_over_max_docs() -> None:
    existing = [_source(f"doc-{i}", f"doc-{i}.pdf") for i in range(1, 4)]

    merged = merge_referenced_docs(
        existing,
        [_source("doc-4", "doc-4.pdf"), _source("doc-5", "doc-5.pdf")],
        max_docs=4,
    )

    assert [entry["document_id"] for entry in merged] == ["doc-2", "doc-3", "doc-4", "doc-5"]


def test_build_session_context_parts_excludes_summarised_turns() -> None:
    messages = [_message(seq) for seq in range(1, 13)]
    session = _session(
        summary="Turns 1-4 discussed revenue.",
        summary_through_seq=4,
        referenced_docs=[_source("doc-9", "annual-report.pdf")],
    )

    parts = build_session_context_parts(session, messages)

    assert len(parts.history) == 8
    assert all(
        item["content"].startswith(f"Turn {seq}:")
        for seq, item in enumerate(parts.history, start=5)
    )
    assert parts.summary_prompt is not None
    assert parts.summary_prompt.startswith("Earlier conversation summary")
    assert "Turns 1-4 discussed revenue." in parts.summary_prompt
    assert parts.turn_context is not None
    assert "- annual-report.pdf (document_id=doc-9)" in parts.turn_context
    assert "workspace_id" not in parts.turn_context
    # Summaries are billed once, not twice: no summarised turn leaks into history.
    assert all("Turn 1:" not in item["content"] for item in parts.history)


def test_build_session_context_parts_keeps_min_recent_messages_guard() -> None:
    messages = [_message(seq) for seq in range(1, 11)]
    session = _session(summary="Everything compacted.", summary_through_seq=8)

    parts = build_session_context_parts(session, messages)

    assert len(parts.history) >= MIN_RECENT_MESSAGES
    assert parts.history[-1]["content"].startswith("Turn 10:")


def test_build_session_context_parts_history_is_stable_across_turns() -> None:
    messages = [_message(seq) for seq in range(1, 13)]
    session = _session(summary="Stable epoch summary.", summary_through_seq=4)

    first = build_session_context_parts(session, messages)
    later = build_session_context_parts(
        session,
        [*messages, _message(13), _message(14, role=AGENT_MESSAGE_ASSISTANT)],
    )

    # The prefix is append-only, so a gateway prefix cache stays warm.
    assert later.history[: len(first.history)] == first.history
    assert len(later.history) == len(first.history) + 2
    assert later.summary_prompt == first.summary_prompt


def test_build_session_context_combines_blocks_in_order() -> None:
    messages = [_message(seq) for seq in range(1, 9)]
    session = _session(
        summary="Earlier facts.",
        summary_through_seq=2,
        referenced_docs=[_source("doc-1", "deck.pdf")],
    )

    history, preamble = build_session_context(session, messages, token_budget=10_000)

    assert history == build_session_context_parts(session, messages).history
    assert preamble is not None
    summary_index = preamble.index("Earlier conversation summary")
    docs_index = preamble.index("Recently referenced documents")
    assert summary_index < docs_index
    assert "deck.pdf" in preamble


async def test_maybe_compact_session_summary_uses_compaction_session_key(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as db:
        row = AgentSession(user_id=entities.user.id, title="Compaction key", referenced_docs=[])
        db.add(row)
        await db.flush()
        for seq in range(1, 25):
            await append_session_message(
                db,
                agent_session=row,
                role=AGENT_MESSAGE_USER if seq % 2 == 1 else AGENT_MESSAGE_ASSISTANT,
                content=f"Turn {seq}: " + ("detailed analysis " * 25),
                commit=False,
            )
        await db.commit()
        session_id = row.id

    provider = FakeChatProvider([ChatTurn(content="- Compacted facts.", tool_calls=[])])
    seen_session_ids: list[str] = []

    def factory(_config: AgentModelConfig, session_key: str) -> FakeChatProvider:
        seen_session_ids.append(session_key)
        return provider

    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=AgentModelConfig(
            provider="custom",
            base_url="https://models.example/v1",
            api_key="test-key",
            model="test-model",
        ),
        provider_factory=factory,
    )

    assert compacted is True
    assert seen_session_ids == [f"{session_id}:compaction"]
    assert provider.closed is True
    assert DEFAULT_HISTORY_TOKEN_BUDGET > 0


async def test_maybe_compact_skips_short_sessions_to_preserve_prefix_cache(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as db:
        row = AgentSession(user_id=entities.user.id, title="Moderate chat", referenced_docs=[])
        db.add(row)
        await db.flush()
        for seq in range(1, 17):
            await append_session_message(
                db,
                agent_session=row,
                role=AGENT_MESSAGE_USER if seq % 2 == 1 else AGENT_MESSAGE_ASSISTANT,
                content=f"Turn {seq}: " + ("detailed analysis " * 20),
                commit=False,
            )
        await db.commit()
        session_id = row.id

    called = False

    def factory(_config: AgentModelConfig, _session_key: str) -> FakeChatProvider:
        nonlocal called
        called = True
        return FakeChatProvider([ChatTurn(content="- Should not run.", tool_calls=[])])

    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=AgentModelConfig(
            provider="custom",
            base_url="https://models.example/v1",
            api_key="test-key",
            model="test-model",
        ),
        provider_factory=factory,
    )

    assert compacted is False
    assert called is False


async def test_maybe_compact_skips_many_tiny_messages_below_token_floor(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as db:
        row = AgentSession(user_id=entities.user.id, title="Short banter", referenced_docs=[])
        db.add(row)
        await db.flush()
        for seq in range(1, 29):
            await append_session_message(
                db,
                agent_session=row,
                role=AGENT_MESSAGE_USER if seq % 2 == 1 else AGENT_MESSAGE_ASSISTANT,
                content=f"ok {seq}",
                commit=False,
            )
        await db.commit()
        session_id = row.id

    called = False

    def factory(_config: AgentModelConfig, _session_key: str) -> FakeChatProvider:
        nonlocal called
        called = True
        return FakeChatProvider([ChatTurn(content="- Should not run.", tool_calls=[])])

    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=AgentModelConfig(
            provider="custom",
            base_url="https://models.example/v1",
            api_key="test-key",
            model="test-model",
        ),
        provider_factory=factory,
    )

    assert compacted is False
    assert called is False


async def test_maybe_compact_triggers_by_token_threshold_on_long_turns(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    async with db_session_factory() as db:
        row = AgentSession(user_id=entities.user.id, title="Deep research", referenced_docs=[])
        db.add(row)
        await db.flush()
        # 16 messages total -> 8 older messages (< 16 count threshold) but > 8,000 tokens.
        for seq in range(1, 17):
            await append_session_message(
                db,
                agent_session=row,
                role=AGENT_MESSAGE_USER if seq % 2 == 1 else AGENT_MESSAGE_ASSISTANT,
                content=f"Turn {seq}: " + ("comprehensive financial analysis " * 110),
                commit=False,
            )
        await db.commit()
        session_id = row.id

    provider = FakeChatProvider([ChatTurn(content="- Summarized deep research.", tool_calls=[])])
    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=AgentModelConfig(
            provider="custom",
            base_url="https://models.example/v1",
            api_key="test-key",
            model="test-model",
        ),
        provider_factory=lambda _c, _s: provider,
    )

    assert compacted is True
