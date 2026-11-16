"""Exercise the real stdio server using reads only; never print library contents."""

import asyncio
import json
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    root = Path(__file__).resolve().parents[1]
    params = StdioServerParameters(command=sys.executable, args=["-m", "zotero_mcp"],
                                  env={"PYTHONPATH": str(root / "src")})
    async with stdio_client(params) as streams:
        async with ClientSession(*streams, read_timeout_seconds=20) as session:
            await session.initialize()
            tools = await session.list_tools()
            print(f"Stdio handshake OK; {len(tools.tools)} tools.")

            async def call(name, arguments):
                result = await session.call_tool(name, arguments)
                if result.is_error:
                    raise RuntimeError(f"{name} failed: " + " ".join(getattr(c, "text", "") for c in result.content))
                return result.structured_content

            page = await call("zotero_search_items", {"limit": 25})
            collections = await call("zotero_list_collections", {"limit": 1})
            print(json.dumps({"items_total": page["total_results"], "collections_total": collections["total_results"]}))
            if collections["items"]:
                await call("zotero_list_collection_items", {"collection_key": collections["items"][0]["key"], "limit": 1})
                print("Collection item read OK.")
            attachments = []
            for item in page["items"]:
                if item.get("data", {}).get("itemType") == "attachment":
                    attachments.append(item)
            if page["items"]:
                await call("zotero_get_item", {"item_key": page["items"][0]["key"]})
                print("Item read OK.")
            for item in page["items"][:5]:
                children = await call("zotero_get_children", {"item_key": item["key"], "limit": 25})
                attachments.extend(child for child in children["items"] if child.get("data", {}).get("itemType") == "attachment")
            print("Child item reads OK.")
            for attachment in attachments[:10]:
                try:
                    text = await call("zotero_get_fulltext", {"attachment_key": attachment["key"], "max_chars": 100})
                except RuntimeError as error:
                    if "not indexed" in str(error) or "did not return indexed" in str(error):
                        continue
                    raise
                print(f"Indexed full text OK; returned {len(text['content'])} characters (content withheld).")
                break
            else:
                print("Full-text live check skipped: no indexed attachment in the bounded sample.")


if __name__ == "__main__":
    asyncio.run(main())
