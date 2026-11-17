"""Restartable searchable copies, independent of recognition and its model cache."""

import asyncio
from dataclasses import dataclass
from functools import cached_property
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .ocr_state import FileLock, PdfError, atomic_json, file_hash, fingerprint, read_json


def renderer_identity() -> dict:
    try:
        return {"pipeline": 1, "pymupdf": version("pymupdf")}
    except PackageNotFoundError:
        raise PdfError("PDF support is unavailable; install the pdf extra.") from None


class ExportManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    kind: Literal["searchable_pdf"] = "searchable_pdf"
    job_id: str = Field(pattern=r"^export-[a-zA-Z0-9_-]{1,90}$")
    source_job: str = Field(pattern=r"^job-[a-zA-Z0-9_-]{1,90}$")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    total_pages: int = Field(ge=1, le=10000)
    checkpoints: dict[str, str] = Field(min_length=1, max_length=10000)
    unprocessed: list[int] = Field(max_length=10000)
    renderer: dict
    completed: dict[str, str] = Field(default_factory=dict, max_length=10000)
    state: Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"] = "queued"
    phase: Literal["layers", "assembly", "complete"] = "layers"
    error: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def check_pages(self):
        if any(not re.fullmatch(r"[1-9][0-9]{0,4}", key) or int(key) > self.total_pages or
               not re.fullmatch(r"[a-f0-9]{64}", value) for key, value in self.checkpoints.items()):
            raise ValueError("Invalid checkpoint map.")
        if (any(key not in self.checkpoints or not re.fullmatch(r"[a-f0-9]{64}", value)
                for key, value in self.completed.items()) or
            any(not 1 <= n <= self.total_pages or str(n) in self.checkpoints for n in self.unprocessed) or
            len(set(self.unprocessed)) != len(self.unprocessed)):
            raise ValueError("Invalid export page selection.")
        return self

    @cached_property
    def context_sha256(self) -> str:
        return fingerprint(self.model_dump(exclude={"completed", "state", "phase", "error"}))

    def context(self) -> str:
        return self.context_sha256


def layer_checkpoint(directory: Path, manifest: ExportManifest, key: str, *, verify_file=True) -> dict:
    envelope = read_json(directory / f"layer-{key}.json")
    data, checksum = envelope.get("data"), envelope.get("checksum")
    if (not isinstance(data, dict) or fingerprint(data) != checksum or
        manifest.completed.get(key, checksum) != checksum or
        data.get("context") != manifest.context() or data.get("page") != int(key) or
        data.get("disposition") not in ("added", "native", "empty")):
        raise PdfError("Export layer checkpoint is corrupt or changed.")
    if data["disposition"] == "added" and verify_file:
        if file_hash(directory / f"layer-{key}.pdf") != data.get("layer_sha256"):
            raise PdfError("Export text layer changed or is missing.")
    return envelope


@dataclass
class ExportJob:
    directory: Path
    manifest: ExportManifest
    lock: FileLock
    task: asyncio.Task | None = None


