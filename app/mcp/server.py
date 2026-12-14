"""Assemble the Retriv MCP server and its streamable HTTP application."""

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from app.core.config import Settings
from app.mcp.instructions import instructions as _instructions
from app.mcp.runtime import McpRuntimeBox
from app.mcp.tools import register_tools

__all__ = ["build_mcp_server", "_instructions"]


def build_mcp_server(settings: Settings, box: McpRuntimeBox) -> tuple[MCPServer, Starlette]:
    """Build the MCP server with every tool this deployment offers registered."""
    mcp = MCPServer(
        name="retriv",
        instructions=_instructions(row_queries=bool(settings.sql_database_url)),
    )
    register_tools(mcp, settings=settings, box=box)
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
        max_request_body_size=1024 * 1024,
    )
    return mcp, app
