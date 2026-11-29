import asyncio
from importlib.metadata import PackageNotFoundError
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from zotero_mcp import ocr_engine
from zotero_mcp.pdf import PdfError, PdfService
from zotero_mcp.ocr_state import atomic_json, select_pages

pymupdf = pytest.importorskip("pymupdf")


def test_system_onnx_binding_version_is_recorded(tmp_path, monkeypatch):
    version = ocr_engine.version

    def distribution_version(name):
        if name == "onnxruntime":
            raise PackageNotFoundError(name)
        return version(name)

    monkeypatch.setattr(ocr_engine, "version", distribution_version)
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(__version__="1.24.4"))
    identity = ocr_engine.engine_identity("rapidocr", "auto", tmp_path)
    assert identity["packages"]["onnxruntime"] == "1.24.4"


@pytest.fixture
def book(tmp_path):
    directory = tmp_path / "input"
    directory.mkdir()
    path = directory / "book.pdf"
    with pymupdf.open() as pdf:
        for number in range(1, 13):
            pdf.new_page(width=300, height=300).insert_text((30, 60), f"Synthetic book page {number}.")
        pdf.save(path)
    return path


@pytest.fixture
async def service(book, tmp_path):
    instance = PdfService([book.parent], tmp_path / "work", max_workers=1)
    yield instance
    await instance.close()


async def finished(service, job_id):
    async with asyncio.timeout(30):
        while service.status(job_id)["state"] in ("running", "queued"):
            await asyncio.sleep(0.01)
    # Allow the coordinator's task completion callback to release execution locks.
    await asyncio.sleep(0)
    return service.status(job_id)


@pytest.mark.parametrize("options,rapid_usable,attempts,expected", [
    ({}, True, ["rapidocr"], "rapidocr"),
    ({"backend": "auto"}, False, ["rapidocr", "tesseract"], "tesseract"),
    ({"languages": "eng+deu"}, True, ["tesseract"], "tesseract"),
    ({"backend": "tesseract"}, True, ["tesseract"], "tesseract"),
    ({"backend": "rapidocr"}, False, ["rapidocr"], None),
    ({"languages": "auto"}, False, ["rapidocr"], None),
])
async def test_ocr_backend_selection(service, book, monkeypatch, options, rapid_usable, attempts, expected):
    worker = service._worker
    identities = []

    async def mock_recognition(directory, timeout):
        request = json.loads((directory / "request.json").read_text())
        if request["operation"] == "identity":
            identities.append(request["backend"])
            if request["backend"] == "rapidocr" and not rapid_usable:
                raise PdfError("Incompatible ONNX Runtime.")
            return {"identity": {"executable_sha256": "synthetic"}}
        if request["operation"] == "ocr_page":
            return {"pages": [{"page": request["page"], "method": request["backend"], "blocks": []}]}
        return await worker(directory, timeout)

    monkeypatch.setattr(service, "_worker", mock_recognition)
    job = await service.start_ocr(str(book), force=True, **options)
    status = await finished(service, job["job_id"])
    assert identities == attempts
    if expected is None:
        assert status["state"] == "failed" and status["error"] == "Incompatible ONNX Runtime."
    else:
        assert status["state"] == "succeeded"
        persisted = service._manifest(job["job_id"]).settings
        assert persisted.backend == expected
        assert persisted.languages == options.get("languages", "eng" if expected == "tesseract" else "auto")
        assert service.result(job["job_id"], 1, 0, 1)["method"] == expected


@pytest.mark.parametrize("selection,expected", [
    ("1,3-5,3,12", [1, 3, 4, 5, 12]), (" 2 - 3,1 ", [1, 2, 3]),
    ("all", list(range(1, 13))),
])
def test_explicit_page_selection(selection, expected):
    assert select_pages(12, selection) == expected


@pytest.mark.parametrize("selection", ["", "0", "13", "3-1", "1,,2", "-2", "1;2", "1-99999", "1.5"])
def test_invalid_page_selection(selection):
    with pytest.raises(PdfError):
        select_pages(12, selection)


def test_legacy_selection_and_conflicting_arguments():
    assert select_pages(12) == [1]
    assert select_pages(12, page=11, page_count=5) == [11, 12]
    with pytest.raises(PdfError, match="not both"):
        select_pages(12, "all", page=1)


async def test_whole_book_checkpoints_and_restart_discovery(service, book):
    job = await service.start_ocr(str(book), pages="all")
    status = await finished(service, job["job_id"])
    assert status["state"] == "succeeded", status
    assert status["progress"]["completed"] == 12
    directory = service.workspace / job["job_id"]
    assert len(list(directory.glob("input.pdf"))) == 1
    assert len(list(directory.glob("page-*.json"))) == 12
    assert not list(directory.glob("attempt-*"))
    assert "blocks" not in (directory / "manifest.json").read_text()
    await service.close()
    restarted = PdfService([book.parent], service.workspace)
    try:
        assert restarted.list_jobs()["jobs"][0]["job_id"] == job["job_id"]
        assert restarted.status(job["job_id"], 0, 5)["next_start"] == 5
        result = restarted.result(job["job_id"], 12, 0, 25)
        assert "page 12" in result["blocks"][0]["text"]
        assert (await restarted.resume(job["job_id"]))["state"] == "succeeded"
    finally:
        await restarted.close()


