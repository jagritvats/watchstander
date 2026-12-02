"""The agent's read-only tools over MCP, so any MCP client can investigate with them.

This is how the Claude Code baseline runs: same tools, same evidence ids, different harness.
Only read tools are exposed; nothing here can change the cluster or reach a fault panel.

    watchstander mcp                       stdio (for `claude --mcp-config ...`)
    watchstander mcp --http --port 8091    streamable HTTP
"""

from __future__ import annotations

import functools
import inspect
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .ledger import Ledger
from .llm.base import ToolCall
from .tools.base import Tool, ToolBox

INSTRUCTIONS = (
    "Read-only on-call tools for the shop system (namespace shop). Every result starts with an "
    "evidence id like [E3]; cite those ids for every claim in your diagnosis."
)


def build_server(tools: list[Tool], ledger: Ledger | None = None) -> MCPServer:
    box = ToolBox(tools, ledger or Ledger())
    server = MCPServer("watchstander", instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    for t in tools:
        server.add_tool(
            _through_ledger(box, t), name=t.name, description=t.description, annotations=read_only
        )
    return server


def _through_ledger(box: ToolBox, tool: Tool):
    """A function with the tool's own signature (MCP derives the schema from it) that routes
    the call through the toolbox, so it is validated and recorded with an evidence id."""

    def call(**kwargs: Any) -> str:
        out = box.call(ToolCall("mcp", tool.name, kwargs))
        if out.is_error and out.evidence_id is None:
            raise ToolError(out.content)  # bad input: the model sees why and can retry
        return out.content

    wrapper = functools.wraps(tool.fn)(call)
    wrapper.__signature__ = inspect.signature(tool.fn)  # type: ignore[attr-defined]
    return wrapper
