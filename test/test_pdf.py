import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from zotero_mcp.pdf import PdfError, PdfService
from zotero_mcp.server import create_server
from zotero_mcp import pdf_worker

pymupdf = pytest.importorskip("pymupdf")


@pytest.fixture
def document(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    path = root / "sample.pdf"
    with pymupdf.open() as pdf:
        for text in ("Synthetic document for testing.", "Second page text."):
            page = pdf.new_page(width=300, height=300)
            page.insert_text((30, 60), text)
        pdf.save(path)
    return path


@pytest.fixture
async def service(document, tmp_path):
    instance = PdfService([document.parent], tmp_path / "work")
    yield instance
    await instance.close()


async def test_inspect_extract_and_repair_preserve_input(service, document):
    original = document.read_bytes()
    inspect = await service.run(str(document), "inspect", page=1, page_count=1)
    assert inspect["total_pages"] == 2
    assert inspect["next_page"] == 2
    assert inspect["source_sha256"] == hashlib.sha256(original).hexdigest()
    text = await service.run(str(document), "extract", page=1, offset=0, max_chars=9)
    assert text["text"] == "Synthetic"
    assert text["next_offset"] == 9
    repaired = await service.run(str(document), "repair")
    output = Path(repaired["output_path"])
    assert repaired["validated_pages"] == 2
    assert output != document and output.is_file()
    assert document.read_bytes() == original
    assert output.stat().st_mode & 0o777 == 0o600
    with pymupdf.open(output) as pdf:
        assert "Synthetic document" in pdf[0].get_text()


async def test_recover_damaged_cross_reference(service, document):
    data = document.read_bytes()
    document.write_bytes(re.sub(rb"startxref\s+\d+", b"startxref\n1", data))
    damaged = document.read_bytes()
    result = await service.run(str(document), "repair")
    assert result["repaired_on_open"] is True
    assert document.read_bytes() == damaged
    with pymupdf.open(result["output_path"]) as output:
        assert not output.is_repaired and len(output) == 2


async def test_root_and_symlink_boundaries(service, document, tmp_path):
    outside = tmp_path / "private.pdf"
    outside.write_bytes(document.read_bytes())
    link = document.parent / "link.pdf"
    link.symlink_to(outside)
    for path in (outside, link, document.parent / ".." / "private.pdf"):
        with pytest.raises(PdfError, match="outside"):
            await service.run(str(path), "inspect", page=1, page_count=1)


async def test_invalid_encrypted_and_out_of_range_inputs(service, document):
    with pytest.raises(PdfError, match="outside this PDF"):
        await service.run(str(document), "extract", page=3, offset=0, max_chars=10)
    invalid = document.parent / "invalid.pdf"
    invalid.write_text("PRIVATE_INVALID_FILE_DETAILS")
    with pytest.raises(PdfError) as error:
        await service.run(str(invalid), "inspect", page=1, page_count=1)
    assert "PRIVATE_INVALID_FILE_DETAILS" not in str(error.value)
    encrypted = document.parent / "encrypted.pdf"
    with pymupdf.open(document) as pdf:
        pdf.save(encrypted, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 owner_pw="synthetic-owner", user_pw="synthetic-user")
    with pytest.raises(PdfError, match="Encrypted"):
        await service.run(str(encrypted), "inspect", page=1, page_count=1)


async def test_fifo_and_oversized_input_rejected(service, document, monkeypatch):
    from zotero_mcp import pdf

    monkeypatch.setattr(pdf, "MAX_INPUT_BYTES", 10)
    with pytest.raises(PdfError, match="input limit"):
        await service.run(str(document), "inspect", page=1, page_count=1)
    if os.name == "posix":
        fifo = document.parent / "pipe.pdf"
        os.mkfifo(fifo)
        with pytest.raises(PdfError, match="regular file"):
            await service.run(str(fifo), "inspect", page=1, page_count=1)


async def wait_for_job(service, job_id):
    async with asyncio.timeout(30):
        while service.status(job_id)["state"] in ("queued", "running"):
            await asyncio.sleep(0.02)
    return service.status(job_id)


async def test_native_text_skips_ocr_and_results_are_paginated(service, document):
    started = await service.start_ocr(str(document), backend="tesseract", languages="eng",
                                      page=1, page_count=2, dpi=150, force=False)
    status = await wait_for_job(service, started["job_id"])
    assert status["state"] == "succeeded", status
    assert status["result"]["page_count"] == 2
    assert "pages" not in status["result"]
    result = service.result(started["job_id"], 2, 0, 1)
    assert result["method"] == "native"
    assert "Second page" in result["blocks"][0]["text"]
    assert result["blocks"][0]["confidence"] is None
    with pytest.raises(PdfError, match="not included"):
        service.result(started["job_id"], 3, 0, 1)


async def test_cancellation_and_shutdown_release_jobs(service, document, monkeypatch):
    entered, stopped = asyncio.Event(), asyncio.Event()
    worker = service._worker

    async def waiting_worker(*args):
        if json.loads((args[0] / "request.json").read_text())["operation"] == "catalog":
            return await worker(*args)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(service, "_worker", waiting_worker)
    first = await service.start_ocr(str(document))
    await entered.wait()
    cancelled = await service.cancel(first["job_id"])
    assert stopped.is_set() and cancelled["state"] == "cancelled"
    assert service._active == 0
    second = await service.start_ocr(str(document))
    await service.close()
    assert service.status(second["job_id"])["state"] in ("cancelled", "interrupted")
    assert service._active == 0


async def test_real_worker_timeout(service, document):
    service.timeout = 0.0001
    started = await service.start_ocr(str(document), backend="tesseract", languages="eng",
                                      page=1, page_count=1, dpi=150, force=False)
    status = await wait_for_job(service, started["job_id"])
    assert status["state"] == "failed"
    assert status["error"] == "OCR initialization timed out."


async def test_queue_limit_and_unknown_job(service, document):
    service._active = 8
    with pytest.raises(PdfError, match="limit"):
        await service.start_ocr(str(document))
    with pytest.raises(PdfError, match="queue is full"):
        await service.run(str(document), "repair")
    for job_id in ("../../credential", "job-unknown"):
        with pytest.raises(PdfError, match="Unknown"):
            service.status(job_id)


async def test_pdf_tools_annotations_and_schema(service, document):
    server = create_server(pdf=service)
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert len(tools) == 15
    assert tools["pdf_inspect"].annotations.read_only_hint is True
    assert tools["pdf_repair"].annotations.read_only_hint is False
    assert tools["pdf_start_ocr"].annotations.open_world_hint is True
    for arguments in ({"path": str(document), "page": 0},
                      {"path": str(document), "page_count": 10001},
                      {"path": str(document), "backend": "shell"},
                      {"path": str(document), "languages": "../../private"}):
        with pytest.raises(ToolError):
            await server.call_tool("pdf_start_ocr", arguments)
    assert service._active == 0 and not service._jobs
    result = await server.call_tool("pdf_extract_text", {"path": str(document)})
    assert not result.is_error


async def test_enabled_pdf_stdio_protocol(document, tmp_path):
    params = StdioServerParameters(command=sys.executable,
        args=["-m", "zotero_mcp", "--file-root", str(document.parent),
              "--work-dir", str(tmp_path / "stdio-work")])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            assert len((await session.list_tools()).tools) == 15
            result = await session.call_tool("pdf_extract_text", {"path": str(document)})
            assert not result.is_error
            assert "Synthetic document" in str(result)
            rejected = await session.call_tool("pdf_inspect", {"path": str(tmp_path / "outside.pdf")})
            assert rejected.is_error


@pytest.mark.skipif(os.name != "posix", reason="Process-group cancellation is POSIX-specific")
async def test_timeout_terminates_descendant_process(service, tmp_path, monkeypatch):
    started, escaped = tmp_path / "started", tmp_path / "escaped"
    child = ("import time; from pathlib import Path; "
             f"Path({str(started)!r}).touch(); time.sleep(0.5); Path({str(escaped)!r}).touch()")
    parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(30)"
    spawn = asyncio.create_subprocess_exec

    async def substitute(*args, **kwargs):
        return await spawn(sys.executable, "-c", parent, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", substitute)
    with pytest.raises(TimeoutError):
        await service._worker(tmp_path, 0.25)
    assert started.exists()
    await asyncio.sleep(0.5)
    assert not escaped.exists()


@pytest.mark.skipif(os.name != "posix", reason="Parent death detection is POSIX-specific")
async def test_worker_exits_when_parent_is_gone():
    # Isolated process group: the watchdog must never signal the pytest process group.
    environment = dict(os.environ, ZOTERO_MCP_WORKER_PARENT="0")
    child = await asyncio.create_subprocess_exec(sys.executable, "-c",
        "from zotero_mcp.pdf_worker import _watch_parent; import time; _watch_parent(); time.sleep(30)",
        env=environment, start_new_session=True)
    assert await asyncio.wait_for(child.wait(), 5) == -9


def test_tesseract_missing_binary_and_language(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_worker.shutil, "which", lambda _: None)
    with pytest.raises(pdf_worker.ProcessingError, match="not installed"):
        pdf_worker._tesseract(tmp_path / "scan.png", "eng", 150)
    monkeypatch.setattr(pdf_worker.shutil, "which", lambda _: "tesseract")
    monkeypatch.setattr(pdf_worker.subprocess, "run", lambda *a, **k:
                        type("Result", (), {"returncode": 0, "stdout": b"eng\n"})())
    with pytest.raises(pdf_worker.ProcessingError, match="language data"):
        pdf_worker._tesseract(tmp_path / "scan.png", "deu", 150)


def test_tesseract_tsv_preserves_literal_quotes_and_coordinates(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_worker.shutil, "which", lambda _: "tesseract")
    (tmp_path / "scan.tsv").write_text(
        'level\tleft\ttop\twidth\theight\tconf\ttext\n5\t1\t2\t3\t4\t95\t"quoted"\n')
    calls = []

    def run(arguments, **kwargs):
        calls.append(arguments)
        return type("Result", (), {"returncode": 0, "stdout": b"eng\n"})()

    monkeypatch.setattr(pdf_worker.subprocess, "run", run)
    blocks = pdf_worker._tesseract(tmp_path / "scan.png", "eng", 150)
    assert blocks == [{"text": '"quoted"', "bbox": [1, 2, 4, 6], "confidence": 0.95}]
    assert calls[1][-1] == "tsv"


def test_rapidocr_adapter_empty_and_recognized_results(tmp_path):
    class Result:
        boxes = [[[10, 20], [40, 20], [40, 50], [10, 50]]]
        txts = ["Synthetic"]
        scores = [0.9]

    blocks = pdf_worker._rapid(lambda _: Result(), tmp_path / "scan.png")
    assert blocks == [{"text": "Synthetic", "bbox": [10, 20, 40, 50], "confidence": 0.9}]
    Result.txts = None
    assert pdf_worker._rapid(lambda _: Result(), tmp_path / "scan.png") == []


def test_ocr_rotated_coordinates_and_render_limit(tmp_path, monkeypatch):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=200)
        page.set_rotation(90)
        monkeypatch.setattr(pdf_worker, "_tesseract", lambda *a:
                            [{"text": "test", "bbox": [20, 40, 60, 80], "confidence": 1}])
        result = pdf_worker._ocr(pdf, tmp_path, {"page": 1, "page_count": 1,
            "backend": "tesseract", "languages": "eng", "dpi": 144, "force": True})
        expected = list(pymupdf.Rect(10, 20, 30, 40) * page.derotation_matrix)
        assert result["pages"][0]["blocks"][0]["bbox"] == expected
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=10000, height=10000)
        with pytest.raises(pdf_worker.ProcessingError, match="megapixel"):
            pdf_worker._render(page, 300)
