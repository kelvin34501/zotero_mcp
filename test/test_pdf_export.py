import asyncio
from importlib.metadata import PackageNotFoundError
from pathlib import Path
import shutil
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from zotero_mcp import ocr_state
from zotero_mcp.ocr_state import Manifest, PageState, Settings, atomic_json, file_hash, fingerprint, read_json
from zotero_mcp.pdf import PdfError, PdfService
from zotero_mcp.pdf_export import renderer_identity
from zotero_mcp.server import create_server

pymupdf = pytest.importorskip("pymupdf")
TEXT = "Searchable café 世界 Ελληνικά Привет"


@pytest.mark.parametrize("installed", [("pymupdf",), ("pymupdf-lite",), ("pymupdf", "pymupdf-lite")])
def test_renderer_identity_distinguishes_distributions_with_same_version(monkeypatch, installed):
    def version(name):
        if name in installed:
            return "2.1"
        raise PackageNotFoundError(name)

    monkeypatch.setattr(ocr_state, "version", version)
    if len(installed) == 1:
        assert renderer_identity() == {"pipeline": 1, installed[0]: "2.1"}
    else:
        with pytest.raises(PdfError, match="Both PyMuPDF distributions"):
            renderer_identity()


@pytest.fixture
async def saved(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    path = root / "book.pdf"
    with pymupdf.open() as document:
        for rotation in (0, 90, 180, 270, 0, 0):
            page = document.new_page(width=400, height=500)
            page.draw_rect((40, 50, 250, 150), color=(1, 0, 0), fill=(0.8, 0.9, 1))
            page.set_cropbox(pymupdf.Rect(30, 40, 330, 440))
            page.set_rotation(rotation)
        document[4].insert_text((30, 150), "Existing native layer")
        document[5].add_text_annot((50, 200), "Synthetic annotation")
        document[5].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(30, 30, 80, 60), "page": 0})
        widget = pymupdf.Widget()
        widget.field_name, widget.field_type = "synthetic", pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.rect, widget.field_value = pymupdf.Rect(20, 250, 200, 280), "kept"
        document[5].add_widget(widget)
        document.set_metadata({"title": "Synthetic export fixture"})
        document.set_toc([[1, "Synthetic chapter", 1]])
        document.save(path)
    service = PdfService([root], tmp_path / "work", max_workers=2)
    directory = service.workspace / "job-synthetic"
    directory.mkdir(mode=0o700)
    digest = service._snapshot(str(path), directory)
    manifest = Manifest(job_id=directory.name, source_sha256=digest, total_pages=6, settings=Settings(),
                        pages={str(n): PageState(pixels=1000, state="completed", attempts=1) for n in range(1, 6)},
                        identity={"synthetic": True}, state="succeeded")
    with pymupdf.open(path) as document:
        for key, page in manifest.pages.items():
            box = pymupdf.Rect(30, 40, 280, 65) * document[int(key) - 1].derotation_matrix
            data = {"source_sha256": digest, "settings_sha256": fingerprint(manifest.settings.model_dump()),
                    "identity_sha256": fingerprint(manifest.identity), "metrics": {},
                    "record": {"page": int(key), "method": "tesseract", "blocks": [
                        {"text": TEXT, "bbox": list(box), "confidence": 0.9}]}}
            page.checksum = fingerprint(data)
            atomic_json(directory / f"page-{key}.json", {"data": data, "checksum": page.checksum})
    atomic_json(directory / "manifest.json", manifest.model_dump())
    yield service, path, directory.name
    await service.close()


async def finished(service, job_id):
    async with asyncio.timeout(30):
        while service.status(job_id)["state"] in ("queued", "running"):
            await asyncio.sleep(0.01)
    await asyncio.sleep(0)
    return service.status(job_id)


