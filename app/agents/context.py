"""Token-budgeted conversation context builder and rolling summary compaction.

Instead of blindly replaying a fixed slice of raw turns, each persisted session
maintains:
1. A token-budgeted window of recent ``user``/``assistant`` turns.
2. A rolling ``summary`` (compacted asynchronously from older turns that fall
   outside the active window, using the configured ``AgentModelSetting`` with
   graceful fallback if unavailable).
3. A compact ``referenced_docs`` working memory of recently cited documents so
   follow-up questions can resolve document/workspace ids immediately without
   re-searching, while every tool call still enforces live workspace RBAC.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatProviderError, OpenAICompatibleChatProvider
from app.agents.model_settings import AgentModelConfig, provider_for
from app.db.models import (
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_USER,
    AgentMessage,
    AgentSession,
)

logger = logging.getLogger(__name__)

DEFAULT_HISTORY_TOKEN_BUDGET = 8_000
MIN_RECENT_MESSAGES = 6
COMPACTION_MIN_OLDER_MESSAGES = 4
COMPACTION_TRIGGER_TOKENS = 2_500
MAX_SUMMARY_CHARS = 2_500
MAX_REFERENCED_DOCS = 12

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
    """Fast, dependency-free token approximation (~4 chars per token)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def merge_referenced_docs(
    existing: Sequence[dict[str, Any]],
    new_sources: Sequence[dict[str, Any]],
    *,
    max_docs: int = MAX_REFERENCED_DOCS,
) -> list[dict[str, Any]]:
    """Merge newly cited sources into the session's document working memory."""
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for source in [*new_sources, *existing]:
        if not isinstance(source, dict):
            continue
        doc_id = source.get("document_id")
        ws_id = source.get("workspace_id")
        filename = source.get("filename")
        if not isinstance(doc_id, str) or not isinstance(ws_id, str) or not doc_id or not ws_id:
            continue
        key = (ws_id, doc_id)
        if key in seen:
            continue
        seen.add(key)
        merged.append(
            {
                "document_id": doc_id,
                "workspace_id": ws_id,
                "filename": str(filename or ""),
            }
        )
        if len(merged) >= max_docs:
            break
    return merged


def build_session_context(
    agent_session: AgentSession,
    messages: Sequence[AgentMessage],
    *,
    exclude_message_id: UUID | None = None,
    token_budget: int = DEFAULT_HISTORY_TOKEN_BUDGET,
) -> tuple[list[dict[str, str]], str | None]:
    """Return ``(history_messages, session_context_prompt)`` for the next agent run."""
    dialogue = [
        msg
        for msg in messages
        if msg.role in (AGENT_MESSAGE_USER, AGENT_MESSAGE_ASSISTANT)
        and msg.id != exclude_message_id
        and msg.content.strip()
    ]

    selected_reversed: list[AgentMessage] = []
    used_tokens = 0
    for msg in reversed(dialogue):
        cost = estimate_tokens(msg.content) + 8
        if (
            len(selected_reversed) >= MIN_RECENT_MESSAGES
            and used_tokens + cost > token_budget
        ):
            break
        selected_reversed.append(msg)
        used_tokens += cost

    history = [
        {"role": msg.role, "content": msg.content}
        for msg in reversed(selected_reversed)
    ]

    context_blocks: list[str] = []
    if agent_session.summary and agent_session.summary.strip():
        context_blocks.append(
            "Earlier conversation summary (context only; verify factual claims with tools):\n"
            f"{agent_session.summary.strip()}"
        )

    referenced = agent_session.referenced_docs or []
    if referenced:
        doc_lines = [
            f"- {entry.get('filename') or 'document'} "
            f"(document_id={entry['document_id']}, workspace_id={entry['workspace_id']})"
            for entry in referenced[:MAX_REFERENCED_DOCS]
            if isinstance(entry, dict)
            and entry.get("document_id")
            and entry.get("workspace_id")
        ]
        if doc_lines:
            context_blocks.append(
                "Documents recently referenced in this session (re-verify access via tools):\n"
                + "\n".join(doc_lines)
            )

    session_context = "\n\n".join(context_blocks) if context_blocks else None
    return history, session_context


async def maybe_compact_session_summary(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    session_id: UUID,
    config: AgentModelConfig,
    min_older_messages: int = COMPACTION_MIN_OLDER_MESSAGES,
    trigger_tokens: int = COMPACTION_TRIGGER_TOKENS,
    provider_factory: Callable[[AgentModelConfig, str], OpenAICompatibleChatProvider] | None = None,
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
        if len(older) < min_older_messages and older_tokens < trigger_tokens:
            return False

        prior_summary = (agent_session.summary or "").strip()
        target_seq = older[-1].seq
        transcript_lines = [
            f"{msg.role.upper()}: {msg.content[:1500]}" for msg in older
        ]

    prompt_parts: list[str] = []
    if prior_summary:
        prompt_parts.append(f"Existing summary:\n{prior_summary}")
    prompt_parts.append("Newly archived turns:\n" + "\n\n".join(transcript_lines))
    user_prompt = "\n\n".join(prompt_parts)

    provider = (
        provider_factory(config, str(session_id))
        if provider_factory is not None
        else provider_for(config, str(session_id))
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
