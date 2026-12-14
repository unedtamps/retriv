from __future__ import annotations

from uuid import UUID, uuid4

import pytest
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
from tests.helpers import make_referenced_doc
from tests.test_agent import FakeChatProvider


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


def _config() -> AgentModelConfig:
    return AgentModelConfig(
        provider="custom",
        base_url="https://models.example/v1",
        api_key="test-key",
        model="test-model",
    )


async def _seed_session(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    *,
    title: str,
    messages: int,
    content: str,
) -> UUID:
    """Persist a session with ``messages`` alternating user/assistant turns."""
    async with db_session_factory() as db:
        row = AgentSession(user_id=entities.user.id, title=title, referenced_docs=[])
        db.add(row)
        await db.flush()
        for seq in range(1, messages + 1):
            await append_session_message(
                db,
                agent_session=row,
                role=AGENT_MESSAGE_USER if seq % 2 == 1 else AGENT_MESSAGE_ASSISTANT,
                content=content.format(seq=seq),
                commit=False,
            )
        await db.commit()
        return row.id


async def _compact(
    db_session_factory: async_sessionmaker[AsyncSession],
    session_id: UUID,
    provider: FakeChatProvider,
) -> bool:
    return await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=_config(),
        provider_factory=lambda _config, _session: provider,
    )


async def _assert_not_compacted(
    db_session_factory: async_sessionmaker[AsyncSession],
    session_id: UUID,
) -> None:
    """A skipped compaction must not even build a provider."""

    def factory(_config: AgentModelConfig, _session: str) -> FakeChatProvider:
        raise AssertionError("compaction provider should not be built")

    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=_config(),
        provider_factory=factory,
    )
    assert compacted is False


def test_estimate_tokens_uses_tightened_ratio() -> None:
    assert estimate_tokens("") == 0
    # (len + 2) // 3, never below 1 for non-empty text.
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 2
    assert estimate_tokens("a" * 100) == 34
    assert estimate_tokens("a" * 320) == (320 + 2) // 3
    # UUID-shaped text: 36 characters -> 12 tokens instead of the old 9.
    assert estimate_tokens(str(uuid4())) == (36 + 2) // 3


def test_merge_referenced_docs_keeps_stable_order_and_caps_recent_docs() -> None:
    existing = [
        make_referenced_doc("doc-1", "first.pdf"),
        make_referenced_doc("doc-2", "second.pdf"),
    ]

    # Existing entries keep their position; a re-cited doc is renamed in place.
    merged = merge_referenced_docs(
        existing,
        [
            make_referenced_doc("doc-2", "second-renamed.pdf"),
            make_referenced_doc("doc-3", "third.pdf"),
        ],
    )
    assert [entry["document_id"] for entry in merged] == ["doc-1", "doc-2", "doc-3"]
    assert merged[1]["filename"] == "second-renamed.pdf"
    assert merged[2]["filename"] == "third.pdf"
    assert [e["document_id"] for e in merge_referenced_docs(existing, [existing[0]])] == [
        "doc-1",
        "doc-2",
    ]

    # Over the cap the oldest entries fall off, keeping the most recent docs.
    capped = merge_referenced_docs(
        [make_referenced_doc(f"doc-{i}", f"doc-{i}.pdf") for i in range(1, 4)],
        [make_referenced_doc("doc-4", "doc-4.pdf"), make_referenced_doc("doc-5", "doc-5.pdf")],
        max_docs=4,
    )
    assert [entry["document_id"] for entry in capped] == ["doc-2", "doc-3", "doc-4", "doc-5"]


def test_build_session_context_parts_excludes_summarised_turns() -> None:
    messages = [_message(seq) for seq in range(1, 13)]
    session = _session(
        summary="Turns 1-4 discussed revenue.",
        summary_through_seq=4,
        referenced_docs=[make_referenced_doc("doc-9", "annual-report.pdf")],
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
        referenced_docs=[make_referenced_doc("doc-1", "deck.pdf")],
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
    session_id = await _seed_session(
        db_session_factory,
        entities,
        title="Compaction key",
        messages=24,
        content="Turn {seq}: " + ("detailed analysis " * 25),
    )
    provider = FakeChatProvider([ChatTurn(content="- Compacted facts.", tool_calls=[])])
    seen_session_ids: list[str] = []

    def factory(_config: AgentModelConfig, session_key: str) -> FakeChatProvider:
        seen_session_ids.append(session_key)
        return provider

    compacted = await maybe_compact_session_summary(
        db_session_factory,
        session_id=session_id,
        config=_config(),
        provider_factory=factory,
    )

    assert compacted is True
    assert seen_session_ids == [f"{session_id}:compaction"]
    assert provider.closed is True
    assert DEFAULT_HISTORY_TOKEN_BUDGET > 0


@pytest.mark.parametrize(
    ("title", "messages", "content"),
    [
        # Enough messages, but the text is too short to pass the token floor.
        ("Moderate chat", 16, "Turn {seq}: " + ("detailed analysis " * 20)),
        # Many messages, still tiny.
        ("Short banter", 28, "ok {seq}"),
    ],
)
async def test_maybe_compact_skips_below_the_token_floor(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    title: str,
    messages: int,
    content: str,
) -> None:
    session_id = await _seed_session(
        db_session_factory,
        entities,
        title=title,
        messages=messages,
        content=content,
    )
    await _assert_not_compacted(db_session_factory, session_id)


async def test_maybe_compact_triggers_by_token_threshold_on_long_turns(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
) -> None:
    # 16 messages total -> 8 older messages (< 16 count threshold) but > 8,000 tokens.
    session_id = await _seed_session(
        db_session_factory,
        entities,
        title="Deep research",
        messages=16,
        content="Turn {seq}: " + ("comprehensive financial analysis " * 110),
    )
    provider = FakeChatProvider([ChatTurn(content="- Summarized deep research.", tool_calls=[])])

    assert await _compact(db_session_factory, session_id, provider) is True