async def test_unicode_rotation_crop_and_document_features_preserved(saved):
    service, path, ocr_id = saved
    original = file_hash(path), path.stat().st_mtime_ns
    started = await service.exports.start(ocr_id)
    assert started["result"] is None
    result = await finished(service, started["job_id"])
    assert result["state"] == "succeeded", result
    assert result["result"]["added_pages"] == 4
    assert result["result"]["native_pages"] == 1
    assert result["result"]["validated_pages"] == 6
    assert original == (file_hash(path), path.stat().st_mtime_ns)
    with pymupdf.open(path) as before, pymupdf.open(result["result"]["output_path"]) as after:
        assert after.metadata["title"] == before.metadata["title"]
        assert after.get_toc() == before.get_toc()
        assert after[5].get_links()[0]["page"] == 0
        assert next(after[5].widgets()).field_value == "kept"
        assert next(after[5].annots()).info["content"] == "Synthetic annotation"
        for number in range(4):
            assert after[number].get_text().strip() == TEXT
            box = pymupdf.Rect(after[number].get_text("blocks")[0][:4]) * after[number].rotation_matrix
            assert list(box) == pytest.approx([30, 40, 280, 65], abs=0.5)
            assert after[number].cropbox == before[number].cropbox
        assert after[4].get_text() == before[4].get_text()
        assert TEXT not in after[4].get_text()
    assert service.status(started["job_id"], limit=2)["next_start"] == 2
    assert any(row["job_id"] == started["job_id"] for row in service.list_jobs()["jobs"])
    assert (await service.resume(started["job_id"]))["state"] == "succeeded"


async def test_partial_export_is_explicit_and_freezes_completed_selection(saved):
    service, _, ocr_id = saved
    path = service.workspace / ocr_id / "manifest.json"
    manifest = read_json(path)
    manifest["pages"]["4"]["state"] = "failed"
    manifest["state"] = "partial"
    atomic_json(path, manifest)
    with pytest.raises(PdfError, match="incomplete"):
        await service.exports.start(ocr_id)
    assert service._active == 0
    started = await service.exports.start(ocr_id, allow_partial=True)
    manifest["pages"]["4"]["state"] = "completed"
    atomic_json(path, manifest)
    result = await finished(service, started["job_id"])
    assert result["state"] == "succeeded", result
    assert result["progress"]["unprocessed"] == 1
    assert result["result"]["unprocessed_selected_pages"] == 1
    assert {"page": 4, "state": "unprocessed"} in result["pages"]
    with pymupdf.open(result["result"]["output_path"]) as output:
        assert output[3].get_text() == ""
        assert len(output) == 6


async def interrupt_layers(service, ocr_id, monkeypatch):
    service.scheduler.max_workers = 1
    reached = asyncio.Event()
    original = service.exports.page
    async def stop_second(job, key):
        if key == "2":
            reached.set()
            await asyncio.Event().wait()
        await original(job, key)
    monkeypatch.setattr(service.exports, "page", stop_second)
    started = await service.exports.start(ocr_id)
    await asyncio.wait_for(reached.wait(), 15)
    result = await service.cancel(started["job_id"])
    assert result["state"] == "cancelled"
    assert result["result"] is None
    monkeypatch.setattr(service.exports, "page", original)
    return started["job_id"]


async def test_layer_recovery_after_restart_without_original_ocr_or_engine(saved, monkeypatch):
    service, path, ocr_id = saved
    job_id = await interrupt_layers(service, ocr_id, monkeypatch)
    directory = service.workspace / job_id
    layer = directory / "layer-1.pdf"
    previous = file_hash(layer), layer.stat().st_mtime_ns
    # Simulate a crash between the durable layer checkpoint and manifest update.
    manifest = read_json(directory / "manifest.json")
    manifest["completed"] = {}
    manifest["state"] = "running"
    atomic_json(directory / "manifest.json", manifest)
    await service.close()
    shutil.rmtree(service.workspace / ocr_id)
    path.unlink()
    restarted = PdfService([path.parent], service.workspace)
    try:
        assert restarted.status(job_id)["state"] == "interrupted"
        await restarted.resume(job_id)
        result = await finished(restarted, job_id)
        assert result["state"] == "succeeded", result
        assert previous == (file_hash(layer), layer.stat().st_mtime_ns)
    finally:
        await restarted.close()


async def test_cancel_assembly_never_publishes_partial_and_resume_reuses_layers(saved, monkeypatch):
    service, _, ocr_id = saved
    reached = asyncio.Event()
    original = service._worker
    async def interrupted(directory, *args, **kwargs):
        if read_json(directory / "request.json")["operation"] == "export_assemble":
            (directory / "searchable.partial.pdf").write_bytes(b"incomplete")
            reached.set()
            await asyncio.Event().wait()
        return await original(directory, *args, **kwargs)
    monkeypatch.setattr(service, "_worker", interrupted)
    started = await service.exports.start(ocr_id)
    job_id = started["job_id"]
    await asyncio.wait_for(reached.wait(), 15)
    assert (await service.cancel(job_id))["result"] is None
    directory = service.workspace / job_id
    assert not (directory / "complete.json").exists()
    layers = {p.name: (file_hash(p), p.stat().st_mtime_ns) for p in directory.glob("layer-*.pdf")}
    monkeypatch.setattr(service, "_worker", original)
    await service.resume(job_id)
    result = await finished(service, job_id)
    assert result["state"] == "succeeded", result
    assert layers == {p.name: (file_hash(p), p.stat().st_mtime_ns) for p in directory.glob("layer-*.pdf")}
    # Completion marker is authoritative if the last manifest update was lost.
    manifest = read_json(directory / "manifest.json")
    manifest["state"], manifest["phase"] = "running", "assembly"
    atomic_json(directory / "manifest.json", manifest)
    assert (await service.resume(job_id))["state"] == "succeeded"