class ExportService:
    def __init__(self, pdf):
        self.pdf = pdf
        self.jobs: dict[str, ExportJob] = {}
        self.errors: dict[str, str] = {}

    def directory(self, job_id: str) -> Path:
        if not re.fullmatch(r"export-[a-zA-Z0-9_-]{1,90}", job_id):
            raise PdfError("Unknown export ID.")
        directory = self.pdf.workspace / job_id
        if directory.is_symlink() or not directory.is_dir():
            raise PdfError("Unknown export ID.")
        return directory

    def manifest(self, job_id: str) -> ExportManifest:
        if job_id in self.jobs:
            return self.jobs[job_id].manifest
        try:
            result = ExportManifest.model_validate(read_json(self.directory(job_id) / "manifest.json"))
            if result.job_id != job_id:
                raise ValueError
            return result
        except (ValueError, PdfError):
            raise PdfError("Unknown export ID or corrupt export manifest.") from None

    def save(self, job):
        try:
            atomic_json(job.directory / "manifest.json", job.manifest.model_dump())
        except OSError:
            raise PdfError("Cannot save export state; check disk space and permissions.") from None

    def admit(self):
        if self.pdf._active >= 8:
            raise PdfError("PDF queue is full; wait for a job to finish.")
        self.pdf._claim_workspace()
        self.pdf._active += 1

    async def start(self, job_id: str, *, allow_partial: bool = False) -> dict:
        self.admit()
        lock = None
        try:
            source = self.pdf._manifest(job_id).model_copy(deep=True)
            selected = {key: page for key, page in source.pages.items() if page.state == "completed"}
            missing = sorted(int(key) for key in source.pages if key not in selected)
            if missing and not allow_partial:
                raise PdfError("OCR selection is incomplete; finish it or explicitly allow_partial=true.")
            if not selected:
                raise PdfError("No completed OCR pages are available to export.")
            original = self.pdf._directory(job_id)
            if await asyncio.to_thread(file_hash, original / "input.pdf") != source.source_sha256:
                raise PdfError("Saved OCR snapshot changed; export refused.")
            directory = Path(tempfile.mkdtemp(prefix="export-", dir=self.pdf.workspace))
            # One independent snapshot per export; never copy a book per page.
            digest = await asyncio.to_thread(self.pdf._snapshot, str(original / "input.pdf"), directory)
            if digest != source.source_sha256:
                raise PdfError("Saved OCR snapshot changed during export preparation.")
            checksums = {}
            for key in selected:
                envelope = self.pdf._checkpoint(original, source, key)
                atomic_json(directory / f"ocr-{key}.json", envelope)
                checksums[key] = envelope["checksum"]
                await asyncio.sleep(0)
            manifest = ExportManifest(job_id=directory.name, source_job=job_id,
                source_sha256=digest, total_pages=source.total_pages, checkpoints=checksums,
                unprocessed=missing, renderer=renderer_identity())
            lock = FileLock(directory / ".job.lock")
            job = ExportJob(directory, manifest, lock)
            self.save(job)
            self.launch(job)
            return self.status(directory.name)
        except BaseException as error:
            if lock:
                lock.close()
            self.pdf._active -= 1
            if isinstance(error, OSError):
                raise PdfError("Cannot prepare PDF export; check disk space and permissions.") from None
            raise

    def launch(self, job):
        self.errors.pop(job.directory.name, None)
        self.jobs[job.directory.name] = job
        job.task = asyncio.create_task(self.finish(job))
        def done(task):
            try:
                if task.cancelled():
                    job.manifest.state = "cancelled"
                    self.save(job)
                elif task.exception() is not None:
                    self.errors[job.directory.name] = "Could not persist export state; check storage before resuming."
            except PdfError:
                self.errors[job.directory.name] = "Could not persist export state; check storage before resuming."
            job.lock.close()
            self.jobs.pop(job.directory.name, None)
            self.pdf._active -= 1
        job.task.add_done_callback(done)

    def completion(self, directory, manifest, *, verify_file=False):
        marker = read_json(directory / "complete.json")
        output = directory / "searchable.pdf"
        if output.is_symlink():
            raise PdfError("Export output is not a regular artifact.")
        try:
            info = output.stat()
        except OSError:
            raise PdfError("Completed export output is missing.") from None
        if (not stat.S_ISREG(info.st_mode) or not isinstance(marker.get("sha256"), str) or
            not re.fullmatch(r"[a-f0-9]{64}", marker["sha256"]) or not isinstance(marker.get("validation"), dict) or
            marker.get("context") != manifest.context() or
            marker.get("size") != info.st_size or marker.get("mtime_ns") != info.st_mtime_ns or
            marker.get("ctime_ns") != info.st_ctime_ns or
            (verify_file and file_hash(output) != marker.get("sha256"))):
            raise PdfError("Completed export changed or has an invalid completion marker.")
        return marker

    async def resume(self, job_id):
        self.admit()
        lock = None
        try:
            directory = self.directory(job_id)
            lock = FileLock(directory / ".job.lock")
            manifest = self.manifest(job_id)
            job = ExportJob(directory, manifest, lock)
            if await asyncio.to_thread(file_hash, directory / "input.pdf") != manifest.source_sha256:
                raise PdfError("Saved export snapshot changed; create a new export.")
            if (directory / "complete.json").exists():
                await asyncio.to_thread(self.completion, directory, manifest, verify_file=True)
                manifest.state, manifest.phase, manifest.error = "succeeded", "complete", None
                self.save(job)
                self.errors.pop(job_id, None)
                lock.close()
                self.pdf._active -= 1
                return self.status(job_id)
            if manifest.renderer != renderer_identity():
                raise PdfError("PDF renderer changed; create a new export.")
            for key in manifest.checkpoints:
                path = directory / f"layer-{key}.json"
                if path.exists() or key in manifest.completed:
                    envelope = await asyncio.to_thread(layer_checkpoint, directory, manifest, key)
                    manifest.completed[key] = envelope["checksum"]
            manifest.state, manifest.error = "queued", None
            self.save(job)
            self.launch(job)
            return self.status(job_id)
        except BaseException:
            if lock:
                lock.close()
            self.pdf._active -= 1
            raise

    async def page(self, job, key):
        # A crash may leave an attempt directory; never consume its partial output.
        attempt = Path(tempfile.mkdtemp(prefix=f"attempt-{key}-", dir=job.directory))
        try:
            atomic_json(attempt / "request.json", {"operation": "export_layer", "page": int(key),
                "source_sha256": job.manifest.source_sha256, "renderer": job.manifest.renderer,
                "checkpoint": job.manifest.checkpoints[key], "context": job.manifest.context()})
            result = await self.pdf._worker(attempt, self.pdf.timeout)
            data = {name: result[name] for name in ("page", "context", "disposition", "blocks")}
            if data["disposition"] == "added":
                output = job.directory / f"layer-{key}.pdf"
                (attempt / "layer.pdf").replace(output)
                data["layer_sha256"] = await asyncio.to_thread(file_hash, output)
            envelope = {"data": data, "checksum": fingerprint(data)}
            atomic_json(job.directory / f"layer-{key}.json", envelope)
            job.manifest.completed[key] = envelope["checksum"]
            self.save(job)
        finally:
            shutil.rmtree(attempt, ignore_errors=True)

    async def finish(self, job):
        tasks = []
        outcome, message = "failed", None
        try:
            job.manifest.state, job.manifest.phase = "running", "layers"
            self.save(job)
            iterator = iter(key for key in job.manifest.checkpoints if key not in job.manifest.completed)
            async def consume():
                for key in iterator:
                    await self.page(job, key)
            tasks = [asyncio.create_task(consume()) for _ in range(self.pdf.scheduler.max_workers)]
            await asyncio.gather(*tasks)
            job.manifest.phase = "assembly"
            self.save(job)
            layer_bytes = sum((job.directory / f"layer-{key}.pdf").stat().st_size
                              for key in job.manifest.completed
                              if (job.directory / f"layer-{key}.pdf").exists())
            source_bytes = (job.directory / "input.pdf").stat().st_size
            maximum = min(32 * 1024**3, max(256 * 1024**2, 2 * (source_bytes + layer_bytes) + 64 * 1024**2))
            atomic_json(job.directory / "request.json", {"operation": "export_assemble",
                "extra_input_bytes": layer_bytes, "max_output_bytes": maximum})
            await self.pdf._worker(job.directory, max(self.pdf.timeout, min(3600, job.manifest.total_pages * 2)))
            self.completion(job.directory, job.manifest)
            outcome = "succeeded"
        except asyncio.CancelledError:
            outcome = "cancelled"
        except TimeoutError:
            message = "PDF export worker timed out; resume to reuse completed layers."
        except PdfError as error:
            message = str(error)
        except Exception:
            message = "PDF export failed; check storage and input validity."
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A terminal status must not race workers still releasing their reservations.
            job.manifest.state, job.manifest.error = outcome, message
            if outcome == "succeeded":
                job.manifest.phase = "complete"
            self.save(job)

    def status(self, job_id, start=0, limit=25):
        manifest = self.manifest(job_id)
        directory = self.directory(job_id)
        state, error = manifest.state, manifest.error
        if job_id not in self.jobs and state in ("queued", "running"):
            try:
                lock = FileLock(directory / ".job.lock")
            except PdfError:
                pass
            else:
                lock.close()
                state = "interrupted"
        if job_id in self.errors:
            state, error = "failed", self.errors[job_id]
        keys = sorted({int(key) for key in manifest.checkpoints} | set(manifest.unprocessed))
        end = min(start + limit, len(keys))
        rows = []
        for number in keys[start:end]:
            key = str(number)
            row = {"page": number, "state": "unprocessed" if number in manifest.unprocessed else "pending"}
            if key in manifest.completed:
                row.update(state="completed", disposition=layer_checkpoint(directory, manifest, key,
                                                                          verify_file=False)["data"]["disposition"])
            rows.append(row)
        result = None
        if state == "succeeded":
            marker = self.completion(directory, manifest)
            result = {"output_path": str(directory / "searchable.pdf"), "output_kind": "searchable_pdf",
                      "sha256": marker["sha256"], **marker["validation"]}
        return {"job_id": job_id, "kind": "searchable_pdf", "source_job": manifest.source_job,
                "source_sha256": manifest.source_sha256, "state": state, "phase": manifest.phase,
                "error": error, "progress": {"total": len(manifest.checkpoints),
                    "completed": len(manifest.completed), "pending": len(manifest.checkpoints) - len(manifest.completed),
                    "unprocessed": len(manifest.unprocessed)}, "pages": rows,
                "next_start": end if end < len(keys) else None,
                "scheduler": self.pdf.scheduler.status(), "result": result}

    async def cancel(self, job_id):
        self.manifest(job_id)
        job = self.jobs.get(job_id)
        if job and job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
        elif not job:
            lock = FileLock(self.directory(job_id) / ".job.lock")
            lock.close()
        return self.status(job_id)

    async def close(self):
        jobs = list(self.jobs.values())
        for job in jobs:
            if job.task and not job.task.done():
                job.task.cancel()
        await asyncio.gather(*(job.task for job in jobs if job.task), return_exceptions=True)
