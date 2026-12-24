"""One local MCP tool. Only the operator's callback knows how to reach the twin."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def serve(evaluate: Callable[[str], dict]) -> None:
    """Run the optional Python MCP SDK over stdin/stdout until the client closes it."""
    import anyio
    from mcp.server.fastmcp import FastMCP

    class GateServer(FastMCP):
        # FastMCP's generated argument model can ignore unknown keys. Reject them
        # before conversion and publish the same rule to clients in tools/list.
        async def list_tools(self):
            tools = await super().list_tools()
            for tool in tools:
                tool.inputSchema["additionalProperties"] = False
            return tools

        async def call_tool(self, name: str, arguments: dict[str, Any]):
            if name != "check_migration" or set(arguments) != {"sql"} or not isinstance(arguments["sql"], str):
                raise ValueError("Stop. Call check_migration with exactly one string argument named sql.")
            try:
                return await super().call_tool(name, arguments)
            except Exception:
                # SDK tool errors otherwise include the exception (e.g. a DSN).
                raise ValueError("Stop. Migration check failed. Ask the operator to check the twin.") from None

    server = GateServer("lockcast", log_level="WARNING")
    # Keep ping and shutdown responsive while serializing work on this twin.
    limiter = anyio.CapacityLimiter(1)

    @server.tool(structured_output=True)
    async def check_migration(sql: str) -> dict[str, Any]:
        """Check a proposed PostgreSQL migration against a synthetic twin.

        Send the complete SQL before applying it. Stop on any block or error.
        Review alternatives with the user and check revised SQL again.
        This tool never applies a migration to production.
        """
        return await anyio.to_thread.run_sync(evaluate, sql, limiter=limiter)

    server.run(transport="stdio")
