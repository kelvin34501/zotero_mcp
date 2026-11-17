"""Background attachment behavior through registered tools and server shutdown."""

import asyncio
import json
import os
from pathlib import Path
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from fake_local_api import FakeZotero
from zotero_mcp.attachment import AttachmentService
from zotero_mcp.library import LibraryService
from zotero_mcp.local_api import LocalAPI
from zotero_mcp.pdf import PdfService
from zotero_mcp.server import create_server


def payload(result):
    assert not result.is_error, result
    return result.structured_content or json.loads(result.content[0].text)


async def test_mcp_returns_transfer_id_and_shutdown_preserves_recovery(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((40, 60), "Synthetic attachment")
        document.save(path)
    fake = FakeZotero()
    api = LocalAPI(tmp_path / "credential", transport=httpx.MockTransport(fake))
    library = LibraryService(api)
    pdf = PdfService([tmp_path], tmp_path / "work")
    attachments = AttachmentService(pdf, library, None)
    server = create_server(pdf=pdf, library=library, attachments=attachments)
    reached = asyncio.Event()
    async def delayed(request):
        if request.url.path.startswith("/api/local/uploads/"):
            reached.set()
            await asyncio.Event().wait()
        return await fake(request)
    async with server.settings.lifespan(server):
        await server.call_tool("zotero_authorize_write", {"server_id": fake.server_id})
        api.transport = httpx.MockTransport(delayed)
        result = await asyncio.wait_for(server.call_tool("zotero_import_attachment", {
            "path": str(path), "server_id": fake.server_id, "request_id": "mcp-background"}), 5)
        started = payload(result)
        assert started["active"] and started["state"] == "pending"
        transfer_id = started["transfer_id"]
        await asyncio.wait_for(reached.wait(), 5)
        status = payload(await server.call_tool("zotero_transfer_status", {"transfer_id": transfer_id}))
        assert status["active"] and status["phase"] == "upload"
        assert payload(await server.call_tool("zotero_resume_transfer", {"transfer_id": transfer_id}))["active"]
    assert not attachments._tasks and pdf._active == 0 and pdf._workspace_lock is None
    assert attachments.status(transfer_id)["state"] == "uncertain"
    # A new process/service can claim the workspace and explicitly resume.
    reopened_pdf = PdfService([tmp_path], tmp_path / "work")
    reopened = AttachmentService(reopened_pdf, library, None)
    api.transport = httpx.MockTransport(fake)
    try:
        assert (await reopened.resume(transfer_id))["state"] == "succeeded"
        assert len(fake.objects["items"]) == 1
    finally:
        await reopened.close()
        await reopened_pdf.close()


async def test_background_upload_survives_stdio_tool_response(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as document:
        document.new_page()
        document.save(path)
    # The child serves real MCP stdio, with all Zotero requests intercepted by the
    # synthetic fixture. A delayed upload outlives the import tool's request scope.
    script = """
import asyncio, sys
from pathlib import Path
import httpx
from fake_local_api import FakeZotero
from zotero_mcp.attachment import AttachmentService
from zotero_mcp.library import LibraryService
from zotero_mcp.local_api import LocalAPI
from zotero_mcp.pdf import PdfService
from zotero_mcp.server import create_server
root = Path(sys.argv[1])
fake = FakeZotero()
async def handler(request):
    if request.url.path.startswith('/api/local/uploads/'):
        await asyncio.sleep(0.3)
    return await fake(request)
api = LocalAPI(root / 'credential', transport=httpx.MockTransport(handler))
library = LibraryService(api)
pdf = PdfService([root], root / 'work')
attachments = AttachmentService(pdf, library, None)
create_server(pdf=pdf, library=library, attachments=attachments).run()
"""
    root = Path(__file__).resolve().parents[1]
    params = StdioServerParameters(command=sys.executable, args=["-c", script, str(tmp_path)],
        cwd=str(tmp_path), env={"PYTHONPATH": os.pathsep.join([str(root / "src"), str(root / "test")])})
    async with asyncio.timeout(15), stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            payload(await session.call_tool("zotero_authorize_write", {"server_id": "synthetic-server"}))
            started = payload(await session.call_tool("zotero_import_attachment", {
                "path": str(path), "server_id": "synthetic-server", "request_id": "stdio-background"}))
            assert started["active"] and started["state"] == "pending"
            while True:
                status = payload(await session.call_tool("zotero_transfer_status", {
                    "transfer_id": started["transfer_id"]}))
                if not status["active"]:
                    break
                await asyncio.sleep(0.02)
            assert status["state"] == "succeeded"
            assert status["bytes_sent"] == status["total_bytes"] == path.stat().st_size
