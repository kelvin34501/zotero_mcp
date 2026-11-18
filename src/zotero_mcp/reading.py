"""Packaged Zotero-specific reading instructions, exposed without library access."""

from importlib.resources import files

from mcp.server import MCPServer


def register_reading_guides(server: MCPServer) -> None:
    root = files("zotero_mcp").joinpath("skill", "zotero-paper-reading")

    @server.resource("zotero://skills/paper-reading", name="zotero-paper-reading",
                     description="Zotero library paper-reading skill and language guide entry points.",
                     mime_type="text/markdown")
    def reading_skill() -> str:
        return root.joinpath("SKILL.md").read_text(encoding="utf-8")

    @server.resource("zotero://skills/paper-reading/zh", name="zotero-paper-reading-zh",
                     description="中文 Zotero 论文速读与技术细节核查指引。", mime_type="text/markdown")
    def chinese_guide() -> str:
        return root.joinpath("references", "zh.md").read_text(encoding="utf-8")

    @server.resource("zotero://skills/paper-reading/en", name="zotero-paper-reading-en",
                     description="English Zotero paper reading and technical detail guide.",
                     mime_type="text/markdown")
    def english_guide() -> str:
        return root.joinpath("references", "en.md").read_text(encoding="utf-8")

    @server.prompt(name="zotero_paper_reading_zh",
                   description="通过 Zotero MCP 速读所选论文，分层理解并核查实现细节；不自动保存笔记。")
    def chinese_prompt() -> str:
        return chinese_guide()

    @server.prompt(name="zotero_paper_reading_en",
                   description="Read the selected Zotero paper in layers with a technical detail audit; no automatic note saving.")
    def english_prompt() -> str:
        return english_guide()
