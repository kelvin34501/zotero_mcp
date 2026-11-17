import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError

from zotero_mcp.attachment import AttachmentService
from zotero_mcp.library import LibraryService
from zotero_mcp.local_api import LocalAPI
from zotero_mcp.metadata import MetadataService
from zotero_mcp.pdf import PdfService
from zotero_mcp.public_http import PublicHTTP
from zotero_mcp.server import create_server
from fake_local_api import FakeZotero


async def test_extended_tool_annotations_validation_and_write_flow(tmp_path):
    fake = FakeZotero()
    fake.add()
    api = LocalAPI(tmp_path / "credential", transport=httpx.MockTransport(fake))
    library = LibraryService(api)
    pdf = PdfService([tmp_path], tmp_path / "work")
    http = PublicHTTP()
    metadata = MetadataService(http)
    server = create_server(pdf=pdf, library=library, metadata=metadata,
                           attachments=AttachmentService(pdf, library, http), downloads=True)
    try:
        tools = {tool.name: tool for tool in await server.list_tools()}
        assert len(tools) == 35
        assert tools["metadata_lookup"].annotations.open_world_hint is True
        assert tools["metadata_lookup"].annotations.read_only_hint is True
        assert tools["zotero_replace_attachment"].annotations.destructive_hint is True
        assert tools["zotero_update_item"].annotations.read_only_hint is False
        assert tools["zotero_authorize_write"].annotations.open_world_hint is False
        assert tools["paper_download"].annotations.read_only_hint is False
        with pytest.raises(ToolError):
            await server.call_tool("zotero_replace_attachment", {"path": "x", "attachment_key": "../../private",
                "server_id": fake.server_id, "expected_version": 10, "expected_md5": "a"*32, "request_id": "request-1234"})
        assert not fake.requests
        await server.call_tool("zotero_authorize_write", {"server_id": fake.server_id})
        result = await server.call_tool("zotero_update_item", {"item_key": "ABCD1234", "server_id": fake.server_id,
            "expected_version": 10, "changes": {"title": "Changed through MCP"}})
        assert not result.is_error
        assert fake.objects["items"]["ABCD1234"]["data"]["title"] == "Changed through MCP"
    finally:
        await pdf.close()


async def test_all_flags_real_stdio_discovery_without_authentication(tmp_path):
    # Use this checkout even when the child starts outside the repository.
    src = str(Path(__file__).resolve().parents[1] / "src")
    params = StdioServerParameters(command=sys.executable, args=["-m", "zotero_mcp", "--file-root", str(tmp_path),
        "--work-dir", str(tmp_path / "work"), "--enable-writes", "--enable-metadata", "--enable-downloads"],
        env={"PYTHONPATH": src}, cwd=str(tmp_path))
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert len(tools) == 35
            assert any(tool.name == "zotero_index_attachment" for tool in tools)
            invalid = await session.call_tool("metadata_lookup", {"kind": "doi", "identifier_value": "not-a-doi"})
            assert invalid.is_error
            invalid = await session.call_tool("paper_download", {"url": "https://127.0.0.1/private"})
            assert invalid.is_error


async def test_pdf_identification_uses_local_text_only(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path / "paper.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((40, 60), "Synthetic paper DOI: 10.1234/synthetic")
        document.set_metadata({"title": "Synthetic title"})
        document.save(path)
    pdf = PdfService([tmp_path], tmp_path / "work")
    try:
        result = await pdf.run(str(path), "identify", page_count=3)
        assert result["candidates"] == [{"kind": "doi", "identifier": "10.1234/synthetic", "confidence": "candidate"}]
        assert result["pdf_metadata"]["title"] == "Synthetic title"
        assert result["searched_pages"] == 1
    finally:
        await pdf.close()
