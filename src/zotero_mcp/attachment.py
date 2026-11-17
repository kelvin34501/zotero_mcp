"""Private PDF downloads, resumable stored-file uploads, and guarded indexing."""

import asyncio
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

from pydantic import BaseModel, ConfigDict, Field

from .client import ZoteroError
from .library import LibraryService, key
from .local_api import ApiError, creation_key
from .ocr_state import FileLock, PdfError, atomic_json, file_hash, read_json


class Transfer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    transfer_id: str = Field(pattern=r"^transfer-[a-f0-9]{24}$")
    server_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    attachment_key: str = Field(pattern=r"^[A-Z0-9]{8}$")
    parent_key: str | None = Field(default=None, pattern=r"^[A-Z0-9]{8}$")
    title: str = Field(max_length=1000)
    filename: str = Field(max_length=200)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    md5: str = Field(pattern=r"^[a-f0-9]{32}$")
    expected_md5: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    expected_version: int | None = Field(default=None, ge=0)
    phase: str = Field(pattern=r"^(create|authorize|upload|register|complete)$")
    state: str = Field(default="pending", pattern=r"^(pending|needs_authorization|failed|uncertain|succeeded)$")
    error: str | None = Field(default=None, max_length=500)


def md5_file(path):
    # MD5 is required by Zotero's file protocol, not used for security decisions.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "md5").hexdigest()