async def interrupted_job(service, book, monkeypatch):
    reached = asyncio.Event()
    original = service._page

    async def block_second(job, key):
        if key == "2":
            reached.set()
            await asyncio.Event().wait()
        await original(job, key)

    monkeypatch.setattr(service, "_page", block_second)
    job = await service.start_ocr(str(book), pages="1-3")
    await asyncio.wait_for(reached.wait(), 10)
    assert "page 1" in service.result(job["job_id"], 1, 0, 1)["blocks"][0]["text"]
    await service.cancel(job["job_id"])
    monkeypatch.setattr(service, "_page", original)
    return job["job_id"]


async def test_resume_after_cancel_reuses_snapshot_and_completed_pages(service, book, monkeypatch):
    job_id = await interrupted_job(service, book, monkeypatch)
    page_one = service.workspace / job_id / "page-1.json"
    before = page_one.read_bytes(), page_one.stat().st_mtime_ns
    await service.close()
    # Original can disappear or change: resumption must use the saved snapshot.
    book.write_text("Changed original; do not use it for resumption.")
    restarted = PdfService([book.parent], service.workspace, max_workers=2)
    try:
        resumed = await restarted.resume(job_id, pages="2-3")
        assert resumed["progress"]["completed"] == 1
        status = await finished(restarted, job_id)
        assert status["state"] == "succeeded", status
        assert before == (page_one.read_bytes(), page_one.stat().st_mtime_ns)
        assert "page 3" in restarted.result(job_id, 3, 0, 1)["blocks"][0]["text"]
    finally:
        await restarted.close()


async def test_recover_page_committed_before_manifest_update(service, book, monkeypatch):
    job_id = await interrupted_job(service, book, monkeypatch)
    await service.close()
    path = service.workspace / job_id / "manifest.json"
    data = json.loads(path.read_text())
    data["state"] = "running"
    data["pages"]["1"]["state"] = "running"
    data["pages"]["1"]["checksum"] = None
    atomic_json(path, data)
    restarted = PdfService([book.parent], service.workspace)
    try:
        assert restarted.status(job_id)["state"] == "interrupted"
        assert restarted.status(job_id)["progress"]["running"] == 0
        assert restarted.status(job_id)["progress"]["interrupted"] == 1
        await restarted.resume(job_id)
        status = await finished(restarted, job_id)
        assert status["state"] == "succeeded"
        assert status["pages"][0]["attempts"] == 1
    finally:
        await restarted.close()


@pytest.mark.parametrize("damage", ["snapshot", "checkpoint", "manifest", "symlink"])
async def test_corrupt_recovery_refused(service, book, monkeypatch, damage):
    job_id = await interrupted_job(service, book, monkeypatch)
    directory = service.workspace / job_id
    if damage == "snapshot":
        (directory / "input.pdf").write_bytes(b"damaged")
    elif damage == "checkpoint":
        (directory / "page-1.json").write_text('{}')
    elif damage == "manifest":
        (directory / "manifest.json").write_text('{"schema_version":999}')
    else:
        (directory / "input.pdf").unlink()
        (directory / "input.pdf").symlink_to(book)
    with pytest.raises(PdfError):
        await service.resume(job_id)
    assert service._active == 0


async def test_engine_change_refused_before_new_pages(service, book, monkeypatch):
    job_id = await interrupted_job(service, book, monkeypatch)
    worker = service._worker

    async def changed_engine(*args, **kwargs):
        result = await worker(*args, **kwargs)
        if "identity" in result:
            result["identity"]["packages"]["pymupdf"] = "different"
        return result

    monkeypatch.setattr(service, "_worker", changed_engine)
    with pytest.raises(PdfError, match="engine or models changed"):
        await service.resume(job_id)
    assert not (service.workspace / job_id / "page-2.json").exists()


async def test_failed_page_retry_does_not_repeat_successful_pages(service, book, monkeypatch):
    worker = service._worker

    async def fail_page_two(directory, *args):
        request = json.loads((directory / "request.json").read_text())
        if request["operation"] == "ocr_page" and request["page"] == 2:
            raise PdfError("Synthetic page failure.")
        return await worker(directory, *args)

    monkeypatch.setattr(service, "_worker", fail_page_two)
    job = await service.start_ocr(str(book), pages="1-3")
    status = await finished(service, job["job_id"])
    assert status["state"] == "partial"
    assert status["progress"]["completed"] == 2
    with pytest.raises(PdfError, match="retry_failed"):
        await service.resume(job["job_id"])
    monkeypatch.setattr(service, "_worker", worker)
    await service.resume(job["job_id"], pages="2", retry_failed=True)
    status = await finished(service, job["job_id"])
    assert status["state"] == "succeeded"
    assert [page["attempts"] for page in status["pages"]] == [1, 2, 1]


