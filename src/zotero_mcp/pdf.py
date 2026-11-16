"""Local PDF access and bounded, isolated processing jobs.

Roots are supplied by the operator at startup, never by an MCP tool call.
"""

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
from typing import Any

MAX_INPUT_BYTES = 128 * 1024 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024


class PdfError(Exception):
    """A controlled error safe to return through MCP."""


@dataclass
class Job:
    directory: Path
    state: str = "queued"
    result: dict[str, Any] | None = None
    error: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)


class PdfService:
    def __init__(self, roots: list[Path], workspace: Path, *, timeout: float = 600):
        if not roots:
            raise ValueError("At least one file root is required.")
        self.roots = tuple(root.resolve(strict=True) for root in roots)
        if not all(root.is_dir() for root in self.roots):
            raise ValueError("File roots must be existing directories.")
        self.workspace = workspace.resolve()
        self.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.workspace.chmod(0o700)
        self.timeout = timeout
        self._slots = asyncio.Semaphore(1)
        self._jobs: dict[str, Job] = {}
        self._active = 0

    def _snapshot(self, source: str, directory: Path) -> str:
        try:
            path = Path(source).resolve(strict=True)
            if not any(path.is_relative_to(root) for root in (*self.roots, self.workspace)):
                raise PdfError("File is outside the configured file roots.")
            # Resolve symlinks before checking the root; refuse a substituted final symlink.
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as incoming:
                info = os.fstat(incoming.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise PdfError("Input must be a regular file.")
                if info.st_size > MAX_INPUT_BYTES:
                    raise PdfError("PDF exceeds the 128 MiB input limit.")
                digest = hashlib.sha256()
                size = 0
                destination = directory / "input.pdf"
                with destination.open("xb") as outgoing:
                    destination.chmod(0o600)
                    while chunk := incoming.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_INPUT_BYTES:
                            raise PdfError("PDF exceeds the 128 MiB input limit.")
                        digest.update(chunk)
                        outgoing.write(chunk)
                after = os.fstat(incoming.fileno())
                if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns
                ):
                    raise PdfError("Input changed while being copied; retry with a stable file.")
                return digest.hexdigest()
        except (OSError, ValueError):
            raise PdfError("Cannot read the requested local file.") from None

    async def _prepare(self, path: str, operation: str, options: dict) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="job-", dir=self.workspace))
        digest = await asyncio.to_thread(self._snapshot, path, directory)
        request = {"operation": operation, "source_sha256": digest, **options}
        request_path = directory / "request.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        request_path.chmod(0o600)
        return directory

    @staticmethod
    def _read_result(directory: Path) -> dict:
        path = directory / "result.json"
        try:
            if path.stat().st_size > MAX_RESULT_BYTES:
                raise PdfError("PDF result exceeds the 8 MiB limit.")
            result = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (OSError, ValueError):
            raise PdfError("PDF worker did not produce a valid result.") from None

    async def _worker(self, directory: Path, timeout: float, job: Job | None = None) -> dict:
        async with self._slots:
            if job is not None:
                job.state = "running"
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "zotero_mcp.pdf_worker", str(directory),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=(os.name == "posix"),
            )
            try:
                await asyncio.wait_for(process.wait(), timeout=timeout)
            except (TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    try:
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    except ProcessLookupError:
                        pass
                await process.wait()
                raise
            if process.returncode:
                raise PdfError("PDF worker failed; input may be invalid or exceed processing limits.")
            result = self._read_result(directory)
            if "error" in result:
                raise PdfError(result["error"])
            return result

    async def run(self, path: str, operation: str, **options: Any) -> dict:
        if self._active >= 8:
            raise PdfError("PDF queue is full; wait for a job to finish.")
        self._active += 1
        try:
            async with asyncio.timeout(90):
                directory = await self._prepare(path, operation, options)
                return await self._worker(directory, 60)
        except TimeoutError:
            raise PdfError("PDF operation timed out.") from None
        finally:
            self._active -= 1

    async def start_ocr(self, path: str, **options: Any) -> dict:
        if self._active >= 8 or len(self._jobs) >= 100:
            raise PdfError("OCR job limit reached; wait or restart the server after saving results.")
        self._active += 1
        try:
            directory = await self._prepare(path, "ocr", options)
        except BaseException:
            self._active -= 1
            raise
        job = Job(directory)
        job_id = directory.name
        self._jobs[job_id] = job
        job.task = asyncio.create_task(self._finish(job))
        # Callback also runs if a task is cancelled before its coroutine starts.
        job.task.add_done_callback(lambda _: self._release())
        return {"job_id": job_id, "state": job.state}

    def _release(self) -> None:
        self._active -= 1

    async def _finish(self, job: Job) -> None:
        try:
            result = await self._worker(job.directory, self.timeout, job)
            job.result = {key: value for key, value in result.items() if key != "pages"}
            job.state = "succeeded"
        except asyncio.CancelledError:
            job.state = "cancelled"
        except TimeoutError:
            job.state, job.error = "failed", "OCR timed out."
        except PdfError as error:
            job.state, job.error = "failed", str(error)
        except Exception:
            job.state, job.error = "failed", "OCR worker could not be started."

    def _job(self, job_id: str) -> Job:
        if not re.fullmatch(r"job-[a-zA-Z0-9_-]+", job_id) or job_id not in self._jobs:
            raise PdfError("Unknown job ID; jobs are scoped to this server session.")
        return self._jobs[job_id]

    def status(self, job_id: str) -> dict:
        job = self._job(job_id)
        result: dict[str, Any] = {"job_id": job_id, "state": job.state}
        if job.error:
            result["error"] = job.error
        if job.result:
            result["result"] = {key: value for key, value in job.result.items() if key != "pages"}
            result["result"]["output_path"] = str(job.directory / "result.json")
        return result

    async def cancel(self, job_id: str) -> dict:
        job = self._job(job_id)
        if job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            job.state = "cancelled"
        return self.status(job_id)

    def result(self, job_id: str, page: int, start: int, limit: int) -> dict:
        job = self._job(job_id)
        if job.state != "succeeded" or job.result is None:
            raise PdfError("OCR result is available only after the job succeeds.")
        records = self._read_result(job.directory)["pages"]
        record = next((p for p in records if p["page"] == page), None)
        if record is None:
            raise PdfError("Page was not included in this OCR job.")
        blocks = record["blocks"]
        end = min(start + limit, len(blocks))
        return {"page": page, "method": record["method"], "blocks": blocks[start:end],
                "total_blocks": len(blocks), "next_start": end if end < len(blocks) else None}

    async def close(self) -> None:
        jobs = [job for job in self._jobs.values() if job.task and not job.task.done()]
        tasks = [job.task for job in jobs]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for job in jobs:
            job.state = "cancelled"
