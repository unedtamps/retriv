"""Shared plumbing for the MCP tool definitions in :mod:`app.mcp.tools`."""

from collections.abc import Awaitable, Callable, Mapping
from functools import wraps

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.toolkit import AgentToolKit, ToolOutcome, ToolRejection
from app.core.errors import AppError
from app.mcp.auth import (
    INTERNAL_PRINCIPAL_TOKEN_HEADER,
    McpPrincipal,
    pop_request_principal,
    principal_from_headers,
)
from app.mcp.runtime import McpNotReadyError, McpRuntime
from app.retrieval.context import RetrievalUnavailable
from app.retrieval.navigation import DocumentNotFound, DocumentNotNavigable


def guarded[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Turn the errors a tool may raise into MCP tool errors."""

    @wraps(fn)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except ToolRejection as exc:
            raise ToolError(str(exc)) from exc
        except AppError as exc:
            raise ToolError(f"{exc.title}: {exc.detail}") from exc
        except McpNotReadyError as exc:
            raise ToolError(str(exc)) from exc
        except RetrievalUnavailable as exc:
            raise ToolError(f"Search is temporarily unavailable: {exc}") from exc
        except (DocumentNotFound, DocumentNotNavigable) as exc:
            raise ToolError(str(exc)) from exc

    return wrapped


async def principal(
    session_factory: async_sessionmaker[AsyncSession],
    headers: Mapping[str, str] | None,
) -> McpPrincipal:
    if headers:
        nonce = headers.get(INTERNAL_PRINCIPAL_TOKEN_HEADER)
        if nonce:
            cached = pop_request_principal(nonce)
            if cached is not None:
                return cached
    async with session_factory() as session:
        return await principal_from_headers(headers, session)


async def kit(runtime: McpRuntime, headers: Mapping[str, str] | None) -> AgentToolKit:
    return AgentToolKit(runtime, await principal(runtime.session_factory, headers))


def structured_result(text: str, payload: BaseModel) -> CallToolResult:
    """The text block a tool already returned, plus its structured payload."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=payload.model_dump(mode="json"),
    )


def outcome_result(outcome: ToolOutcome) -> CallToolResult:
    structured = outcome.structured
    if structured is None:
        raise RuntimeError("Structured MCP tool returned an outcome without structured data.")
    return structured_result(outcome.text, structured)
