"""Shared MCP server instance for the Withings MCP server."""

from importlib.metadata import version

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("withings-mcp", version=version("withings-mcp"))