async def test_concurrent_resume_and_multiple_server_instances(service, book, monkeypatch):
    job_id = await interrupted_job(service, book, monkeypatch)
    second = PdfService([book.parent], service.workspace)
    try:
        assert second.list_jobs()["total"] == 1
        with pytest.raises(PdfError, match="processing lock"):
            await second.resume(job_id)
    finally:
        await second.close()
    results = await asyncio.gather(service.resume(job_id), service.resume(job_id), return_exceptions=True)
    assert sum(isinstance(result, PdfError) for result in results) == 1
    assert (await finished(service, job_id))["state"] == "succeeded"


async def test_subset_resume_and_retry_limit(service, book, monkeypatch):
    job_id = await interrupted_job(service, book, monkeypatch)
    with pytest.raises(PdfError, match="original job selection"):
        await service.resume(job_id, pages="12")
    await service.resume(job_id, pages="2")
    status = await finished(service, job_id)
    assert status["state"] == "interrupted" and status["progress"]["completed"] == 2
    path = service.workspace / job_id / "manifest.json"
    data = json.loads(path.read_text())
    data["pages"]["3"]["attempts"] = 3
    atomic_json(path, data)
    with pytest.raises(PdfError, match="three-attempt limit"):
        await service.resume(job_id)


async def test_job_directory_symlink_rejected(service, book, monkeypatch):
    job_id = await interrupted_job(service, book, monkeypatch)
    (service.workspace / "job-alias").symlink_to(service.workspace / job_id)
    with pytest.raises(PdfError):
        service.status("job-alias")
    assert service.list_jobs()["total"] == 1


async def test_cancel_before_coordinator_starts_is_persisted(service, book):
    job = await service.start_ocr(str(book), pages="all")
    status = await service.cancel(job["job_id"])
    assert status["state"] == "cancelled"
    assert service._active == 0
    await service.resume(job["job_id"], pages="1")
    status = await finished(service, job["job_id"])
    assert status["progress"]["completed"] == 1


async def test_worker_memory_overrun_is_reported(service, book, monkeypatch):
    from zotero_mcp import pdf

    monkeypatch.setattr(pdf, "tree_rss_mib", lambda _: 100000)
    with pytest.raises(PdfError, match="memory reservation"):
        await service.run(str(book), "inspect", page=1, page_count=1)
    assert not service.scheduler.active


async def test_manifest_write_failure_releases_lock_and_reports_failure(service, book, monkeypatch):
    reached, release = asyncio.Event(), asyncio.Event()
    original = service._identity

    async def paused_identity(*args, **kwargs):
        await original(*args, **kwargs)
        reached.set()
        await release.wait()

    monkeypatch.setattr(service, "_identity", paused_identity)
    job = await service.start_ocr(str(book))
    await asyncio.wait_for(reached.wait(), 10)
    def failed_save(_):
        raise PdfError("Synthetic disk-full error.")
    monkeypatch.setattr(service, "_save", failed_save)
    release.set()
    status = await finished(service, job["job_id"])
    assert status["state"] == "failed"
    assert "persist" in status["error"]
    assert service._active == 0 and not service._jobs


async def test_resume_tools_across_real_mcp_connections(book, tmp_path):
    params = StdioServerParameters(command=sys.executable, args=["-m", "zotero_mcp",
        "--file-root", str(book.parent), "--work-dir", str(tmp_path / "mcp-work")])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            created = await session.call_tool("pdf_start_ocr", {"path": str(book), "pages": "1,3-4"})
            assert not created.is_error
            job_id = created.structured_content["job_id"]
            cancelled = await session.call_tool("pdf_cancel_job", {"job_id": job_id})
            assert not cancelled.is_error
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            listed = await session.call_tool("pdf_list_jobs", {})
            assert listed.structured_content["jobs"][0]["job_id"] == job_id
            resumed = await session.call_tool("pdf_resume_job", {"job_id": job_id})
            assert not resumed.is_error
            async with asyncio.timeout(20):
                while True:
                    status = await session.call_tool("pdf_job_status", {"job_id": job_id})
                    state = status.structured_content["state"]
                    if state not in ("queued", "running"):
                        break
                    await asyncio.sleep(0.05)
            assert state == "succeeded", status
            assert status.structured_content["settings"]["backend"] == "native"
            result = await session.call_tool("pdf_ocr_result", {"job_id": job_id, "page": 3})
            assert "page 3" in result.structured_content["blocks"][0]["text"]