class AttachmentService:
    def __init__(self, pdf, library: LibraryService | None, http):
        self.pdf, self.library, self.http = pdf, library, http
        self.active = set()
        self._tasks = {}
        self._errors = {}
        self._progress = {}
        self._closed = False

    async def close(self):
        """Stop active transfers before the PDF workspace lock is released."""
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def download(self, url):
        self.pdf._claim_workspace()
        if self.pdf._active >= 8:
            raise PdfError("PDF queue is full.")
        self.pdf._active += 1
        directory = Path(tempfile.mkdtemp(prefix="download-", dir=self.pdf.workspace))
        try:
            maximum = (self.pdf.max_input_mib or 128) * 1024**2
            if shutil.disk_usage(directory).free < maximum + 64 * 1024**2:
                raise PdfError("Insufficient disk space for the bounded download.")
            partial = directory / "download.partial"
            with partial.open("xb") as output:
                partial.chmod(0o600)
                _, info = await self.http.fetch(url, limit=maximum, destination=output, timeout=180)
                output.flush()
                os.fsync(output.fileno())
            with partial.open("rb") as incoming:
                if b"%PDF-" not in incoming.read(1024):
                    raise PdfError("Downloaded content is not a PDF; the URL may be a landing or login page.")
            partial.replace(directory / "input.pdf")
            digest = await asyncio.to_thread(file_hash, directory / "input.pdf")
            atomic_json(directory / "request.json", {"operation": "inspect", "source_sha256": digest,
                                                     "page": 1, "page_count": 1})
            report = await self.pdf._worker(directory, 60)
            result = {"output_path": str(directory / "input.pdf"), "source_host": info["host"],
                      "bytes": info["bytes"], "sha256": digest, "total_pages": report["total_pages"]}
            atomic_json(directory / "download.json", result)
            return result
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        finally:
            self.pdf._active -= 1

    def directory(self, transfer_id):
        if not re.fullmatch(r"transfer-[a-f0-9]{24}", transfer_id):
            raise ApiError("Invalid attachment transfer ID.")
        directory = self.pdf.workspace / transfer_id
        if directory.is_symlink() or not directory.is_dir():
            raise ApiError("Unknown attachment transfer ID.")
        return directory

    def load(self, transfer_id):
        try:
            value = Transfer.model_validate(read_json(self.directory(transfer_id) / "transfer.json"))
            if value.transfer_id != transfer_id or not self.valid_filename(value.filename):
                raise ValueError
            return value
        except (ValueError, PdfError):
            raise ApiError("Invalid or corrupt attachment transfer record.") from None

    @staticmethod
    def valid_filename(filename):
        return (isinstance(filename, str) and 1 <= len(filename) <= 200 and filename.lower().endswith(".pdf")
                and not any(c in filename for c in ("/", "\\", "\x00")) and all(ord(c) >= 32 for c in filename))

    def save(self, transfer):
        try:
            atomic_json(self.directory(transfer.transfer_id) / "transfer.json", transfer.model_dump())
        except OSError:
            raise ApiError("Cannot save attachment transfer; inspect the target before retrying.", uncertain=True) from None

    def status(self, transfer_id):
        transfer = self.load(transfer_id)
        active = transfer_id in self.active and transfer.state == "pending"
        state, error = transfer.state, transfer.error
        if transfer_id in self._errors:
            state, error = "uncertain", self._errors[transfer_id]
        elif state == "pending" and not active:
            state, error = "uncertain", "Transfer is not running; inspect or explicitly resume its saved phase."
        try:
            total = (self.directory(transfer_id) / "input.pdf").stat().st_size
        except OSError:
            total = None
        sent = (total if transfer.phase in ("register", "complete") else
                self._progress.get(transfer_id, 0))
        return {"transfer_id": transfer_id, "state": state, "phase": transfer.phase,
                "attachment_key": transfer.attachment_key, "server_id": transfer.server_id,
                "version": transfer.expected_version, "source_sha256": transfer.source_sha256,
                "md5": transfer.md5, "error": error, "index_updated": False,
                "active": active, "bytes_sent": sent, "total_bytes": total}

    async def start(self, path, server_id, request_id, *, filename="paper.pdf", title="PDF",
                    parent_key=None, attachment_key=None, expected_version=None, expected_md5=None,
                    background=False):
        if self._closed:
            raise ApiError("Attachment service has closed; reconnect to the server.")
        self.pdf._claim_workspace()
        if self.pdf._active >= 8:
            raise PdfError("PDF queue is full.")
        object_key, _ = creation_key(server_id, request_id, "items")
        if not self.valid_filename(filename) or not isinstance(title, str) or len(title) > 1000:
            raise ApiError("Use a bare .pdf filename and a title of at most 1000 characters.")
        if attachment_key:
            key(attachment_key)
            if expected_version is None:
                raise ApiError("Replacement needs the expected attachment version and file hash.")
            if expected_md5 is not None and not re.fullmatch(r"[a-f0-9]{32}", expected_md5):
                raise ApiError("Expected MD5 must be a lowercase 32-character hash or null for a missing file.")
        elif parent_key:
            await self.library.get("items", key(parent_key), server_id)
        if self.pdf._active >= 8:
            raise PdfError("PDF queue is full.")
        transfer_id = "transfer-" + hashlib.sha256((server_id + ":" + request_id).encode()).hexdigest()[:24]
        directory = self.pdf.workspace / transfer_id
        if directory.exists():
            raise ApiError(f"This request_id already has transfer {transfer_id}; inspect or resume it.")
        directory.mkdir(mode=0o700)
        lock = FileLock(directory / ".transfer.lock")
        self.pdf._active += 1
        try:
            digest = await asyncio.to_thread(self.pdf._snapshot, path, directory)
            if (directory / "input.pdf").stat().st_size >= 4 * 1024**3:
                raise ApiError("Zotero local uploads require a file smaller than 4 GiB.")
            atomic_json(directory / "request.json", {"operation": "inspect", "source_sha256": digest,
                                                     "page": 1, "page_count": 1})
            await self.pdf._worker(directory, 60)
            transfer = Transfer(transfer_id=transfer_id, server_id=server_id, request_id=request_id,
                attachment_key=attachment_key or object_key, parent_key=parent_key, title=title, filename=filename,
                source_sha256=digest, md5=await asyncio.to_thread(md5_file, directory / "input.pdf"),
                expected_md5=expected_md5, expected_version=expected_version,
                phase="authorize" if attachment_key else "create")
            self.save(transfer)
        except BaseException:
            lock.close()
            shutil.rmtree(directory, ignore_errors=True)
            raise
        finally:
            lock.close()
            self.pdf._active -= 1
        return await self.resume(transfer_id, background=background)

    async def target(self, transfer):
        current = await self.library.checked("items", transfer.attachment_key, transfer.server_id, transfer.expected_version)
        data = current["data"]
        if data.get("itemType") != "attachment" or data.get("linkMode") not in ("imported_file", "imported_url"):
            raise ApiError("Only stored-file attachments can receive an upload.")
        if data.get("md5") != transfer.expected_md5:
            raise ApiError("Attachment hash changed; refresh before replacement.", status=412)
        return current

    async def resume(self, transfer_id, *, background=False):
        if self._closed:
            raise ApiError("Attachment service has closed; reconnect to the server.")
        self.pdf._claim_workspace()
        if transfer_id in self.active:
            return self.status(transfer_id)
        if self.pdf._active >= 8:
            raise PdfError("PDF queue is full.")
        directory = self.directory(transfer_id)
        lock = FileLock(directory / ".transfer.lock")
        try:
            transfer = self.load(transfer_id)
            if transfer.phase == "complete":
                lock.close()
                return self.status(transfer_id)
            transfer.state, transfer.error = "pending", None
            self.save(transfer)
        except BaseException:
            lock.close()
            raise
        self._errors.pop(transfer_id, None)
        self.pdf._active += 1
        self.active.add(transfer_id)
        task = asyncio.create_task(self._resume(transfer_id))
        self._tasks[transfer_id] = task
        task.add_done_callback(lambda done: self._finished(transfer_id, lock, done))
        if background:
            return self.status(transfer_id)
        return await task

    def _finished(self, transfer_id, lock, task):
        # A task cancelled before its first instruction never enters the worker's
        # try/finally. Own locks/admission here, and always retrieve its exception.
        error = None
        if task.cancelled():
            error = "Transfer interrupted; inspect or explicitly resume its saved phase."
        elif task.exception() is not None:
            error = "Transfer stopped unexpectedly; inspect or explicitly resume its saved phase."
        try:
            if error:
                self._errors[transfer_id] = error
                transfer = self.load(transfer_id)
                if transfer.phase != "complete":
                    transfer.state, transfer.error = "uncertain", error
                    self.save(transfer)
                self._errors.pop(transfer_id, None)
        except Exception:
            # No raw exception, request, path, or credential is logged by a task callback.
            self._errors[transfer_id] = error or "Cannot save transfer state; inspect before resuming."
        finally:
            lock.close()
            self.active.discard(transfer_id)
            self._tasks.pop(transfer_id, None)
            self._progress.pop(transfer_id, None)
            self.pdf._active -= 1

    async def _resume(self, transfer_id):
        directory = self.directory(transfer_id)
        transfer = None
        try:
            transfer = self.load(transfer_id)
            if await asyncio.to_thread(file_hash, directory / "input.pdf") != transfer.source_sha256:
                raise ApiError("Attachment snapshot changed; transfer refused.")
            api = self.library.api
            if transfer.phase == "complete":
                return self.status(transfer_id)
            fields = {"title": transfer.title, "filename": transfer.filename, "contentType": "application/pdf",
                      "linkMode": "imported_file", "tags": [], "collections": [], "relations": {}}
            if transfer.parent_key:
                fields["parentItem"] = transfer.parent_key
            if transfer.phase == "create":
                try:
                    existing = await self.library.get("items", transfer.attachment_key, transfer.server_id)
                except ApiError as error:
                    if error.status != 404:
                        raise
                    result = await self.library.create("items", fields, transfer.server_id, transfer.request_id,
                                                       item_type="attachment", attachment=True)
                    if not result["succeeded"]:
                        raise ApiError("Attachment item creation failed; inspect its key before retrying.")
                    existing = await self.library.get("items", transfer.attachment_key, transfer.server_id)
                else:
                    if any(existing["data"].get(name) != value for name, value in fields.items()):
                        raise ApiError("Creation key already belongs to a different or modified attachment.", status=412)
                transfer.expected_version, transfer.phase = existing["version"], "authorize"
                self.save(transfer)
            # Recover a registration that succeeded before its response/checkpoint was saved.
            if transfer.phase == "register":
                current = await self.library.get("items", transfer.attachment_key, transfer.server_id)
                if current["data"].get("md5") == transfer.md5 and current["data"].get("filename") == transfer.filename:
                    transfer.expected_version, transfer.phase, transfer.state = current["version"], "complete", "succeeded"
                    self.save(transfer)
                    api.credentials.remove(transfer_id)
                    return self.status(transfer_id)
            await self.target(transfer)
            secret = api.credentials.read(transfer_id) if transfer.phase in ("upload", "register") else None
            if secret and (not isinstance(secret.get("key"), str) or
                           not re.fullmatch(r"[A-Za-z0-9]{32}", secret["key"]) or
                           type(secret.get("expires")) not in (float, int)):
                raise ApiError("Invalid saved upload credential; clear it and resume authorization.")
            if secret and (secret.get("server_id") != transfer.server_id or secret.get("expires", 0) < time.time()):
                api.credentials.remove(transfer_id)
                secret = None
            if transfer.phase in ("upload", "register") and secret is None:
                transfer.phase = "authorize"
                self.save(transfer)
            precondition = {"If-Match": transfer.expected_md5} if transfer.expected_md5 else {"If-None-Match": "*"}
            endpoint = f"/api/users/0/items/{transfer.attachment_key}/file"
            if transfer.phase == "authorize":
                upload, _ = await api.request("POST", endpoint, server_id=transfer.server_id, authenticated=True,
                    headers=precondition, form={"md5": transfer.md5, "filename": transfer.filename,
                        "filesize": (directory / "input.pdf").stat().st_size,
                        "mtime": (directory / "input.pdf").stat().st_mtime_ns // 1000000,
                        "contentType": "application/pdf"})
                if not isinstance(upload, dict):
                    raise ApiError("Unexpected local upload authorization response.")
                if upload.get("exists") == 1:
                    current = await self.library.get("items", transfer.attachment_key, transfer.server_id)
                    if current["data"].get("md5") != transfer.md5:
                        raise ApiError("Zotero reported an inconsistent completed upload.", uncertain=True)
                    transfer.expected_version, transfer.phase, transfer.state = current["version"], "complete", "succeeded"
                    self.save(transfer)
                    return self.status(transfer_id)
                upload_key = upload.get("uploadKey", "")
                if (not re.fullmatch(r"[A-Za-z0-9]{32}", upload_key) or upload.get("prefix") != "" or
                    upload.get("suffix") != ""):
                    raise ApiError("Unexpected local upload authorization response.")
                # Ignore the returned URL entirely. Credentials/bytes only go to the fixed local origin.
                secret = {"server_id": transfer.server_id, "key": upload_key, "expires": time.time() + 3500}
                api.credentials.write(transfer_id, secret)
                transfer.phase = "upload"
                self.save(transfer)
            if transfer.phase == "upload":
                self._progress[transfer_id] = 0
                async def chunks():
                    with (directory / "input.pdf").open("rb") as incoming:
                        while chunk := await asyncio.to_thread(incoming.read, 65536):
                            yield chunk
                            self._progress[transfer_id] += len(chunk)
                await api.request("POST", "/api/local/uploads/" + secret["key"], content=chunks(), timeout=600,
                                  headers={"Content-Type": "application/pdf",
                                           "Content-Length": str((directory / "input.pdf").stat().st_size)})
                transfer.phase = "register"
                self.save(transfer)
            await self.target(transfer)
            await api.request("POST", endpoint, server_id=transfer.server_id, authenticated=True,
                              headers=precondition, form={"upload": secret["key"]})
            current = await self.library.get("items", transfer.attachment_key, transfer.server_id)
            if current["data"].get("md5") != transfer.md5:
                raise ApiError("Uploaded attachment could not be verified; inspect before retrying.", uncertain=True)
            transfer.expected_version, transfer.phase, transfer.state = current["version"], "complete", "succeeded"
            self.save(transfer)
            api.credentials.remove(transfer_id)
            return self.status(transfer_id)
        except asyncio.CancelledError:
            if transfer:
                transfer.state, transfer.error = "uncertain", "Transfer interrupted; resume to inspect and continue its saved phase."
                self.save(transfer)
            raise
        except (ZoteroError, PdfError) as error:
            if transfer is None:
                raise
            transfer.state = ("needs_authorization" if getattr(error, "status", None) == 401 else
                              "uncertain" if getattr(error, "uncertain", False) else "failed")
            transfer.error = str(error)
            if getattr(error, "status", None) in (400, 404) and transfer.phase in ("upload", "register"):
                self.library.api.credentials.remove(transfer_id)
                transfer.phase = "authorize"
                transfer.error = "Upload token was rejected or expired; resume to request a new upload token."
            self.save(transfer)
            return self.status(transfer_id)

    async def index(self, path, object_key, server_id, expected_version, expected_md5, expected_library_version):
        # Snapshot + engine extraction are isolated and bounded like ordinary PDF operations.
        report = await self.pdf.run(path, "index_text")
        source = Path(report["output_path"]).parent / "input.pdf"
        digest = await asyncio.to_thread(md5_file, source)
        if digest != expected_md5:
            raise ApiError("Index source does not match the expected attachment MD5.")
        current = await self.library.checked("items", key(object_key), server_id, expected_version)
        if current["data"].get("md5") != expected_md5 or current["data"].get("contentType") != "application/pdf":
            raise ApiError("Attachment changed or is not a PDF; indexing refused.", status=412)
        content = Path(report["output_path"]).read_text(encoding="utf-8")
        data, _ = await self.library.api.request("POST", "/api/users/0/fulltext", server_id=server_id,
            authenticated=True, headers={"If-Unmodified-Since-Version": str(expected_library_version)},
            data=[{"key": object_key, "content": content, "indexedPages": report["total_pages"],
                   "totalPages": report["total_pages"]}])
        from .local_api import batch_result
        return {"attachment_key": object_key, "server_id": server_id, **batch_result(data),
                "indexed_pages": report["total_pages"], "characters": len(content)}
