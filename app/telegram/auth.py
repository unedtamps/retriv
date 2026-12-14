"""Telegram identity binding: login, logout, API keys and chat allowlists."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.sessions import create_agent_session
from app.db.models import ApiKey, TelegramChatSession, User
from app.security.api_keys import hash_api_key, looks_like_api_key
from app.telegram.base import TelegramServiceBase
from app.telegram.bot import TelegramApiError
from app.telegram.helpers import _as_int

logger = logging.getLogger(__name__)

_CHAT_NOT_ALLOWED_REPLY = "This chat is not enabled for the Retriv bot."
_LOGIN_REQUIRED_REPLY = (
    "Use /login <api-key> in a private chat with the bot to connect your Retriv account."
)
_KEY_REVOKED_REPLY = (
    "The API key for this Telegram account is no longer valid. "
    "Use /login <api-key> in a private chat with the bot to reconnect."
)
_INACTIVE_ACCOUNT_REPLY = "That Retriv account is inactive."
_LOGIN_USAGE_REPLY = "Usage: /login <api-key> in a private chat with the bot."
_LOGIN_GROUP_REPLY = (
    "For your security, /login works only in a private chat with the bot. "
    "Please do not paste API keys into group chats."
)
_LOGIN_REFUSED_REPLY = (
    "That API key is not valid, has been revoked, or its account is inactive. "
    "Check the key and try /login again."
)
_LOGIN_RATE_LIMIT_REPLY = "Too many login attempts. Please wait a little and try again."
_LOGIN_CONFIRM_REPLY = (
    "Logged in as {username} (API key {prefix}...). "
    "Messages now use that account's workspace access."
)
_LOGOUT_REPLY = "Logged out. Use /login <api-key> in a private chat to connect again."

IdentityFailure = Literal["login", "revoked", "inactive"]

_IDENTITY_FAILURE_REPLIES: dict[IdentityFailure, str] = {
    "login": _LOGIN_REQUIRED_REPLY,
    "revoked": _KEY_REVOKED_REPLY,
    "inactive": _INACTIVE_ACCOUNT_REPLY,
}


@dataclass(frozen=True)
class TelegramIdentity:
    """The retriv user a Telegram message is allowed to act as."""

    user: User
    api_key_id: UUID | None


class AuthMixin(TelegramServiceBase):
    """Resolve who a Telegram update acts as and manage the binding."""

    def _chat_allowed(self, chat_id: int) -> bool:
        return (
            not self._settings.telegram_allowed_chat_ids
            or chat_id in self._settings.telegram_allowed_chat_ids
        )

    async def _handle_login(
        self,
        db: AsyncSession,
        *,
        message: dict[str, Any],
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
        chat_type: str,
        argument: str,
    ) -> None:
        if chat_type != "private":
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_GROUP_REPLY,
            )
            return
        if not self._login_limiter.allow(str(telegram_user_id)):
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_RATE_LIMIT_REPLY,
            )
            return
        if not argument:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_USAGE_REPLY,
            )
            return

        record = await self._find_active_api_key(db, argument)
        if record is None:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_REFUSED_REPLY,
            )
            return
        user = await db.get(User, record.user_id)
        if user is None or not user.is_active:
            await self._reply(
                chat_id=chat_id,
                thread_id=thread_id,
                text=_LOGIN_REFUSED_REPLY,
            )
            return

        # A Telegram user has one identity at a time. Replacing every mapping
        # drops old sessions from the previous account/chats instead of leaving
        # them reachable by the new login.
        await db.execute(
            delete(TelegramChatSession).where(
                TelegramChatSession.telegram_user_id == telegram_user_id
            )
        )
        agent_session = await create_agent_session(db, user_id=user.id, commit=False)
        record.last_used_at = datetime.now(UTC)
        db.add(
            TelegramChatSession(
                chat_id=chat_id,
                message_thread_id=thread_id,
                telegram_user_id=telegram_user_id,
                user_id=user.id,
                api_key_id=record.id,
                agent_session_id=agent_session.id,
            )
        )
        await db.commit()

        message_id = _as_int(message.get("message_id"))
        if message_id is not None:
            try:
                await self._bot.delete_message(chat_id=chat_id, message_id=message_id)
            except TelegramApiError:
                logger.warning(
                    "Could not delete the Telegram message that carried an API key",
                    extra={"chat_id": chat_id, "telegram_user_id": telegram_user_id},
                )
        await self._reply(
            chat_id=chat_id,
            thread_id=thread_id,
            text=_LOGIN_CONFIRM_REPLY.format(
                username=user.username,
                prefix=record.key_prefix,
            ),
        )

    async def _handle_logout(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
    ) -> None:
        await db.execute(
            delete(TelegramChatSession).where(
                TelegramChatSession.telegram_user_id == telegram_user_id
            )
        )
        await db.commit()
        await self._reply(
            chat_id=chat_id,
            thread_id=thread_id,
            text=_LOGOUT_REPLY,
        )

    async def _resolve_identity(
        self,
        db: AsyncSession,
        *,
        chat_id: int,
        thread_id: int,
        telegram_user_id: int,
    ) -> TelegramIdentity | IdentityFailure:
        mapping = await db.scalar(
            select(TelegramChatSession).where(
                TelegramChatSession.chat_id == chat_id,
                TelegramChatSession.message_thread_id == thread_id,
                TelegramChatSession.telegram_user_id == telegram_user_id,
            )
        )
        if mapping is not None and mapping.api_key_id is not None:
            return await self._identity_from_key(db, mapping)

        # A private-chat /login authorizes the Telegram user, not only that
        # one chat. Group sessions are still separate, per requirement, and
        # are created from this binding on first use.
        binding = await db.scalar(
            select(TelegramChatSession)
            .where(
                TelegramChatSession.telegram_user_id == telegram_user_id,
                TelegramChatSession.api_key_id.is_not(None),
            )
            .order_by(TelegramChatSession.updated_at.desc())
            .limit(1)
        )
        if binding is not None:
            return await self._identity_from_key(db, binding)

        return "login"

    async def _identity_from_key(
        self,
        db: AsyncSession,
        mapping: TelegramChatSession,
    ) -> TelegramIdentity | IdentityFailure:
        api_key_id = mapping.api_key_id
        if api_key_id is None:
            return "login"
        record = await db.get(ApiKey, api_key_id)
        if record is None or record.revoked_at is not None:
            await self._drop_key_mappings(
                db,
                telegram_user_id=mapping.telegram_user_id,
                api_key_id=api_key_id,
            )
            return "revoked"
        user = await db.get(User, record.user_id)
        if user is None or not user.is_active:
            await self._drop_key_mappings(
                db,
                telegram_user_id=mapping.telegram_user_id,
                api_key_id=api_key_id,
            )
            return "inactive"
        if mapping.user_id != user.id:
            await self._drop_key_mappings(
                db,
                telegram_user_id=mapping.telegram_user_id,
                api_key_id=api_key_id,
            )
            return "revoked"
        return TelegramIdentity(user=user, api_key_id=api_key_id)

    async def _drop_key_mappings(
        self,
        db: AsyncSession,
        *,
        telegram_user_id: int,
        api_key_id: UUID,
    ) -> None:
        await db.execute(
            delete(TelegramChatSession).where(
                TelegramChatSession.telegram_user_id == telegram_user_id,
                TelegramChatSession.api_key_id == api_key_id,
            )
        )
        await db.commit()

    async def _find_active_api_key(self, db: AsyncSession, candidate: str) -> ApiKey | None:
        if not looks_like_api_key(candidate):
            return None
        return await db.scalar(
            select(ApiKey).where(
                ApiKey.key_hash == hash_api_key(candidate),
                ApiKey.revoked_at.is_(None),
            )
        )
