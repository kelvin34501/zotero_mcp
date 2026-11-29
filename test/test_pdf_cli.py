import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from zotero_mcp import pdf_cli
from zotero_mcp.ocr_state import PdfError
from zotero_mcp.pdf import PdfService


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.delenv("ZOTERO_PDF_CONFIG", raising=False)
    monkeypatch.delenv("ZOTERO_PDF_WORKSPACE", raising=False)


@pytest.fixture
def document(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as pdf:
        for text in ("First synthetic page.", "Second synthetic page."):
            page = pdf.new_page(width=300, height=300)
            page.insert_text((30, 60), text)
        pdf.save(path)
    return path


def environment():
    return {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}


def invoke(workspace, *arguments, cwd=None):
    return subprocess.run([sys.executable, "-m", "zotero_mcp.pdf_cli", "--workspace", str(workspace),
                           "--json", *map(str, arguments)], capture_output=True, text=True,
                          timeout=40, env=environment(), cwd=cwd)


def payload(completed):
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_configuration_precedence_and_relative_paths(tmp_path, monkeypatch):
    config = tmp_path / "pdf.toml"
    config.write_text('workspace = "saved"\nfile_roots = ["input"]\nocr_workers = 3\n')
    args = pdf_cli.parser().parse_args(["--config", str(config), "jobs"])
    settings = pdf_cli.configuration(args)
    assert settings["workspace"] == tmp_path / "saved"
    assert settings["roots"] == [tmp_path / "input"]
    assert settings["ocr_workers"] == 3
    monkeypatch.setenv("ZOTERO_PDF_CONFIG", str(config))
    monkeypatch.setenv("ZOTERO_PDF_WORKSPACE", str(tmp_path / "environment"))
    args = pdf_cli.parser().parse_args(["jobs", "--ocr-workers", "4"])
    assert pdf_cli.configuration(args)["workspace"] == tmp_path / "environment"
    assert pdf_cli.configuration(args)["ocr_workers"] == 4
    args = pdf_cli.parser().parse_args(["--workspace", str(tmp_path / "flag"), "jobs"])
    assert pdf_cli.configuration(args)["workspace"] == tmp_path / "flag"
    args = pdf_cli.parser().parse_args(["jobs", "--work-dir", str(tmp_path / "alias")])
    assert pdf_cli.configuration(args)["workspace"] == tmp_path / "alias"


@pytest.mark.parametrize("contents", ['workspace = 2', 'workspace = ""', 'unknown = 1',
    'file_roots = "input"', 'ocr_workers = true', 'ocr_memory_mib = 1', 'invalid toml'])
def test_invalid_configuration(tmp_path, contents):
    config = tmp_path / "bad.toml"
    config.write_text(contents)
    args = pdf_cli.parser().parse_args(["--config", str(config), "jobs"])
    with pytest.raises(PdfError):
        pdf_cli.configuration(args)


@pytest.mark.parametrize("arguments", [
    ["extract", "input.pdf", "--page", "0"], ["jobs", "--limit", "101"],
    ["ocr", "input.pdf", "--dpi", "401"], ["--ocr-workers", "0", "jobs"],
])
def test_invalid_arguments(arguments):
    with pytest.raises(SystemExit) as error:
        pdf_cli.parser().parse_args(arguments)
    assert error.value.code == 2


def test_inspect_extract_repair_and_input_preservation(document, tmp_path):
    workspace = tmp_path / "work"
    original = document.read_bytes()
    assert payload(invoke(workspace, "inspect", document))["total_pages"] == 2
    result = payload(invoke(workspace, "extract", document, "--max-chars", "5"))
    assert result["text"] == "First" and result["next_offset"] == 5
    repaired = payload(invoke(workspace, "repair", document))
    assert Path(repaired["output_path"]).is_relative_to(workspace)
    assert repaired["validated_pages"] == 2
    assert document.read_bytes() == original
    assert workspace.stat().st_mode & 0o777 == 0o700


def test_persistent_jobs_results_resume_and_export(document, tmp_path):
    workspace = tmp_path / "work"
    status = payload(invoke(workspace, "ocr", document))
    assert status["state"] == "succeeded"
    assert status["settings"]["backend"] == "native"
    assert status["progress"]["completed"] == 2  # CLI defaults to all pages.
    job_id = status["job_id"]
    document.unlink()  # Later commands must use the durable snapshot.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert payload(invoke(workspace, "jobs", cwd=elsewhere))["jobs"][0]["job_id"] == job_id
    assert payload(invoke(workspace, "status", job_id))["state"] == "succeeded"
    result = payload(invoke(workspace, "result", job_id, "--page", "2"))
    assert result["method"] == "native"
    assert "Second synthetic page" in result["blocks"][0]["text"]
    assert payload(invoke(workspace, "resume", job_id))["state"] == "succeeded"
    config = tmp_path / "pdf.toml"
    config.write_text('workspace = "work"\nfile_roots = ["removed-input-directory"]\n')
    # Saved-job commands must not require access to old configured input roots.
    configured = subprocess.run([sys.executable, "-m", "zotero_mcp.pdf_cli", "--config", str(config),
                                 "--json", "resume", job_id], cwd=elsewhere, env=environment(),
                                capture_output=True, text=True, timeout=40)
    assert payload(configured)["state"] == "succeeded"
    exported = payload(invoke(workspace, "export", job_id))
    assert exported["state"] == "succeeded"
    assert Path(exported["result"]["output_path"]).is_file()
    assert payload(invoke(workspace, "resume", exported["job_id"]))["state"] == "succeeded"


def test_root_restrictions_and_errors(document, tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    result = invoke(tmp_path / "work", "--file-root", root, "inspect", document)
    assert result.returncode == 1 and "outside" in result.stderr
    assert not result.stdout and "Traceback" not in result.stderr
    result = invoke(tmp_path / "work", "status", "../invalid")
    assert result.returncode == 1 and "Unknown job ID" in result.stderr


async def test_cli_respects_active_workspace_lock(document, tmp_path):
    workspace = tmp_path / "work"
    service = PdfService([document.parent], workspace)
    try:
        await service.run(str(document), "inspect", page=1, page_count=1)
        result = await asyncio.to_thread(invoke, workspace, "ocr", document)
        assert result.returncode == 1 and "processing lock" in result.stderr
        assert payload(await asyncio.to_thread(invoke, workspace, "jobs"))["jobs"] == []
    finally:
        await service.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal lifecycle")
@pytest.mark.parametrize("stop_signal, exit_code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
@pytest.mark.parametrize("command", ["ocr", "export"])
def test_interrupt_preserves_checkpoint_and_resume(document, tmp_path, stop_signal, exit_code, command):
    workspace = tmp_path / "work"
    source = document if command == "ocr" else payload(invoke(workspace, "ocr", document))["job_id"]
    # Delay a synthetic page in the CLI process to make interruption deterministic;
    # the first page still passes through the real worker and checkpoint writer.
    program = '''
import asyncio
from zotero_mcp.pdf import PdfService
from zotero_mcp.pdf_export import ExportService
from zotero_mcp.pdf_cli import main
import sys
service, method = (ExportService, "page") if "export" in sys.argv else (PdfService, "_page")
original = getattr(service, method)
async def delayed(self, job, key):
    if key == "2":
        await asyncio.sleep(60)
    return await original(self, job, key)
setattr(service, method, delayed)
main()
'''
    process = subprocess.Popen([sys.executable, "-c", program, "--workspace", str(workspace),
                                "--json", command, str(source)], env=environment(),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        checkpoints = []
        while time.monotonic() < deadline and process.poll() is None:
            pattern = "job-*/page-1.json" if command == "ocr" else "export-*/layer-1.json"
            checkpoints = list(workspace.glob(pattern))
            if checkpoints:
                break
            time.sleep(0.05)
        assert checkpoints, "First page did not checkpoint before interruption"
        checkpoint = checkpoints[0]
        saved = checkpoint.read_bytes()
        modified = checkpoint.stat().st_mtime_ns
        process.send_signal(stop_signal)
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == exit_code, stderr
        assert not stdout and "checkpoints are retained" in stderr
        job_id = checkpoint.parent.name
        assert payload(invoke(workspace, "status", job_id))["state"] in ("cancelled", "interrupted")
        resumed = payload(invoke(workspace, "resume", job_id))
        assert resumed["state"] == "succeeded"
        assert resumed["progress"]["completed"] == 2
        assert checkpoint.read_bytes() == saved and checkpoint.stat().st_mtime_ns == modified
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=15)


def test_failed_job_returns_nonzero_and_json(monkeypatch, capsys, tmp_path):
    async def failed(*args):
        return {"state": "partial", "error": "Synthetic page failure"}
    monkeypatch.setattr(pdf_cli, "execute", failed)
    with pytest.raises(SystemExit) as error:
        pdf_cli.main(["--workspace", str(tmp_path), "--json", "resume", "job-test"])
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out)["state"] == "partial"
