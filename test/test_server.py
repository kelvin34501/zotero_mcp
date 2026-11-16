import json
from pathlib import Path
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError

from zotero_mcp.client import ZoteroClient
from zotero_mcp.server import create_server

EXPECTED_TOOLS = {"zotero_search_items", "zotero_get_item", "zotero_list_collections",
                  "zotero_list_collection_items", "zotero_get_children", "zotero_get_fulltext"}


async def test_tools_are_read_only_and_validate_before_network():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, headers={"Content-Type": "application/json"},
                              stream=httpx.ByteStream(json.dumps({"key": "ABCD1234"}).encode()))
    server = create_server(ZoteroClient(transport=httpx.MockTransport(handler)))
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    assert all(tool.annotations.read_only_hint is True for tool in tools)
    assert all(tool.annotations.open_world_hint is False for tool in tools)
    with pytest.raises(ToolError):
        await server.call_tool("zotero_get_item", {"item_key": "../../secret"})
    assert not calls
    valid = await server.call_tool("zotero_get_item", {"item_key": "ABCD1234"})
    assert not valid.is_error
    assert len(calls) == 1


async def test_stdio_protocol_and_schema():
    # Real subprocess and SDK handshake; invalid calls never contact Zotero.
    src = str(Path(__file__).resolve().parents[1] / "src")
    params = StdioServerParameters(command=sys.executable, args=["-m", "zotero_mcp"], env={"PYTHONPATH": src})
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            result = await session.list_tools()
            assert {tool.name for tool in result.tools} == EXPECTED_TOOLS
            bad_key = await session.call_tool("zotero_get_item", {"item_key": "../../secret"})
            assert bad_key.is_error
            bad_limit = await session.call_tool("zotero_search_items", {"limit": 10000})
            assert bad_limit.is_error


async def test_expected_api_error_remains_actionable_without_body():
    client = ZoteroClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(503, text="PRIVATE_UPSTREAM_DETAILS")))
    with pytest.raises(ToolError, match="HTTP 503") as error:
        await create_server(client).call_tool("zotero_get_item", {"item_key": "ABCD1234"})
    assert "PRIVATE_UPSTREAM_DETAILS" not in str(error.value)
