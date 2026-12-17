"""Run each synchronous access tool as one bounded, request-scoped unit."""
from collections.abc import Callable
from functools import partial, wraps

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations


class WorkerTools:
    """One limiter per tool group and per FastMCP server."""

    def __init__(self, server: FastMCP) -> None:
        self.server = server
        self.limiter = anyio.CapacityLimiter(4)

    def add_tool(self, fn: Callable, *, annotations: ToolAnnotations) -> None:
        # FastMCP inspects the original signature for validation and JSON schemas.
        @wraps(fn)
        async def run(*args, **kwargs):
            # AnyIO copies the request ContextVars. Keep the whole transaction or
            # external operation together and wait for an in-flight write to finish.
            return await anyio.to_thread.run_sync(
                partial(fn, *args, **kwargs), limiter=self.limiter, abandon_on_cancel=False,
            )

        self.server.add_tool(run, annotations=annotations)
