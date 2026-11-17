"""Explicit opt-in tools for library writes, attachments, and public metadata."""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import ZoteroError
from .ocr_state import PdfError
from .metadata import identifier

Key = Annotated[str, Field(pattern=r"^[A-Z0-9]{8}$")]
Server = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Version = Annotated[int, Field(ge=0, le=2**53-1, strict=True)]
RequestId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
TransferId = Annotated[str, Field(pattern=r"^transfer-[a-f0-9]{24}$")]
FilePath = Annotated[str, Field(min_length=1, max_length=4096)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Kind = Literal["doi", "isbn", "pmid", "arxiv"]
Identifier = Annotated[str, Field(min_length=1, max_length=600)]
Fields = Annotated[dict[str, Any], Field(min_length=1, max_length=100)]

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
EDIT = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
LOOKUP = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
ENRICH = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)
DOWNLOAD = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)


async def call(awaitable):
    try:
        return await awaitable
    except (ZoteroError, PdfError) as error:
        raise ToolError(str(error)) from None


def register_extended(server, *, zotero, pdf, library, metadata, attachments, downloads):
    if library:
        @server.tool(annotations=READ)
        async def zotero_write_context(kind: Literal["items", "collections"] | None = None,
                                       object_key: Key | None = None) -> dict:
            """Read the current server ID and library version; optionally include an editable object/version.
            Use these exact server/version values in write calls. This does not request authorization.
            """
            if (kind is None) != (object_key is None):
                raise ToolError("Provide kind and object_key together.")
            return await call(library.api.context(kind=kind, key=object_key))

        @server.tool(annotations=WRITE)
        async def zotero_authorize_write(server_id: Server) -> dict:
            """Request Zotero's Allow/Always Allow/Deny dialog for zotero_mcp. May wait up to two minutes.
            Only remembered keys are persisted in credential/. Keys are never returned by this tool.
            Single-use grants may require another explicit authorization between upload phases.
            """
            return await call(library.api.authorize(server_id))

        @server.tool(annotations=READ)
        async def zotero_item_schema(item_type: Annotated[str, Field(pattern=r"^[A-Za-z]{1,40}$")], server_id: Server) -> dict:
            """Read supported fields and creator types from the running Zotero instance."""
            return await call(library.schema(item_type, server_id))

        @server.tool(annotations=WRITE)
        async def zotero_create_item(item_type: Annotated[str, Field(pattern=r"^[A-Za-z]{1,40}$")],
                                     fields: Fields, server_id: Server, request_id: RequestId) -> dict:
            """Create an item or note. Use item_type='note' and fields.note/parentItem for a child note.
            request_id determines a stable key; keep it for recovery, never reuse it for another creation.
            Tags/collections can be supplied in fields. Use zotero_import_attachment for local PDF files.
            Inspect successful/failed results; a batch response can contain a per-object error.
            """
            if item_type == "attachment":
                raise ToolError("Use zotero_import_attachment for stored PDF attachments.")
            return await call(library.create("items", fields, server_id, request_id, item_type=item_type))

        @server.tool(annotations=EDIT)
        async def zotero_update_item(item_key: Key, changes: Fields, server_id: Server, expected_version: Version) -> dict:
            """Patch selected fields with an exact object-version check. Unspecified fields remain unchanged.
            Supports metadata, note HTML, tags, and collections; arrays replace the existing array.
            """
            return await call(library.update_item(item_key, changes, server_id, expected_version))

        @server.tool(annotations=EDIT)
        async def zotero_trash_item(item_key: Key, server_id: Server, expected_version: Version, restore: bool = False) -> dict:
            """Move an item to trash, or restore it. Never permanently deletes library data."""
            return await call(library.update_item(item_key, {"deleted": 0 if restore else 1}, server_id, expected_version))

        @server.tool(annotations=WRITE)
        async def zotero_create_collection(name: Annotated[str, Field(min_length=1, max_length=1000)],
                                           server_id: Server, request_id: RequestId, parent_key: Key | None = None) -> dict:
            """Create a named collection or subcollection using a stable request_id for recovery."""
            return await call(library.create("collections", {"name": name, "parentCollection": parent_key or False}, server_id, request_id))

        @server.tool(annotations=EDIT)
        async def zotero_update_collection(collection_key: Key, changes: Fields, server_id: Server,
                                           expected_version: Version) -> dict:
            """Rename or move a collection using name and/or parentCollection (false means top level)."""
            return await call(library.update_collection(collection_key, changes, server_id, expected_version))

        @server.tool(annotations=EDIT)
        async def zotero_set_collection_membership(item_key: Key, collection_key: Key, add: bool,
                                                  server_id: Server, expected_version: Version) -> dict:
            """Add/remove one collection membership while preserving the item's other memberships."""
            return await call(library.membership(item_key, collection_key, add, server_id, expected_version))

    if metadata:
        @server.tool(annotations=LOOKUP)
        async def metadata_lookup(kind: Kind, identifier_value: Identifier) -> dict:
            """Look up DOI/Crossref, ISBN/Open Library, PMID/PubMed, or arXiv metadata and paper URL candidates.
            Sends only the supplied identifier to public services. Returns provenance; never writes Zotero.
            """
            return await call(metadata.lookup(kind, identifier_value))

        @server.tool(annotations=READ)
        async def zotero_find_duplicates(kind: Kind, identifier_value: Identifier,
                                         start: Annotated[int, Field(ge=0, le=1000000, strict=True)] = 0) -> dict:
            """Find possible local duplicates by identifier; results require review and may be incomplete."""
            try:
                value = identifier(kind, identifier_value)
            except ZoteroError as error:
                raise ToolError(str(error)) from None
            result = await call(zotero.search(value, mode="everything", limit=25, start=start))
            return {"kind": kind, "identifier": value, "candidates": [
                {"key": row.get("key"), "version": row.get("version"), "title": row.get("data", {}).get("title"),
                 "item_type": row.get("data", {}).get("itemType")} for row in result["items"]],
                "next_start": result["next_start"], "review_required": True}

        if library:
            @server.tool(annotations=ENRICH)
            async def zotero_enrich_item(item_key: Key, server_id: Server, expected_version: Version,
                                         kind: Kind, identifier_value: Identifier, apply: bool = False,
                                         fields: Annotated[list[str], Field(max_length=50)] | None = None) -> dict:
                """Preview metadata changes with provenance and before/after values; default never writes.
                apply=true requires an explicit fields list and write authorization. Item type is preserved.
                Provider results are fetched again on each call; use zotero_update_item for an exact reviewed patch.
                """
                return await call(metadata.enrich(library, item_key, server_id, expected_version, kind,
                                                  identifier_value, apply=apply, fields=fields))

        if pdf:
            @server.tool(annotations=READ)
            async def pdf_identify(path: FilePath, page_count: Annotated[int, Field(ge=1, le=5, strict=True)] = 3) -> dict:
                """Inspect PDF metadata and identifier candidates in the first pages. No OCR or external upload.
                Candidates can belong to cited papers; choose one explicitly for metadata_lookup.
                """
                return await call(pdf.run(path, "identify", page_count=page_count))

    if attachments and library:
        @server.tool(annotations=WRITE)
        async def zotero_import_attachment(path: FilePath, server_id: Server, request_id: RequestId,
                                            parent_key: Key | None = None,
                                            filename: Annotated[str, Field(max_length=200)] = "paper.pdf",
                                            title: Annotated[str, Field(max_length=1000)] = "PDF") -> dict:
            """Create a stored PDF attachment and upload its private snapshot. Preserves the local original.
            Returns a transfer ID after preparation; upload continues in the background.
            Poll zotero_transfer_status until inactive. More explicit authorization may be needed.
            Download first with paper_download if the source is a URL. Indexing is a separate explicit tool.
            """
            return await call(attachments.start(path, server_id, request_id, parent_key=parent_key,
                filename=filename, title=title, background=True))

        @server.tool(annotations=EDIT)
        async def zotero_replace_attachment(path: FilePath, attachment_key: Key, server_id: Server,
                                             expected_version: Version, expected_md5: Digest | None,
                                             request_id: RequestId,
                                             filename: Annotated[str, Field(max_length=200)] = "paper.pdf") -> dict:
            """Replace a stored attachment PDF using expected metadata version and stored MD5.
            Null MD5 means no stored file yet. Linked files are unsupported. Preserves the local input,
            replaces Zotero's stored file, and does not update its text index. No desktop file access.
            Returns after preparation; poll zotero_transfer_status for background completion.
            """
            return await call(attachments.start(path, server_id, request_id, attachment_key=attachment_key,
                expected_version=expected_version, expected_md5=expected_md5, filename=filename, background=True))

        @server.tool(annotations=WRITE)
        async def zotero_resume_transfer(transfer_id: TransferId) -> dict:
            """Resume a saved attachment upload phase. If needs_authorization, explicitly authorize first.
            Upload tokens expire; expired tokens restart upload authorization without duplicating the item.
            Returns immediately; poll zotero_transfer_status. An active transfer is not restarted.
            """
            return await call(attachments.resume(transfer_id, background=True))

        @server.tool(annotations=READ)
        async def zotero_transfer_status(transfer_id: TransferId) -> dict:
            """Read transfer phase, state, activity and upload bytes; never exposes credentials.
            Poll until inactive; only state='succeeded' confirms registration, regardless of bytes_sent.
            """
            try:
                return attachments.status(transfer_id)
            except (ZoteroError, PdfError) as error:
                raise ToolError(str(error)) from None

        @server.tool(annotations=EDIT)
        async def zotero_index_attachment(path: FilePath, attachment_key: Key, server_id: Server,
                                           expected_version: Version, expected_md5: Digest,
                                           expected_library_version: Version) -> dict:
            """Set Zotero's full-text index from a local PDF matching the stored attachment MD5.
            Use a searchable export for scans. Requires fresh item and library versions; no silent truncation.
            """
            return await call(attachments.index(path, attachment_key, server_id, expected_version,
                                                 expected_md5, expected_library_version))

    if attachments and downloads:
        @server.tool(annotations=DOWNLOAD)
        async def paper_download(url: Annotated[str, Field(min_length=1, max_length=4096)]) -> dict:
            """Download a publicly accessible HTTPS PDF into private local storage and validate it.
            Bounded redirects/size/time; no cookies, login or publisher access bypass. No Zotero writes.
            Returns a local path for inspection, OCR, or explicit attachment import.
            """
            return await call(attachments.download(url))
