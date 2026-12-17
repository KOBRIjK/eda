"""MCP annotations shared by food, diary and weight tools."""
from collections.abc import Callable
from typing import Protocol

from mcp.types import ToolAnnotations


class ToolRegistry(Protocol):
    """Registration shared by standalone FastMCP and the Eda worker group."""

    def add_tool(self, fn: Callable, *, annotations: ToolAnnotations) -> None: ...


READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                        openWorldHint=True)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                         openWorldHint=True)
UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                         openWorldHint=True)
