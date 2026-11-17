import asyncio
import json
from pathlib import Path
import stat

import httpx
import pytest

from zotero_mcp.attachment import AttachmentService, md5_file
from zotero_mcp.library import LibraryService
from zotero_mcp.local_api import ApiError, LocalAPI
from zotero_mcp.pdf import PdfError, PdfService
from zotero_mcp.public_http import PublicHTTP
from fake_local_api import FakeZotero

pymupdf = pytest.importorskip("pymupdf")


@pytest.fixture
async def setup(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    path = root / "synthetic.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((40, 60), "Synthetic searchable attachment")
        document.save(path)
    pdf = PdfService([root], tmp_path / "work")
    fake = FakeZotero()
    fake.add()
    api = LocalAPI(tmp_path / "credential", transport=httpx.MockTransport(fake))
    service = AttachmentService(pdf, LibraryService(api), PublicHTTP())
    yield fake, api, service, path
    await service.close()
    await pdf.close()


async def test_import_uploads_exact_snapshot_without_remote_url_or_secret_leak(setup):
    fake, api, service, path = setup
    before = path.read_bytes()
    await api.authorize(fake.server_id)
    result = await service.start(str(path), fake.server_id, "import-1234", parent_key="ABCD1234")
    assert result["state"] == "succeeded", result
    assert not result["active"]
    assert fake.pending["body"] == before
    assert path.read_bytes() == before
    assert not result["index_updated"]
    assert len(fake.objects["items"]) == 2
    assert all(r.url.host == "127.0.0.1" for r in fake.requests)
    raw_upload = [r for r in fake.requests if r.url.path.startswith("/api/local/uploads/")][0]
    assert "Zotero-API-Key" not in raw_upload.headers
    assert not (api.credentials.directory / (result["transfer_id"] + ".json")).exists()
    for artifact in service.directory(result["transfer_id"]).glob("*.json"):
        assert fake.secret not in artifact.read_text()
        assert fake.upload_key not in artifact.read_text()
    assert fake.secret not in json.dumps(result) and fake.upload_key not in json.dumps(result)


async def test_background_import_returns_before_upload_and_reports_progress(setup):
    fake, api, service, path = setup
    await api.authorize(fake.server_id)
    reached, release = asyncio.Event(), asyncio.Event()
    async def delayed(request):
        if request.url.path.startswith("/api/local/uploads/"):
            reached.set()
            await release.wait()
        return await fake(request)
    api.transport = httpx.MockTransport(delayed)
    result = await service.start(str(path), fake.server_id, "background-import", background=True)
    transfer_id = result["transfer_id"]
    assert result["state"] == "pending" and result["active"]
    assert result["phase"] == "create" and result["bytes_sent"] == 0
    task = service._tasks[transfer_id]
    await asyncio.wait_for(reached.wait(), 5)
    status = service.status(transfer_id)
    assert status["phase"] == "upload" and status["active"]
    assert status["bytes_sent"] == status["total_bytes"] == path.stat().st_size
    assert not task.done()
    count = len(fake.requests)
    assert (await service.resume(transfer_id, background=True))["active"]
    assert len(fake.requests) == count and len(service._tasks) == 1
    release.set()
    await asyncio.wait_for(task, 5)
    status = service.status(transfer_id)
    assert status["state"] == "succeeded" and not status["active"]
    assert not service._tasks and service.pdf._active == 0


@pytest.mark.parametrize("during_upload", [False, True])
async def test_background_shutdown_releases_locks_and_resumes_explicitly(setup, during_upload):
    fake, api, service, path = setup
    await api.authorize(fake.server_id)
    reached = asyncio.Event()
    async def delayed(request):
        if request.url.path.startswith("/api/local/uploads/"):
            reached.set()
            await asyncio.Event().wait()
        return await fake(request)
    api.transport = httpx.MockTransport(delayed)
    result = await service.start(str(path), fake.server_id, "background-shutdown", background=True)
    transfer_id = result["transfer_id"]
    if during_upload:
        await asyncio.wait_for(reached.wait(), 5)
    # Also exercises cancellation before the task's first instruction.
    await service.close()
    assert not service._tasks and not service.active and service.pdf._active == 0
    assert service.status(transfer_id)["state"] == "uncertain"
    assert service.load(transfer_id).state == "uncertain"
    with pytest.raises(ApiError, match="closed"):
        await service.resume(transfer_id)
    api.transport = httpx.MockTransport(fake)
    restarted = AttachmentService(service.pdf, service.library, service.http)
    try:
        result = await restarted.resume(transfer_id)
        assert result["state"] == "succeeded"
        assert len(fake.objects["items"]) == 2
        assert fake.pending["body"] == path.read_bytes()
    finally:
        await restarted.close()


async def test_background_errors_are_observable_and_do_not_leak_exceptions(setup):
    fake, api, service, path = setup
    await api.authorize(fake.server_id)
    async def broken(_):
        raise RuntimeError("PRIVATE unexpected exception with credential")
    api.transport = httpx.MockTransport(broken)
    result = await service.start(str(path), fake.server_id, "background-error", background=True)
    task = service._tasks[result["transfer_id"]]
    await asyncio.gather(task, return_exceptions=True)
    status = service.status(result["transfer_id"])
    assert status["state"] == "uncertain" and not status["active"]
    assert "PRIVATE" not in json.dumps(status)
    assert "unexpectedly" in status["error"]
    assert service.pdf._active == 0


async def test_background_transfer_reserves_capacity_before_task_starts(setup):
    fake, _, service, path = setup
    result = await service.start(str(path), fake.server_id, "background-capacity", background=True)
    assert service.pdf._active == 1
    service.pdf._active += 7  # Synthetic competing PDF jobs.
    try:
        with pytest.raises(PdfError, match="queue is full"):
            await service.start(str(path), fake.server_id, "over-capacity", background=True)
        # Status/resume of the already admitted transfer is still available.
        assert (await service.resume(result["transfer_id"], background=True))["active"]
    finally:
        service.pdf._active -= 7
        await service.close()
    assert service.pdf._active == 0


async def test_single_use_authorizations_resume_each_phase_after_restart(setup):
    fake, api, service, path = setup
    fake.remember = False
    await api.authorize(fake.server_id)
    result = await service.start(str(path), fake.server_id, "single-use-1234")
    assert result["state"] == "needs_authorization" and result["phase"] == "authorize"
    transfer_id = result["transfer_id"]
    await api.authorize(fake.server_id)
    result = await service.resume(transfer_id)
    assert result["state"] == "needs_authorization" and result["phase"] == "register"
    secret_file = api.credentials.directory / (transfer_id + ".json")
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert fake.upload_key in secret_file.read_text()
    assert fake.upload_key not in (service.directory(transfer_id) / "transfer.json").read_text()
    api2 = LocalAPI(api.credentials.directory, transport=httpx.MockTransport(fake))
    service2 = AttachmentService(service.pdf, LibraryService(api2), PublicHTTP())
    await api2.authorize(fake.server_id)
    completed = await service2.resume(transfer_id)
    assert completed["state"] == "succeeded", completed
    assert len(fake.objects["items"]) == 2
    assert not secret_file.exists()


async def test_uncertain_registration_recovers_without_duplicate_upload(setup):
    fake, api, service, path = setup
    await api.authorize(fake.server_id)
    fake.fail_register_response = True
    result = await service.start(str(path), fake.server_id, "lost-response-1234")
    assert result["state"] == "uncertain" and result["phase"] == "register"
    assert "SECRET" not in result["error"]
    count = len([r for r in fake.requests if r.method == "POST"])
    resumed = await service.resume(result["transfer_id"])
    assert resumed["state"] == "succeeded"
    assert count == len([r for r in fake.requests if r.method == "POST"])


async def test_replacement_preconditions_rechecked_before_registration(setup):
    fake, api, service, path = setup
    fake.add("FILE1234", "attachment", linkMode="imported_file", md5="a" * 32, filename="old.pdf", contentType="application/pdf")
    await api.authorize(fake.server_id)
    original = fake.__call__
    async def racing(request):
        response = await original(request)
        if request.url.path.startswith("/api/local/uploads/"):
            fake.objects["items"]["FILE1234"]["data"]["md5"] = "b" * 32
        return response
    api.transport = httpx.MockTransport(racing)
    result = await service.start(str(path), fake.server_id, "replace-race-1234", attachment_key="FILE1234",
                                 expected_version=10, expected_md5="a" * 32)
    assert result["state"] == "failed" and "hash changed" in result["error"]
    assert fake.objects["items"]["FILE1234"]["data"]["filename"] == "old.pdf"
    assert not any(b"upload=" in r.content for r in fake.requests if r.url.path.endswith("/file"))


@pytest.mark.parametrize("bad", ["version", "hash", "linked"])
async def test_invalid_replacement_refused_before_upload(setup, bad):
    fake, api, service, path = setup
    fake.add("FILE1234", "attachment", linkMode="linked_file" if bad == "linked" else "imported_file",
             md5="a" * 32, filename="old.pdf")
    await api.authorize(fake.server_id)
    result = await service.start(str(path), fake.server_id, "invalid-replace-1234", attachment_key="FILE1234",
                                 expected_version=9 if bad == "version" else 10,
                                 expected_md5="b" * 32 if bad == "hash" else "a" * 32)
    assert result["state"] == "failed"
    assert not any(r.url.path.endswith("/file") for r in fake.requests)


async def test_snapshot_corruption_and_duplicate_request_id_refused(setup):
    fake, api, service, path = setup
    result = await service.start(str(path), fake.server_id, "duplicate-id-1234")
    assert result["state"] == "needs_authorization"
    with pytest.raises(ApiError, match="already has transfer"):
        await service.start(str(path), fake.server_id, "duplicate-id-1234")
    (service.directory(result["transfer_id"]) / "input.pdf").write_bytes(b"changed")
    result = await service.resume(result["transfer_id"])
    assert result["state"] == "failed" and "snapshot changed" in result["error"]
    assert service.pdf._active == 0


async def test_expired_token_restarts_authorization_without_duplicate_item(setup):
    fake, api, service, path = setup
    fake.remember = False
    await api.authorize(fake.server_id)
    result = await service.start(str(path), fake.server_id, "expired-token-1234")
    await api.authorize(fake.server_id)
    result = await service.resume(result["transfer_id"])
    record = api.credentials.read(result["transfer_id"])
    record["expires"] = 0
    api.credentials.write(result["transfer_id"], record)
    fake.remember = True
    await api.authorize(fake.server_id)
    result = await service.resume(result["transfer_id"])
    assert result["state"] == "succeeded", result
    assert len(fake.objects["items"]) == 2


async def test_index_matching_pdf_with_library_conflict_protection(setup):
    fake, api, service, path = setup
    digest = md5_file(path)
    fake.add("FILE1234", "attachment", md5=digest, contentType="application/pdf", linkMode="imported_file")
    await api.authorize(fake.server_id)
    with pytest.raises(ApiError) as error:
        await service.index(str(path), "FILE1234", fake.server_id, 10, digest, 9)
    assert error.value.status == 412
    assert not fake.fulltext
    report = await service.index(str(path), "FILE1234", fake.server_id, 10, digest, 10)
    assert report["succeeded"] and report["indexed_pages"] == 1
    assert "Synthetic searchable" in fake.fulltext["FILE1234"]["content"]


async def test_index_mismatched_file_never_writes(setup):
    fake, api, service, path = setup
    await api.authorize(fake.server_id)
    with pytest.raises(ApiError, match="does not match"):
        await service.index(str(path), "ABCD1234", fake.server_id, 10, "a" * 32, 10)
    assert not fake.fulltext


async def test_download_validates_pdf_and_does_not_persist_signed_url(setup):
    fake, _, service, path = setup
    pdf_bytes = path.read_bytes()
    def handler(request):
        assert "cookie" not in request.headers and "authorization" not in request.headers
        return httpx.Response(200, headers={"Content-Type": "application/pdf"}, stream=httpx.ByteStream(pdf_bytes))
    service.http = PublicHTTP(transport=httpx.MockTransport(handler))
    result = await service.download("https://papers.example/file.pdf?token=PRIVATE_SYNTHETIC")
    assert Path(result["output_path"]).read_bytes() == pdf_bytes
    assert result["total_pages"] == 1
    assert "PRIVATE" not in json.dumps(result)
    assert "PRIVATE" not in (Path(result["output_path"]).parent / "download.json").read_text()
    assert not fake.requests


@pytest.mark.parametrize("body", [b"<html>Login required</html>", b"%PDF-invalid", b""])
async def test_invalid_download_not_published(setup, body):
    _, _, service, _ = setup
    service.http = PublicHTTP(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=httpx.ByteStream(body))))
    with pytest.raises(PdfError):
        await service.download("https://papers.example/file.pdf")
    assert not list(service.pdf.workspace.glob("download-*"))
    assert service.pdf._active == 0
