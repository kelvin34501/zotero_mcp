"""Reading guides must be discoverable offline through the actual MCP protocol."""

from importlib.resources import files
from pathlib import Path
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError

from zotero_mcp.client import ZoteroClient
from zotero_mcp.server import create_server


async def test_guide_retrieval_never_accesses_library():
    def unexpected_request(request):
        pytest.fail("Reading instructions must not access the library")

    server = create_server(ZoteroClient(transport=httpx.MockTransport(unexpected_request)))
    root = files("zotero_mcp").joinpath("skill", "zotero-paper-reading")
    for language in ("zh", "en"):
        prompt = await server.get_prompt(f"zotero_paper_reading_{language}")
        expected = root.joinpath("references", f"{language}.md").read_text(encoding="utf-8")
        assert len(prompt.messages) == 1
        assert prompt.messages[0].role == "user"
        assert prompt.messages[0].content.text == expected
        resource = list(await server.read_resource(f"zotero://skills/paper-reading/{language}"))
        assert resource[0].content == expected
        assert resource[0].mime_type == "text/markdown"


async def test_reading_guides_over_stdio_from_another_directory(tmp_path):
    src = str(Path(__file__).resolve().parents[1] / "src")
    params = StdioServerParameters(command=sys.executable, args=["-m", "zotero_mcp"],
                                  env={"PYTHONPATH": src}, cwd=str(tmp_path))
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            initialized = await session.initialize()
            assert initialized.capabilities.prompts is not None
            assert initialized.capabilities.resources is not None
            prompts = await session.list_prompts()
            assert {prompt.name for prompt in prompts.prompts} == {
                "zotero_paper_reading_zh", "zotero_paper_reading_en"}
            assert all(not prompt.arguments for prompt in prompts.prompts)
            resources = await session.list_resources()
            assert {str(resource.uri) for resource in resources.resources} == {
                "zotero://skills/paper-reading", "zotero://skills/paper-reading/zh",
                "zotero://skills/paper-reading/en"}
            entry = await session.read_resource("zotero://skills/paper-reading")
            assert entry.contents[0].mime_type == "text/markdown"
            for language in ("zh", "en"):
                prompt = await session.get_prompt(f"zotero_paper_reading_{language}")
                resource = await session.read_resource(f"zotero://skills/paper-reading/{language}")
                assert prompt.messages[0].content.text == resource.contents[0].text
            # Static resources must not provide arbitrary file access.
            with pytest.raises(MCPError, match="Unknown resource"):
                await session.read_resource("zotero://skills/paper-reading/credential")
