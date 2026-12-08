"""``litman.mcp`` — the stdlib-only MCP surface (V3.4 Wave 21).

Public surface kept deliberately small: the CLI starts :func:`serve_stdio`, the
desktop settings page reads :func:`tool_summaries`, and the terminal manager
calls :func:`sync_mcp_config` so a portable root is plug-and-play for CodeBuddy,
Claude Code, Codex, Cursor and friends.
"""

from __future__ import annotations

from .config_sync import (
    MCP_CONFIG_FILENAME,
    SERVER_NAME,
    build_mcp_server_entry,
    config_json,
    merged_payload,
    read_mcp_config,
    sync_mcp_config,
)
from .server import (
    DEFAULT_PROTOCOL_VERSION,
    PROTOCOL_VERSIONS,
    MCPServer,
    handshake_document,
    serve_stdio,
)
from .tools import (
    FORBIDDEN_TOOL_HINTS,
    TOOL_MAP,
    TOOLS,
    Tool,
    ToolContext,
    ToolError,
    tool_descriptors,
    tool_summaries,
)

__all__ = [
    "MCP_CONFIG_FILENAME",
    "SERVER_NAME",
    "DEFAULT_PROTOCOL_VERSION",
    "PROTOCOL_VERSIONS",
    "MCPServer",
    "TOOLS",
    "TOOL_MAP",
    "Tool",
    "ToolContext",
    "ToolError",
    "FORBIDDEN_TOOL_HINTS",
    "serve_stdio",
    "handshake_document",
    "tool_descriptors",
    "tool_summaries",
    "build_mcp_server_entry",
    "config_json",
    "merged_payload",
    "read_mcp_config",
    "sync_mcp_config",
]