async def test_concurrent_transfer_cancel_and_resume_preserve_snapshot(setup):
    fake, api, service, path = setup
    original_bytes = path.read_bytes()
    # Create the durable record without granting any writes yet.
    pending = await service.start(str(path), fake.server_id, "cancel-resume-1234")
    transfer_id = pending["transfer_id"]
    await api.authorize(fake.server_id)
    reached = asyncio.Event()
    original = fake.__call__
    async def delayed(request):
        if request.url.path.startswith("/api/local/uploads/"):
            reached.set()
            await asyncio.Event().wait()
        return await original(request)
    api.transport = httpx.MockTransport(delayed)
    task = asyncio.create_task(service.resume(transfer_id))
    await asyncio.wait_for(reached.wait(), 5)
    count = len(fake.requests)
    assert (await service.resume(transfer_id))["active"]
    assert len(fake.requests) == count
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.status(transfer_id)["state"] == "uncertain"
    assert service.pdf._active == 0
    path.write_bytes(b"Original has changed")
    api.transport = httpx.MockTransport(fake)
    result = await service.resume(transfer_id)
    assert result["state"] == "succeeded", result
    assert fake.pending["body"] == original_bytes
    assert len(fake.objects["items"]) == 2


async def test_empty_pdf_does_not_clear_index(setup):
    fake, api, service, path = setup
    blank = path.parent / "blank.pdf"
    with pymupdf.open() as document:
        document.new_page()
        document.save(blank)
    fake.add("FILE1234", "attachment", md5=md5_file(blank), contentType="application/pdf")
    fake.fulltext["FILE1234"] = {"content": "Existing useful text"}
    await api.authorize(fake.server_id)
    with pytest.raises(PdfError, match="no extractable text"):
        await service.index(str(blank), "FILE1234", fake.server_id, 10, md5_file(blank), 10)
    assert fake.fulltext["FILE1234"]["content"] == "Existing useful text"


async def test_interrupted_download_is_removed(setup):
    _, _, service, _ = setup
    reached = asyncio.Event()
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"%PDF-1.7\n" + b"x" * 65536
            reached.set()
            await asyncio.Event().wait()
    service.http = PublicHTTP(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Stream())))
    task = asyncio.create_task(service.download("https://papers.example/file.pdf"))
    await asyncio.wait_for(reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(service.pdf.workspace.glob("download-*"))
    assert service.pdf._active == 0