@pytest.mark.parametrize("damage", ["layer", "checkpoint", "snapshot", "renderer", "symlink"])
async def test_export_recovery_rejects_corrupt_artifacts(saved, monkeypatch, damage):
    service, path, ocr_id = saved
    job_id = await interrupt_layers(service, ocr_id, monkeypatch)
    directory = service.workspace / job_id
    if damage == "layer":
        (directory / "layer-1.pdf").write_bytes(b"changed")
    elif damage == "checkpoint":
        atomic_json(directory / "layer-1.json", {})
    elif damage == "snapshot":
        (directory / "input.pdf").write_bytes(b"changed")
    elif damage == "renderer":
        data = read_json(directory / "manifest.json")
        data["renderer"]["pymupdf"] = "different"
        atomic_json(directory / "manifest.json", data)
    else:
        (directory / "input.pdf").unlink()
        (directory / "input.pdf").symlink_to(path)
    with pytest.raises(PdfError):
        await service.resume(job_id)
    assert service._active == 0
    assert not (directory / "complete.json").exists()


@pytest.mark.parametrize("change", ["empty", "invalid_box", "unsupported"])
async def test_empty_ocr_reported_and_invalid_layers_not_published(saved, change):
    service, _, ocr_id = saved
    directory = service.workspace / ocr_id
    envelope = read_json(directory / "page-1.json")
    if change == "empty":
        envelope["data"]["record"]["blocks"] = []
    elif change == "invalid_box":
        envelope["data"]["record"]["blocks"][0]["bbox"] = [0, 0, 99999, 99999]
    else:
        envelope["data"]["record"]["blocks"][0]["text"] = "Unassigned \U0010ffff"
    envelope["checksum"] = fingerprint(envelope["data"])
    atomic_json(directory / "page-1.json", envelope)
    manifest = read_json(directory / "manifest.json")
    manifest["pages"]["1"]["checksum"] = envelope["checksum"]
    atomic_json(directory / "manifest.json", manifest)
    started = await service.exports.start(ocr_id)
    result = await finished(service, started["job_id"])
    if change == "empty":
        assert result["state"] == "succeeded", result
        assert result["result"]["empty_ocr_pages"] == 1
    else:
        assert result["state"] == "failed", result
        assert result["result"] is None
        assert not (service.workspace / started["job_id"] / "complete.json").exists()


async def test_cancel_before_start_and_duplicate_resume(saved, monkeypatch):
    service, _, ocr_id = saved
    started = await service.exports.start(ocr_id)
    assert (await service.cancel(started["job_id"]))["state"] == "cancelled"
    assert service._active == 0
    await service.resume(started["job_id"])
    with pytest.raises(PdfError, match="lock"):
        await service.resume(started["job_id"])
    with pytest.raises(PdfError, match="omit"):
        await service.resume(started["job_id"], pages="1")
    assert (await finished(service, started["job_id"]))["state"] == "succeeded"


async def test_output_change_is_not_reported_as_success(saved):
    service, _, ocr_id = saved
    started = await service.exports.start(ocr_id)
    result = await finished(service, started["job_id"])
    assert result["state"] == "succeeded", result
    Path(result["result"]["output_path"]).write_bytes(b"changed")
    with pytest.raises(PdfError, match="changed"):
        service.status(started["job_id"])
    with pytest.raises(PdfError, match="changed"):
        await service.resume(started["job_id"])


