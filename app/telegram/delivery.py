"""Agent turn execution and Telegram message/visual delivery."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.model_settings import load_agent_model_config
from app.agents.sessions import create_agent_session
from app.core.errors import AppError
from app.db.models import AgentSession, TelegramChatSession, WorkspaceMembership
from app.security.authorization import ROLE_PERMISSIONS
from app.telegram.auth import TelegramIdentity
from app.telegram.base import TelegramServiceBase
from app.telegram.bot import TelegramApiError
from app.telegram.citations import build_citation_keyboard
from app.telegram.helpers import _MAX_PHOTO_BYTES, _as_uuid, _event_from_sse
from app.telegram.text import render_telegram_html
from app.visuals.renderer import render_visual_png
from app.visuals.spec import VisualSpec

logger = logging.getLogger(__name__)


@dataclass
class _RunOutcome:
    """What a streamed agent run produced, before it is delivered."""

    content: str | None = None
    sources: list[dict[str, Any]] = field(default_factory=list)
    visuals: list[dict[str, Any]] = field(default_factory=list)
    message_id: UUID | None = None
    error_message: str | None = None
    cancelled: bool = False
    timed_out: bool = False


def _apply_event(outcome: _RunOutcome, event: dict[str, Any]) -> None:
    event_type = event.get("type")
    if event_type == "final":
        outcome.content = str(event.get("content") or "")
        outcome.message_id = _as_uuid(event.get("message_id"))
        outcome.sources = [
            source for source in event.get("sources") or [] if isinstance(source, dict)
        ]
        outcome.visuals = [
            visual for visual in event.get("visuals") or [] if isinstance(visual, dict)
        ]
    elif event_type == "error":
        outcome.error_message = str(event.get("message") or "The agent run failed.")
    elif event_type == "cancelled":
        outcome.cancelled = True


class DeliveryMixin(TelegramServiceBase):
    """Run agent turns and deliver their answers, visuals and session state."""

    async def _run_agent_turn(
        self,
        db: AsyncSession,
        *,
        identity: TelegramIdentity,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        text: str,
    ) -> None:
        user = identity.user
        config = await load_agent_model_config(db)
        if config is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=(
                    "The Retriv agent is not configured yet. "
                    "Ask an administrator to set a chat model."
                ),
            )
            return

        try:
            agent_session = await self._session_for(
                db,
                chat_id=chat_id,
                thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                identity=identity,
            )
            _, run = await self._run_manager.start_run(
                db,
                session_id=agent_session.id,
                current_user=user,
                message=text,
                runtime=self._runtime,
                settings=self._settings,
                config=config,
            )
        except AppError as exc:
            await self._reply(chat_id=chat_id, thread_id=thread_id, text=exc.detail)
            return

        logger.info(
            "Telegram agent run started",
            extra={
                "run_id": str(run.id),
                "session_id": str(agent_session.id),
                "chat_id": chat_id,
                "user_id": str(user.id),
            },
        )

        outcome = await self._stream_run_events(
            run_id=run.id,
            user_id=user.id,
            chat_id=chat_id,
            thread_id=thread_id,
        )
        if await self._report_run_problem(
            outcome,
            run_id=run.id,
            user_id=user.id,
            chat_id=chat_id,
            thread_id=thread_id,
        ):
            return
        reply_markup = await self._citation_markup(db, user_id=user.id, outcome=outcome)
        await self._reply(
            chat_id=chat_id,
            thread_id=thread_id,
            text=outcome.content or "",
            reply_markup=reply_markup,
        )
        for visual in outcome.visuals:
            await self._send_visual(chat_id=chat_id, thread_id=thread_id, visual=visual)

    async def _stream_run_events(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        chat_id: int,
        thread_id: int,
    ) -> _RunOutcome:
        """Consume the run's SSE stream while a typing indicator is shown."""
        typing_task = asyncio.create_task(
            self._typing_loop(chat_id=chat_id, thread_id=thread_id),
            name=f"telegram-typing-{run_id}",
        )
        outcome = _RunOutcome()
        try:
            async with asyncio.timeout(self._settings.telegram_run_timeout_seconds):
                async for chunk in self._run_manager.stream_events(
                    run_id=run_id,
                    user_id=user_id,
                ):
                    event = _event_from_sse(chunk)
                    if event is not None:
                        _apply_event(outcome, event)
        except TimeoutError:
            outcome.timed_out = True
        finally:
            typing_task.cancel()
            with suppress(asyncio.CancelledError):
                await typing_task
        return outcome

    async def _report_run_problem(
        self,
        outcome: _RunOutcome,
        *,
        run_id: UUID,
        user_id: UUID,
        chat_id: int,
        thread_id: int,
    ) -> bool:
        """Tell the chat why a run produced no answer; True when it did not."""
        if outcome.timed_out:
            with suppress(Exception):
                async with self._session_factory() as cancel_db:
                    await self._run_manager.cancel_run(
                        cancel_db,
                        run_id=run_id,
                        user_id=user_id,
                    )
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The agent run took too long and was cancelled. Please try again.",
            )
            return True
        if outcome.error_message is not None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=f"The agent run failed: {outcome.error_message}",
            )
            return True
        if outcome.cancelled:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The agent run was cancelled.",
            )
            return True
        if outcome.content is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text="The agent run ended without a final response.",
            )
            return True
        return False

    async def _citation_markup(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        outcome: _RunOutcome,
    ) -> dict[str, Any] | None:
        if outcome.message_id is None or not outcome.sources:
            return None
        memberships = (
            await db.scalars(
                select(WorkspaceMembership).where(WorkspaceMembership.user_id == user_id)
            )
        ).all()
        downloadable_workspace_ids = {
            membership.workspace_id
            for membership in memberships
            if "download" in ROLE_PERMISSIONS.get(membership.role, frozenset())
        }
        return build_citation_keyboard(
            outcome.message_id,
            outcome.sources,
            downloadable_workspace_ids=downloadable_workspace_ids,
        )

    async def _send_visual(
        self,
        *,
        chat_id: int,
        thread_id: int,
        visual: dict[str, Any],
    ) -> None:
        """Render one agent visual to PNG and upload it as a Telegram photo."""
        try:
            spec = VisualSpec.model_validate(visual)
            rendered = await asyncio.to_thread(render_visual_png, spec)
        except Exception:
            logger.exception(
                "Could not render a Telegram visual",
                extra={"chat_id": chat_id},
            )
            return
        if len(rendered.png) > _MAX_PHOTO_BYTES:
            logger.warning(
                "Telegram visual exceeds the photo size limit",
                extra={"chat_id": chat_id, "bytes": len(rendered.png)},
            )
            return
        try:
            await self._bot.send_photo(
                chat_id=chat_id,
                photo=rendered.png,
                caption=render_telegram_html(spec.title),
                message_thread_id=thread_id or None,
                parse_mode="html",
            )
        except TelegramApiError:
            logger.warning(
                "Could not send a Telegram visual",
                extra={"chat_id": chat_id},
            )

    async def _typing_loop(self, *, chat_id: int, thread_id: int) -> None:
        while True:
            with suppress(TelegramApiError):
                await self._bot.send_chat_action(
                    chat_id=chat_id,
                    action="typing",
                    message_thread_id=thread_id or None,
                )
            await asyncio.sleep(self._settings.telegram_typing_interval_seconds)

    async def _session_for(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        identity: TelegramIdentity,
    ) -> AgentSession:
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
                TelegramChatSession.telegram_user_id == telegram_user_id,
            )
        )
        if mapping is not None and mapping.user_id == identity.user.id:
            existing = await db.get(AgentSession, mapping.agent_session_id)
            if existing is not None:
                if mapping.api_key_id != identity.api_key_id:
                    mapping.api_key_id = identity.api_key_id
                    mapping.updated_at = datetime.now(UTC)
                    await db.commit()
                return existing

        agent_session = await create_agent_session(
            db,
            user_id=identity.user.id,
            commit=False,
        )
        await self._bind_mapping(
            db,
            mapping=mapping,
            chat_id=chat_id,
            thread_id=thread_id,
            telegram_user_id=telegram_user_id,
            identity=identity,
            agent_session_id=agent_session.id,
        )
        return agent_session

    async def _reset_session(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        identity: TelegramIdentity,
    ) -> AgentSession:
        agent_session = await create_agent_session(
            db,
            user_id=identity.user.id,
            commit=False,
        )
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
                TelegramChatSession.telegram_user_id == telegram_user_id,
            )
        )
        await self._bind_mapping(
            db,
            mapping=mapping,
            chat_id=chat_id,
            thread_id=thread_id,
            telegram_user_id=telegram_user_id,
            identity=identity,
            agent_session_id=agent_session.id,
        )
        return agent_session

    async def _bind_mapping(
        self,
        db: AsyncSession,
        *,
        mapping: TelegramChatSession | None,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        identity: TelegramIdentity,
        agent_session_id: UUID,
    ) -> None:
        if mapping is None:
            db.add(
                TelegramChatSession(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    telegram_user_id=telegram_user_id,
                    user_id=identity.user.id,
                    api_key_id=identity.api_key_id,
                    agent_session_id=agent_session_id,
                )
            )
        else:
            mapping.user_id = identity.user.id
            mapping.api_key_id = identity.api_key_id
            mapping.agent_session_id = agent_session_id
            mapping.updated_at = datetime.now(UTC)
        await db.commit()
