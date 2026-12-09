from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatProvider, ChatProviderError
from app.agents.model_settings import AgentModelConfig, provider_for
from app.db.models import (
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_USER,
    AgentMessage,
    AgentSession,
)

logger = logging.getLogger(__name__)

DEFAULT_HISTORY_TOKEN_BUDGET = 16_000
MIN_RECENT_MESSAGES = 8
COMPACTION_MIN_OLDER_MESSAGES = 16
COMPACTION_MIN_OLDER_TOKENS = 1_500
COMPACTION_TRIGGER_TOKENS = 8_000
MAX_SUMMARY_CHARS = 2_500
MAX_REFERENCED_DOCS = 8

_COMPACTION_SYSTEM_PROMPT = (
    "You maintain a concise, factual rolling memory for an enterprise document Q&A session.\n"
    "Update the existing summary with the newly archived turns. Preserve:\n"
    "- The user's ongoing goals and questions.\n"
    "- Key verified facts, figures, and conclusions established so far.\n"
    "- Document names, versions/editions, and entities discussed.\n"
    "- Open threads or unresolved comparisons.\n"
    "Keep the summary under 300 words, plain concise bullet points, no speculation."
)


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    # Measured ~3.2 chars/token for prose and ~2.7 for UUIDs; ``// 4`` undercounts
    # real prompt cost by 25-50%, which lets histories overshoot the budget.
    return max(1, (len(text) + 2) // 3)


def _normalise_doc_source(source: Any) -> tuple[tuple[str, str], dict[str, Any]] | None:
    if not isinstance(source, dict):
        return None
    doc_id = source.get("document_id")
    ws_id = source.get("workspace_id")
    filename = source.get("filename")
    if not isinstance(doc_id, str) or not isinstance(ws_id, str) or not doc_id or not ws_id:
        return None
    return (ws_id, doc_id), {
        "document_id": doc_id,
        "workspace_id": ws_id,
        "filename": str(filename or ""),
    }


def merge_referenced_docs(
    existing: Sequence[dict[str, Any]],
    new_sources: Sequence[dict[str, Any]],
    *,
    max_docs: int = MAX_REFERENCED_DOCS,
) -> list[dict[str, Any]]:
    """Merge newly referenced documents into a stable, append-ordered list.

    ``existing`` keeps its order, newly seen documents are appended at the end,
    and re-citing an already tracked document only refreshes its filename in
    place. This keeps the serialized session metadata (and therefore the warm
    prompt prefix) stable across turns.
    """
    merged: list[dict[str, Any]] = []
    positions: dict[tuple[str, str], int] = {}

    for source in existing:
        normalised = _normalise_doc_source(source)
        if normalised is None:
            continue
        key, entry = normalised
        if key in positions:
            continue
        positions[key] = len(merged)
        merged.append(entry)

    for source in new_sources:
        normalised = _normalise_doc_source(source)
        if normalised is None:
            continue
        key, entry = normalised
        position = positions.get(key)
        if position is not None:
            if entry["filename"]:
                merged[position]["filename"] = entry["filename"]
            continue
        positions[key] = len(merged)
        merged.append(entry)

    if max_docs <= 0:
        return []
    if len(merged) > max_docs:
        merged = merged[-max_docs:]
    return merged


@dataclass(frozen=True)
class SessionContextParts:
    """Prompt components for one agent turn, split by how stable they are.

    ``summary_prompt`` only changes when compaction advances an epoch, while
    ``turn_context`` can change every turn. Keeping them separate lets callers
    place the stable block where a gateway's prefix cache can reuse it.
    """

    history: list[dict[str, str]]
    summary_prompt: str | None
    turn_context: str | None


def _recent_history(
    dialogue: Sequence[AgentMessage],
    *,
    token_budget: int,
) -> list[dict[str, str]]:
    selected_reversed: list[AgentMessage] = []
    used_tokens = 0
    for msg in reversed(dialogue):
        cost = estimate_tokens(msg.content) + 8
        if len(selected_reversed) >= MIN_RECENT_MESSAGES and used_tokens + cost > token_budget:
            break
        selected_reversed.append(msg)
        used_tokens += cost
    return [{"role": msg.role, "content": msg.content} for msg in reversed(selected_reversed)]


def build_session_context_parts(
    agent_session: AgentSession,
    messages: Sequence[AgentMessage],
    *,
    exclude_message_id: UUID | None = None,
    token_budget: int = DEFAULT_HISTORY_TOKEN_BUDGET,
) -> SessionContextParts:
    """Return the history and prompt blocks for the next agent run."""
    dialogue = [
        msg
        for msg in messages
        if msg.role in (AGENT_MESSAGE_USER, AGENT_MESSAGE_ASSISTANT)
        and msg.id != exclude_message_id
        and msg.content.strip()
    ]

    summary = agent_session.summary.strip() if agent_session.summary else ""
    if summary:
        # Summarised turns are already billed through ``summary``; resending
        # them as history double-bills the prompt and makes the history slide
        # by one message per turn instead of staying fixed per compaction epoch.
        through_seq = int(agent_session.summary_through_seq or 0)
        uncompacted = [msg for msg in dialogue if msg.seq > through_seq]
        if len(uncompacted) < MIN_RECENT_MESSAGES and len(dialogue) >= MIN_RECENT_MESSAGES:
            uncompacted = dialogue[-MIN_RECENT_MESSAGES:]
        dialogue = uncompacted

    history = _recent_history(dialogue, token_budget=token_budget)

    summary_prompt: str | None = None
    if summary:
        summary_prompt = (
            "Earlier conversation summary (context only; verify factual claims with tools):\n"
            + summary
        )

    turn_context: str | None = None
    referenced = (agent_session.referenced_docs or [])[-MAX_REFERENCED_DOCS:]
    doc_lines = [
        f"- {entry.get('filename') or 'document'} (document_id={entry['document_id']})"
        for entry in referenced
        if isinstance(entry, dict) and entry.get("document_id")
    ]
    if doc_lines:
        turn_context = "Recently referenced documents (re-verify via tools):\n" + "\n".join(
            doc_lines
        )

    return SessionContextParts(
        history=history,
        summary_prompt=summary_prompt,
        turn_context=turn_context,
    )


def build_session_context(
    agent_session: AgentSession,
    messages: Sequence[AgentMessage],
    *,
    exclude_message_id: UUID | None = None,
    token_budget: int = DEFAULT_HISTORY_TOKEN_BUDGET,
) -> tuple[list[dict[str, str]], str | None]:
    """Return ``(history_messages, session_context_prompt)`` for the next agent run."""
    parts = build_session_context_parts(
        agent_session,
        messages,
        exclude_message_id=exclude_message_id,
        token_budget=token_budget,
    )
    blocks = [block for block in (parts.summary_prompt, parts.turn_context) if block]
    return parts.history, ("\n\n".join(blocks) if blocks else None)


async def maybe_compact_session_summary(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    session_id: UUID,
    config: AgentModelConfig,
    min_older_messages: int = COMPACTION_MIN_OLDER_MESSAGES,
    min_older_tokens: int = COMPACTION_MIN_OLDER_TOKENS,
    trigger_tokens: int = COMPACTION_TRIGGER_TOKENS,
    provider_factory: Callable[[AgentModelConfig, str], ChatProvider] | None = None,
) -> bool:
    """Compact older uncompacted turns into ``AgentSession.summary`` if over threshold.

    Best-effort: logs and returns ``False`` on any model failure so chat runs
    never fail due to compaction.
    """
    async with session_factory() as db:
        agent_session = await db.get(AgentSession, session_id)
        if agent_session is None:
            return False
        messages = list(
            (
                await db.scalars(
                    select(AgentMessage)
                    .where(
                        AgentMessage.session_id == session_id,
                        AgentMessage.role.in_((AGENT_MESSAGE_USER, AGENT_MESSAGE_ASSISTANT)),
                    )
                    .order_by(AgentMessage.seq.asc())
                )
            ).all()
        )
        if len(messages) <= MIN_RECENT_MESSAGES:
            return False

        older = [
            msg
            for msg in messages[:-MIN_RECENT_MESSAGES]
            if msg.seq > int(agent_session.summary_through_seq or 0)
        ]
        if not older:
            return False
        older_tokens = sum(estimate_tokens(msg.content) for msg in older)
        by_count = len(older) >= min_older_messages and older_tokens >= min_older_tokens
        by_tokens = older_tokens >= trigger_tokens
        if not (by_count or by_tokens):
            return False

        prior_summary = (agent_session.summary or "").strip()
        target_seq = older[-1].seq
        transcript_lines = [f"{msg.role.upper()}: {msg.content[:1500]}" for msg in older]

    prompt_parts: list[str] = []
    if prior_summary:
        prompt_parts.append(f"Existing summary:\n{prior_summary}")
    prompt_parts.append("Newly archived turns:\n" + "\n\n".join(transcript_lines))
    user_prompt = "\n\n".join(prompt_parts)

    provider = (
        provider_factory(config, f"{session_id}:compaction")
        if provider_factory is not None
        else provider_for(config, f"{session_id}:compaction")
    )
    try:
        turn = await provider.complete(
            messages=[
                {"role": "system", "content": _COMPACTION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            tools=[],
            temperature=0.0,
        )
    except (ChatProviderError, Exception):
        logger.warning(
            "Session context compaction skipped due to provider error",
            extra={"session_id": str(session_id)},
            exc_info=True,
        )
        return False
    finally:
        await provider.aclose()

    new_summary = (turn.content or "").strip()
    if not new_summary:
        return False

    async with session_factory() as db:
        agent_session = await db.get(AgentSession, session_id)
        if agent_session is None:
            return False
        if int(agent_session.summary_through_seq or 0) >= target_seq:
            return False
        agent_session.summary = new_summary[:MAX_SUMMARY_CHARS]
        agent_session.summary_through_seq = target_seq
        agent_session.updated_at = datetime.now(UTC)
        await db.commit()
    return True
