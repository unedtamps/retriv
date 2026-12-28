"""Resolving an MCP request to a user and their workspace scope.

Two entry points, deliberately:

* the endpoint middleware, which answers "is this a live credential?" before a
  byte of the JSON-RPC body is read, and
* every tool, which re-derives the caller from its own request headers.

The second is the one that matters for security. Tool handlers run in the
session manager's task group, not in the HTTP request that carried them, so
no contextvar set by the middleware can reach them. Re-authenticating per call
is what makes revoking a key take effect on the next call rather than at the
end of a session.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ApiKey, User, WorkspaceMembership
from app.retrieval.scope import SEARCHABLE_ROLES
from app.security.api_keys import (
    authenticate_api_key,
    bearer_api_key,
    hash_api_key,
    looks_like_api_key,
    touch_api_key,
)
from app.security.auth import authentication_error

# Internal one-shot header injected by McpEndpointMiddleware after verifying
# the live API key for the current HTTP request. Stripped from any untrusted
# client headers before injection and consumed once per request so revocation
# still bites on the very next HTTP call.
INTERNAL_PRINCIPAL_TOKEN_HEADER = "x-retriv-mcp-principal-nonce"  # noqa: S105
_REQUEST_PRINCIPALS: dict[str, "McpPrincipal"] = {}


@dataclass(frozen=True)
class McpPrincipal:
    user: User
    workspace_ids: list[UUID]


def stash_request_principal(nonce: str, principal: McpPrincipal) -> None:
    _REQUEST_PRINCIPALS[nonce] = principal


def pop_request_principal(nonce: str) -> McpPrincipal | None:
    return _REQUEST_PRINCIPALS.pop(nonce, None)


def discard_request_principal(nonce: str) -> None:
    _REQUEST_PRINCIPALS.pop(nonce, None)


async def user_from_authorization(authorization: str | None, session: AsyncSession) -> User:
    key = bearer_api_key(authorization)
    user = await authenticate_api_key(session, key)
    if user is None:
        raise authentication_error()
    return user


async def principal_from_authorization(
    authorization: str | None, session: AsyncSession
) -> McpPrincipal:
    """Resolve an API key to ``(User, searchable_workspace_ids)`` in one SQL query."""
    key = bearer_api_key(authorization)
    if not looks_like_api_key(key):
        raise authentication_error()
    rows = (
        await session.execute(
            select(ApiKey, User, WorkspaceMembership.workspace_id)
            .join(User, User.id == ApiKey.user_id)
            .outerjoin(
                WorkspaceMembership,
                and_(
                    WorkspaceMembership.user_id == User.id,
                    WorkspaceMembership.role.in_(SEARCHABLE_ROLES),
                ),
            )
            .where(ApiKey.key_hash == hash_api_key(key))
            .order_by(WorkspaceMembership.workspace_id.asc())
        )
    ).all()
    if not rows:
        raise authentication_error()
    record, user, _ = rows[0]
    if record.revoked_at is not None or not user.is_active:
        raise authentication_error()
    workspace_ids = [ws_id for _, _, ws_id in rows if ws_id is not None]
    await touch_api_key(session, record)
    return McpPrincipal(user=user, workspace_ids=workspace_ids)


async def principal_from_headers(
    headers: Mapping[str, str] | None, session: AsyncSession
) -> McpPrincipal:
    if headers:
        nonce = headers.get(INTERNAL_PRINCIPAL_TOKEN_HEADER)
        if nonce:
            cached = pop_request_principal(nonce)
            if cached is not None:
                return cached
    return await principal_from_authorization(
        headers.get("authorization") if headers else None,
        session,
    )
