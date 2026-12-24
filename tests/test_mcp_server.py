"""A real stdio client/server session with a deterministic test evaluator."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

import lockcast


_SERVER = """
from lockcast.mcp_server import serve

def evaluate(sql):
    if sql == 'error':
        raise RuntimeError('sensitive-connection-info')
    return {'block': True, 'received': sql, 'alternative': {'equivalent': False}}

serve(evaluate)
"""


def test_stdio_check_migration():
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def exchange():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-c", _SERVER],
            env={"PYTHONPATH": str(Path(lockcast.__file__).resolve().parents[1])},
        )
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
            await client.initialize()
            tool, = (await client.list_tools()).tools
            assert tool.name == "check_migration"
            assert tool.inputSchema["required"] == ["sql"]
            assert set(tool.inputSchema["properties"]) == {"sql"}
            assert tool.inputSchema["additionalProperties"] is False
            for bad in ({}, {"sql": 1}, {"sql": "error"},
                        {"sql": "SELECT 1", "dsn": "sensitive-connection-info"},
                        {"sql": "SELECT 1", "profile": "/tmp/file"}, {"sql": "SELECT 1", "budget": 999}):
                rejected = await client.call_tool(tool.name, bad)
                assert rejected.isError and "sensitive-connection-info" not in str(rejected)
            sql = '-- "שלום"\nDROP TABLE orders;'
            result = await client.call_tool(tool.name, {"sql": sql})
            assert not result.isError  # A block is a successful policy decision.
            assert result.structuredContent == {"block": True, "received": sql, "alternative": {"equivalent": False}}
            assert json.loads(result.content[0].text) == result.structuredContent

    asyncio.run(asyncio.wait_for(exchange(), timeout=30))
