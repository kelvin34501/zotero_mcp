"""Configured file access, persistent page checkpoints, and isolated PDF workers."""

import asyncio
from collections import Counter
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import sys
import tempfile
from typing import Any

from pydantic import ValidationError

from .ocr_schedule import Scheduler, tree_rss_mib
from .pdf_export import ExportService
from .ocr_state import (FileLock, Manifest, PageState, PdfError, Settings, atomic_json,
                        file_hash, fingerprint, read_json, select_pages)

MAX_INPUT_BYTES = 128 * 1024 * 1024


@dataclass
class Job:
    directory: Path
    manifest: Manifest
    lock: FileLock
    task: asyncio.Task | None = None


class PdfService:
    def __init__(self, roots: list[Path], workspace: Path, *, timeout: float = 600,
                 max_workers: int = 2, memory_mib: int = 2048, max_input_mib: int | None = None):
        if not roots:
            raise ValueError("At least one file root is required.")
        self.roots = tuple(root.resolve(strict=True) for root in roots)
        if not all(root.is_dir() for root in self.roots):
            raise ValueError("File roots must be existing directories.")
        if max_input_mib is not None and not 1 <= max_input_mib <= 16384:
            raise ValueError("Maximum PDF input must be 1–16384 MiB.")
        self.workspace = workspace.resolve()
        self.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.workspace.chmod(0o700)
        self.timeout, self.max_input_mib = timeout, max_input_mib
        self.scheduler = Scheduler(max_workers, memory_mib)
        self._jobs: dict[str, Job] = {}
        self._active = 0
        self._workspace_lock: FileLock | None = None
        self._errors: dict[str, str] = {}
        self._closed = False
        self.exports = ExportService(self)

    def _claim_workspace(self):
        if self._closed:
            raise PdfError("This PDF service has been closed; reconnect to the server.")
        if self._workspace_lock is None:
            self._workspace_lock = FileLock(self.workspace / ".runner.lock")

    def _snapshot(self, source: str, directory: Path) -> str:
        maximum = MAX_INPUT_BYTES if self.max_input_mib is None else self.max_input_mib * 1024 * 1024
        try:
            path = Path(source).resolve(strict=True)
            if not any(path.is_relative_to(root) for root in (*self.roots, self.workspace)):
                raise PdfError("File is outside the configured file roots.")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as incoming:
                info = os.fstat(incoming.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise PdfError("Input must be a regular file.")
                if info.st_size > maximum:
                    raise PdfError(f"PDF exceeds the {maximum // (1024 * 1024)} MiB input limit.")
                if shutil.disk_usage(directory).free < info.st_size + 64 * 1024 * 1024:
                    raise PdfError("Insufficient disk space for the PDF snapshot and working files.")
                digest, size = hashlib.sha256(), 0
                destination = directory / "input.partial"
                with destination.open("xb") as outgoing:
                    destination.chmod(0o600)
                    while chunk := incoming.read(1024 * 1024):
                        size += len(chunk)
                        if size > maximum:
                            raise PdfError("PDF exceeds the configured input limit.")
                        digest.update(chunk)
                        outgoing.write(chunk)
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
                after = os.fstat(incoming.fileno())
                if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns
                ):
                    raise PdfError("Input changed while being copied; retry with a stable file.")
                destination.replace(directory / "input.pdf")
                return digest.hexdigest()
        except (OSError, ValueError):
            raise PdfError("Cannot read or snapshot the local file; check permissions and disk space.") from None

    async def _prepare(self, path: str, operation: str, options: dict) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="job-", dir=self.workspace))
        digest = await asyncio.to_thread(self._snapshot, path, directory)
        atomic_json(directory / "request.json", {"operation": operation, "source_sha256": digest, **options})
        return directory

    @staticmethod
    def _read_result(directory: Path) -> dict:
        return read_json(directory / "result.json")

    async def _worker(self, directory: Path, timeout: float, job=None) -> dict:
        request_path = directory / "request.json"
        request = read_json(request_path) if request_path.exists() else {}
        backend = request.get("backend", "pdf")
        source = directory.parent / "input.pdf" if request.get("operation") in ("ocr_page", "export_layer") else directory / "input.pdf"
        size = source.stat().st_size if source.exists() else 0
        size += request.get("extra_input_bytes", 0)
        reservation = self.scheduler.estimate(backend, request.get("pixels", 0), size)
        calibration_key = backend if request.get("operation") == "ocr_page" else "pdf"
        if request.get("check_rapidocr"):
            calibration_key = "rapidocr_setup"
        async with self.scheduler.slot(calibration_key, reservation):
            environment = dict(os.environ)
            environment["ZOTERO_MCP_WORKER_PARENT"] = str(os.getpid())
            for key in ("OMP_THREAD_LIMIT", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
                environment[key] = "1"
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "zotero_mcp.pdf_worker", str(directory), env=environment,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=(os.name == "posix"),
            )
            waiter = asyncio.create_task(process.wait())
            peak = 0.0
            try:
                async with asyncio.timeout(timeout):
                    while not waiter.done():
                        peak = max(peak, tree_rss_mib(process.pid))
                        if peak > reservation:
                            raise PdfError("Worker exceeded its memory reservation; increase the budget or reduce page DPI.")
                        try:
                            await asyncio.wait_for(asyncio.shield(waiter), 0.1)
                        except TimeoutError:
                            pass
            except BaseException:
                if process.returncode is None:
                    try:
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    except ProcessLookupError:
                        pass
                await waiter
                raise
            finally:
                self.scheduler.observe(calibration_key, peak)
            if process.returncode:
                raise PdfError("PDF worker failed; input may be invalid or exceed processing limits.")
            result = self._read_result(directory)
            if "error" in result:
                raise PdfError(result["error"])
            result["process_tree_peak_rss_mib"] = round(peak, 2)
            return result

    async def run(self, path: str, operation: str, **options: Any) -> dict:
        if self._active >= 8:
            raise PdfError("PDF queue is full; wait for a job to finish.")
        self._claim_workspace()
        self._active += 1
        try:
            async with asyncio.timeout(90):
                directory = await self._prepare(path, operation, options)
                return await self._worker(directory, 60)
        except TimeoutError:
            raise PdfError("PDF operation timed out.") from None
        finally:
            self._active -= 1

    def _save(self, job: Job):
        try:
            atomic_json(job.directory / "manifest.json", job.manifest.model_dump())
        except OSError:
            raise PdfError("Cannot save the OCR checkpoint manifest; check disk space and permissions.") from None

    async def start_ocr(self, path: str, *, pages: str | None = None, page: int | None = None,
                        page_count: int | None = None, backend: str = "auto",
                        languages: str | None = None, **options: Any) -> dict:
        if self._active >= 8:
            raise PdfError("OCR job limit reached; wait for a job to finish.")
        if backend not in ("auto", "tesseract", "rapidocr"):
            raise PdfError("Invalid OCR backend.")
        if backend == "auto" and languages is not None:
            backend = "rapidocr" if languages == "auto" else "tesseract"
        if languages is None:
            languages = "eng" if backend == "tesseract" else "auto"
        try:
            settings = Settings(backend=backend, languages=languages, **options)
        except ValidationError:
            raise PdfError("Invalid OCR settings or language selection.") from None
        select_pages(10000, pages, page, page_count)
        self._claim_workspace()
        self._active += 1
        lock = None
        try:
            directory = await self._prepare(path, "catalog", {**settings.model_dump(), "pages": pages,
                                                                 "page": page, "page_count": page_count})
            catalog = await self._worker(directory, 60)
            manifest = Manifest(job_id=directory.name, source_sha256=catalog["source_sha256"],
                settings=settings, total_pages=catalog["total_pages"],
                pages={key: PageState(pixels=value) for key, value in catalog["page_pixels"].items()})
            lock = FileLock(directory / ".job.lock")
            job = Job(directory, manifest, lock)
            self._save(job)
            self._launch(job, list(manifest.pages))
            return self.status(directory.name)
        except BaseException:
            self._active -= 1
            if lock:
                lock.close()
            raise

    def _launch(self, job: Job, selected: list[str]):
        self._errors.pop(job.directory.name, None)
        self._jobs[job.directory.name] = job
        job.task = asyncio.create_task(self._finish(job, selected))
        def done(task):
            try:
                if task.cancelled():
                    job.manifest.state = "cancelled"
                    self._save(job)
                elif task.exception() is not None:
                    self._errors[job.directory.name] = "Could not persist OCR job state; check storage before resuming."
            except PdfError:
                self._errors[job.directory.name] = "Could not persist OCR job state; check storage before resuming."
            job.lock.close()
            self._jobs.pop(job.directory.name, None)
            self._active -= 1
        job.task.add_done_callback(done)

    def _directory(self, job_id: str) -> Path:
        if not re.fullmatch(r"job-[a-zA-Z0-9_-]{1,90}", job_id):
            raise PdfError("Unknown job ID.")
        directory = self.workspace / job_id
        if directory.is_symlink() or not directory.is_dir():
            raise PdfError("Unknown job ID.")
        return directory

    def _manifest(self, job_id: str) -> Manifest:
        if job_id in self._jobs:
            return self._jobs[job_id].manifest
        try:
            manifest = Manifest.model_validate(read_json(self._directory(job_id) / "manifest.json"))
            if manifest.job_id != job_id:
                raise ValueError
            return manifest
        except (ValueError, PdfError):
            raise PdfError("Unknown job ID or corrupt job manifest.") from None

    def _checkpoint(self, directory: Path, manifest: Manifest, key: str) -> dict:
        envelope = read_json(directory / f"page-{key}.json")
        data, checksum = envelope.get("data"), envelope.get("checksum")
        if not isinstance(data, dict) or fingerprint(data) != checksum:
            raise PdfError("OCR page checkpoint is corrupt.")
        expected = manifest.pages[key].checksum
        if expected is not None and expected != checksum:
            raise PdfError("OCR page checkpoint changed after completion.")
        if (data.get("source_sha256") != manifest.source_sha256 or
            data.get("settings_sha256") != fingerprint(manifest.settings.model_dump()) or
            data.get("identity_sha256") != fingerprint(manifest.identity) or
            data.get("record", {}).get("page") != int(key)):
            raise PdfError("OCR checkpoint does not match this job.")
        return envelope

    def _recover(self, job: Job):
        for key, page in job.manifest.pages.items():
            artifact = job.directory / f"page-{key}.json"
            if artifact.exists() or page.state == "completed":
                envelope = self._checkpoint(job.directory, job.manifest, key)
                page.state, page.checksum = "completed", envelope["checksum"]
                page.error = None
            elif page.state == "running":
                page.state = "interrupted"

    async def resume(self, job_id: str, *, pages: str | None = None, retry_failed: bool = False) -> dict:
        if job_id.startswith("export-"):
            if pages is not None or retry_failed:
                raise PdfError("Export resume uses its fixed captured selection; omit pages and retry_failed.")
            return await self.exports.resume(job_id)
        if self._active >= 8:
            raise PdfError("OCR job limit reached; wait for a job to finish.")
        self._claim_workspace()
        directory = self._directory(job_id)
        lock = FileLock(directory / ".job.lock")
        self._active += 1
        try:
            manifest = self._manifest(job_id)
            job = Job(directory, manifest, lock)
            if await asyncio.to_thread(file_hash, directory / "input.pdf") != manifest.source_sha256:
                raise PdfError("Saved input snapshot changed; create a new job from the intended file.")
            self._recover(job)
            self._save(job)
            selected = [str(n) for n in select_pages(manifest.total_pages, pages)] if pages is not None else list(manifest.pages)
            if any(key not in manifest.pages for key in selected):
                raise PdfError("Resume pages must belong to the original job selection.")
            pending = [key for key in selected if manifest.pages[key].state != "completed" and
                       (manifest.pages[key].state != "failed" or retry_failed)]
            if any(manifest.pages[key].attempts >= 3 for key in pending):
                raise PdfError("A selected page reached its three-attempt limit; create a new job.")
            if not pending:
                if all(page.state == "completed" for page in manifest.pages.values()):
                    manifest.state, manifest.error = "succeeded", None
                    self._save(job)
                    lock.close()
                    self._active -= 1
                    return self.status(job_id)
                raise PdfError("No resumable pages selected; failed pages require retry_failed=true.")
            await self._identity(job, prepare=manifest.identity is None)
            for key in pending:
                manifest.pages[key].state, manifest.pages[key].error = "pending", None
            manifest.state, manifest.error = "queued", None
            self._save(job)
            self._launch(job, pending)
            return self.status(job_id)
        except BaseException:
            lock.close()
            self._active -= 1
            raise

    async def _worker_identity(self, job: Job, settings: Settings, *, prepare: bool,
                               check_rapidocr: bool = False) -> dict:
        atomic_json(job.directory / "request.json", {"operation": "identity",
            **settings.model_dump(), "model_root": str(self.workspace / "model"), "prepare": prepare,
            "check_rapidocr": check_rapidocr,
            "pixels": max(page.pixels for page in job.manifest.pages.values()) if check_rapidocr else 0})
        return (await self._worker(job.directory, self.timeout))["identity"]

    async def _select_engine(self, job: Job) -> tuple[Settings, dict]:
        settings = job.manifest.settings
        if not settings.force:
            atomic_json(job.directory / "request.json", {"operation": "native_identity",
                "source_sha256": job.manifest.source_sha256, "selected": [int(key) for key in job.manifest.pages]})
            native = (await self._worker(job.directory, self.timeout))["identity"]
            if native is not None:
                return settings.model_copy(update={"backend": "native"}), native

        rapid = settings.model_copy(update={"backend": "rapidocr"})
        try:
            identity = await self._worker_identity(job, rapid, prepare=True, check_rapidocr=True)
            return rapid, identity
        except (PdfError, TimeoutError):
            tesseract = settings.model_copy(update={"backend": "tesseract", "languages": "eng"})
            identity = await self._worker_identity(job, tesseract, prepare=True)
            if not identity["executable_sha256"]:
                raise PdfError("No usable OCR engine. Install RapidOCR with ONNX Runtime or Tesseract with English data.") from None
            return tesseract, identity

    async def _identity(self, job: Job, *, prepare: bool):
        manifest = job.manifest
        settings = manifest.settings
        if settings.backend == "auto":
            settings, actual = await self._select_engine(job)
        else:
            actual = await self._worker_identity(job, settings, prepare=prepare)
        if manifest.identity is not None and manifest.identity != actual:
            raise PdfError("OCR engine or models changed; create a new job instead of mixing results.")
        manifest.settings = settings
        manifest.identity = actual
        self._save(job)

    async def _page(self, job: Job, key: str):
        manifest, page = job.manifest, job.manifest.pages[key]
        if page.attempts >= 3:
            page.state, page.error = "failed", "Page reached its three-attempt limit."
            self._save(job)
            return
        page.state, page.error = "running", None
        page.attempts += 1
        self._save(job)
        attempt = job.directory / f"attempt-{key}-{page.attempts}"
        attempt.mkdir(mode=0o700)
        atomic_json(attempt / "request.json", {"operation": "ocr_page", **manifest.settings.model_dump(),
            "page": int(key), "page_count": 1, "pixels": page.pixels,
            "source_sha256": manifest.source_sha256, "identity": manifest.identity,
            "model_root": str(self.workspace / "model")})
        try:
            result = await self._worker(attempt, self.timeout)
            data = {"source_sha256": manifest.source_sha256,
                    "settings_sha256": fingerprint(manifest.settings.model_dump()),
                    "identity_sha256": fingerprint(manifest.identity), "record": result["pages"][0],
                    "metrics": {key: value for key, value in result.items() if key.endswith("rss_mib")}}
            checksum = fingerprint(data)
            atomic_json(job.directory / f"page-{key}.json", {"data": data, "checksum": checksum})
            page.state, page.checksum = "completed", checksum
        except asyncio.CancelledError:
            page.state = "interrupted"
            raise
        except TimeoutError:
            page.state, page.error = "failed", "OCR page timed out."
        except PdfError as error:
            page.state, page.error = "failed", str(error)
        except Exception:
            page.state, page.error = "failed", "OCR page failed; check input and disk space."
        finally:
            self._save(job)
            shutil.rmtree(attempt, ignore_errors=True)

    async def _finish(self, job: Job, selected: list[str]):
        tasks: list[asyncio.Task] = []
        try:
            job.manifest.state = "running"
            self._save(job)
            if job.manifest.identity is None:
                await self._identity(job, prepare=True)
            iterator = iter(selected)
            async def consume():
                for key in iterator:
                    await self._page(job, key)
            tasks = [asyncio.create_task(consume()) for _ in range(self.scheduler.max_workers)]
            await asyncio.gather(*tasks)
            states = Counter(page.state for page in job.manifest.pages.values())
            if states["completed"] == len(job.manifest.pages):
                job.manifest.state = "succeeded"
            elif states["pending"] or states["interrupted"]:
                job.manifest.state = "interrupted"
            else:
                job.manifest.state = "partial" if states["completed"] else "failed"
        except asyncio.CancelledError:
            job.manifest.state = "cancelled"
        except TimeoutError:
            job.manifest.state, job.manifest.error = "failed", "OCR initialization timed out."
        except PdfError as error:
            job.manifest.state, job.manifest.error = "failed", str(error)
        except Exception:
            job.manifest.state, job.manifest.error = "failed", "OCR coordinator failed; check storage and engine installation."
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._save(job)

    def status(self, job_id: str, start: int = 0, limit: int = 25) -> dict:
        if job_id.startswith("export-"):
            return self.exports.status(job_id, start, limit)
        manifest = self._manifest(job_id)
        state = manifest.state
        error = manifest.error
        if job_id in self._errors:
            state, error = "failed", self._errors[job_id]
        if job_id not in self._jobs and state in ("queued", "running"):
            try:
                lock = FileLock(self._directory(job_id) / ".job.lock")
            except PdfError:
                pass
            else:
                lock.close()
                state = "interrupted"
        recovered_view = state == "interrupted" and job_id not in self._jobs
        def page_state(page):
            return "interrupted" if recovered_view and page.state == "running" else page.state
        counts = Counter(page_state(page) for page in manifest.pages.values())
        keys = sorted(manifest.pages, key=int)
        end = min(start + limit, len(keys))
        return {"job_id": job_id, "state": state, "error": error,
                "source_sha256": manifest.source_sha256, "settings": manifest.settings.model_dump(),
                "progress": {"total": len(keys), **{name: counts[name] for name in
                             ("pending", "running", "completed", "failed", "interrupted")}},
                "pages": [{"page": int(key), **manifest.pages[key].model_dump(exclude={"checksum", "pixels"}),
                           "state": page_state(manifest.pages[key])}
                          for key in keys[start:end]], "next_start": end if end < len(keys) else None,
                "scheduler": self.scheduler.status(),
                "result": {"page_count": counts["completed"], "output_kind": "page_checkpoints",
                           "output_path": str(self._directory(job_id) / "manifest.json")}}

    def list_jobs(self, start: int = 0, limit: int = 25) -> dict:
        paths = sorted(path for pattern in ("job-*", "export-*") for path in self.workspace.glob(pattern)
                       if not path.is_symlink() and (path / "manifest.json").is_file())
        rows = []
        for path in paths[start:start + limit]:
            try:
                status = self.status(path.name, 0, 1)
                rows.append({key: status[key] for key in ("job_id", "state", "progress")})
            except PdfError:
                rows.append({"job_id": path.name, "state": "corrupt"})
        end = start + len(rows)
        return {"jobs": rows, "total": len(paths), "next_start": end if end < len(paths) else None}

    async def cancel(self, job_id: str) -> dict:
        if job_id.startswith("export-"):
            return await self.exports.cancel(job_id)
        self._manifest(job_id)
        job = self._jobs.get(job_id)
        if job and job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
        elif not job:
            lock = FileLock(self._directory(job_id) / ".job.lock")
            lock.close()
        return self.status(job_id)

    def result(self, job_id: str, page: int, start: int, limit: int) -> dict:
        manifest = self._manifest(job_id)
        if str(page) not in manifest.pages:
            raise PdfError("Page was not included in this OCR job.")
        directory = self._directory(job_id)
        if not (directory / f"page-{page}.json").exists():
            raise PdfError("This page has no completed OCR checkpoint yet.")
        data = self._checkpoint(directory, manifest, str(page))["data"]
        record, blocks = data["record"], data["record"]["blocks"]
        end = min(start + limit, len(blocks))
        return {"page": page, "method": record["method"], "blocks": blocks[start:end],
                "total_blocks": len(blocks), "next_start": end if end < len(blocks) else None,
                "metrics": data["metrics"]}

    async def close(self):
        self._closed = True
        await self.exports.close()
        jobs = list(self._jobs.values())
        for job in jobs:
            if job.task and not job.task.done():
                job.task.cancel()
        await asyncio.gather(*(job.task for job in jobs if job.task), return_exceptions=True)
        if self._workspace_lock:
            self._workspace_lock.close()
            self._workspace_lock = None