async def test_visible_layer_damage_rejected_before_publication(saved, monkeypatch):
    service, _, ocr_id = saved
    original = service.exports.page
    async def damage(job, key):
        await original(job, key)
        if key != "1":
            return
        layer = job.directory / "layer-1.pdf"
        with pymupdf.open(layer) as document:
            document[0].draw_rect((100, 100, 200, 200), fill=(0, 0, 0))
            document.saveIncr()
        envelope = read_json(job.directory / "layer-1.json")
        envelope["data"]["layer_sha256"] = file_hash(layer)
        envelope["checksum"] = fingerprint(envelope["data"])
        atomic_json(job.directory / "layer-1.json", envelope)
        job.manifest.completed[key] = envelope["checksum"]
        service.exports.save(job)
    monkeypatch.setattr(service.exports, "page", damage)
    started = await service.exports.start(ocr_id)
    status = await finished(service, started["job_id"])
    assert status["state"] == "failed"
    assert "appearance" in status["error"]
    assert status["result"] is None
    assert not (service.workspace / started["job_id"] / "complete.json").exists()


async def test_checkpoint_disk_failure_releases_job_lock(saved, monkeypatch):
    service, _, ocr_id = saved
    from zotero_mcp import pdf_export

    original = pdf_export.atomic_json
    def fail_manifest(path, value):
        if path.name == "manifest.json" and value.get("completed"):
            raise OSError("synthetic storage failure")
        original(path, value)
    monkeypatch.setattr(pdf_export, "atomic_json", fail_manifest)
    started = await service.exports.start(ocr_id)
    status = await finished(service, started["job_id"])
    assert status["state"] == "failed"
    assert service._active == 0
    monkeypatch.setattr(pdf_export, "atomic_json", original)
    await service.resume(started["job_id"])
    assert (await finished(service, started["job_id"]))["state"] == "succeeded"


async def test_completed_marker_recovers_last_manifest_write_failure(saved, monkeypatch):
    service, _, ocr_id = saved
    from zotero_mcp import pdf_export

    original = pdf_export.atomic_json
    def fail_last_write(path, value):
        if path.name == "manifest.json" and value.get("state") == "succeeded":
            raise OSError("synthetic storage failure")
        original(path, value)
    monkeypatch.setattr(pdf_export, "atomic_json", fail_last_write)
    started = await service.exports.start(ocr_id)
    status = await finished(service, started["job_id"])
    assert status["state"] == "failed"
    assert service._active == 0
    assert (service.workspace / started["job_id"] / "complete.json").exists()
    monkeypatch.setattr(pdf_export, "atomic_json", original)
    assert (await service.resume(started["job_id"]))["state"] == "succeeded"


async def test_terminal_status_waits_for_parallel_worker_cleanup(saved, monkeypatch):
    service, _, ocr_id = saved
    draining, release = asyncio.Event(), asyncio.Event()
    async def fail_and_drain(job, key):
        if key == "1":
            raise PdfError("Synthetic page failure.")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            draining.set()
            await release.wait()
            raise
    monkeypatch.setattr(service.exports, "page", fail_and_drain)
    started = await service.exports.start(ocr_id)
    await asyncio.wait_for(draining.wait(), 5)
    try:
        assert service.status(started["job_id"])["state"] == "running"
        assert service._active == 1
    finally:
        release.set()
    assert (await finished(service, started["job_id"]))["state"] == "failed"
    assert service._active == 0


async def test_export_schema_and_real_mcp(saved):
    service, path, ocr_id = saved
    tools = {tool.name: tool for tool in await create_server(pdf=service).list_tools()}
    export = tools["pdf_export_searchable"]
    assert export.annotations.read_only_hint is False
    assert export.annotations.destructive_hint is False
    assert export.annotations.open_world_hint is False
    assert export.annotations.idempotent_hint is False
    params = StdioServerParameters(command=sys.executable, args=["-m", "zotero_mcp",
        "--file-root", str(path.parent), "--work-dir", str(service.workspace)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            invalid = await session.call_tool("pdf_export_searchable", {"job_id": "export-wrong"})
            assert invalid.is_error
            response = await session.call_tool("pdf_export_searchable", {"job_id": ocr_id})
            assert not response.is_error, response
            started = response.structured_content
            async with asyncio.timeout(30):
                while True:
                    response = await session.call_tool("pdf_job_status", {"job_id": started["job_id"]})
                    assert not response.is_error, response
                    status = response.structured_content
                    if status["state"] not in ("queued", "running"):
                        break
                    await asyncio.sleep(0.02)
            assert status["state"] == "succeeded", status
            response = await session.call_tool("pdf_resume_job", {"job_id": started["job_id"]})
            assert not response.is_error, response
