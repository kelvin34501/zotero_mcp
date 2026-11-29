"""Versioned, private OCR checkpoints and nonblocking interprocess locks."""

import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PdfError(Exception):
    """A controlled error safe to return through MCP."""


def pymupdf_identity() -> dict[str, str]:
    # Older environments and their checkpoints used the full PyMuPDF distribution.
    installed = {}
    for name in ("pymupdf-lite", "pymupdf"):
        try:
            installed[name] = version(name)
        except PackageNotFoundError:
            continue
    if not installed:
        raise PdfError("PDF support is unavailable; install the pdf extra.")
    if len(installed) > 1:
        raise PdfError("Both PyMuPDF distributions are installed. Install the pdf extra in a fresh environment.")
    return installed


def select_pages(total: int, selection: str | None = None, page: int | None = None,
                 page_count: int | None = None) -> list[int]:
    if selection is not None:
        if page is not None or page_count is not None:
            raise PdfError("Use pages or page/page_count, not both.")
        if selection == "all":
            return list(range(1, total + 1))
        if len(selection) > 4096:
            raise PdfError("Page selection is too long.")
        selected = set()
        for segment in selection.split(","):
            match = re.fullmatch(r"\s*([0-9]{1,5})(?:\s*-\s*([0-9]{1,5}))?\s*", segment)
            if not match:
                raise PdfError("Use pages such as '1,3-6,12' or 'all'.")
            first, last = int(match[1]), int(match[2] or match[1])
            if not 1 <= first <= last <= total:
                raise PdfError("Page selection is outside this PDF or has a reversed range.")
            selected.update(range(first, last + 1))
        return sorted(selected)
    first, count = 1 if page is None else page, 1 if page_count is None else page_count
    if type(first) is not int or type(count) is not int or not 1 <= first <= total or not 1 <= count <= 10000:
        raise PdfError("Page selection is outside this PDF.")
    # Preserve the original contiguous selector's clipping at the end of the PDF.
    return list(range(first, min(first + count, total + 1)))


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    backend: Literal["auto", "native", "tesseract", "rapidocr"] = "tesseract"
    languages: str = Field(default="eng", pattern=r"^[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*$", max_length=100)
    dpi: int = Field(default=300, ge=72, le=400)
    force: bool = False

    @model_validator(mode="after")
    def language_mode(self):
        if self.backend != "tesseract" and self.languages != "auto":
            raise ValueError("This backend requires languages='auto'.")
        if self.backend == "native" and self.force:
            raise ValueError("Forced OCR requires a recognition engine.")
        if self.backend == "tesseract" and self.languages == "auto":
            raise ValueError("Tesseract requires explicit languages.")
        return self


class PageState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    state: Literal["pending", "running", "completed", "failed", "interrupted"] = "pending"
    attempts: int = Field(default=0, ge=0, le=3)
    pixels: int = Field(ge=0)
    checksum: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    error: str | None = Field(default=None, max_length=500)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    job_id: str = Field(pattern=r"^job-[a-zA-Z0-9_-]+$")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    settings: Settings
    total_pages: int = Field(ge=1, le=10000)
    pages: dict[str, PageState] = Field(min_length=1, max_length=10000)
    identity: dict | None = None
    state: Literal["queued", "running", "succeeded", "partial", "failed", "cancelled", "interrupted"] = "queued"
    error: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def check_pages(self):
        if any(not re.fullmatch(r"[1-9][0-9]{0,4}", key) or int(key) > self.total_pages for key in self.pages):
            raise ValueError("Invalid page map.")
        return self


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def file_hash(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        raise PdfError("Missing or unreadable snapshot/model file.") from None


def atomic_json(path: Path, value) -> None:
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read_json(path: Path, limit: int = 8 * 1024 * 1024) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (OSError, ValueError):
        raise PdfError("Missing, corrupt, or oversized job artifact.") from None


class FileLock:
    def __init__(self, path: Path):
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            raise PdfError("Cannot open processing lock; check the working directory.") from None
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif os.name == "nt":
                import msvcrt

                if os.fstat(self.fd).st_size == 0:
                    os.write(self.fd, b"0")
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                raise OSError("Unsupported locking platform")
        except OSError:
            os.close(self.fd)
            self.fd = None
            raise PdfError("Another server or request holds this processing lock.") from None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
