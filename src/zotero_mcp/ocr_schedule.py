"""Admission estimates plus sampled process-tree RSS monitoring, not an OS sandbox."""

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import time

from .ocr_state import PdfError

MIB = 1024 * 1024


def memory_available_mib(system_root: Path = Path(os.sep)) -> float | None:
    try:
        import psutil

        available = psutil.virtual_memory().available / MIB
    except (ImportError, OSError):
        return None
    # cgroup v2: consider every ancestor, since an unlimited leaf can have a limited parent.
    root = system_root / "sys/fs/cgroup"
    try:
        membership = system_root / "proc/self/cgroup"
        relative = next(line[3:] for line in membership.read_text().splitlines()
                        if line.startswith("0::"))
        group = (root / relative.lstrip("/")).resolve()
        if group.is_relative_to(root):
            for directory in (group, *group.parents):
                if not directory.is_relative_to(root):
                    break
                limit = (directory / "memory.max").read_text().strip()
                if limit != "max":
                    used = int((directory / "memory.current").read_text())
                    available = min(available, max(0, int(limit) - used) / MIB)
    except (OSError, ValueError, StopIteration):
        pass
    # Common cgroup v1 mount. Unknown layouts fall back to host availability.
    try:
        directory = root / "memory"
        limit = int((directory / "memory.limit_in_bytes").read_text())
        used = int((directory / "memory.usage_in_bytes").read_text())
        available = min(available, max(0, limit - used) / MIB)
    except (OSError, ValueError):
        pass
    return available


def tree_rss_mib(pid: int) -> float:
    try:
        import psutil

        parent = psutil.Process(pid)
        processes = [parent, *parent.children(recursive=True)]
        total = 0
        for process in processes:
            try:
                total += process.memory_info().rss
            except psutil.Error:
                pass
        return total / MIB
    except (ImportError, OSError):
        return 0
    except Exception:
        # The worker may have exited between enumeration and inspection.
        return 0


class Scheduler:
    def __init__(self, max_workers: int = 2, memory_mib: int = 2048):
        if not 1 <= max_workers <= 16 or not 256 <= memory_mib <= 1048576:
            raise ValueError("Workers must be 1–16 and memory budget at least 256 MiB.")
        self.max_workers, self.memory_mib = max_workers, memory_mib
        self.active: dict[int, float] = {}
        self.calibrated: set[str] = set()
        self.peaks: dict[str, float] = {}
        self._next = 0
        self._condition = asyncio.Condition()
        self.wait_timeout = 60.0

    def estimate(self, backend: str, pixels: int, input_bytes: int) -> float:
        base = 640 if backend == "rapidocr" else 256
        # Include decoded image copies, tensors, parser memory, and observed process-tree peaks.
        return max(base + pixels * 24 / MIB + input_bytes * 2 / MIB,
                   self.peaks.get(backend, 0) * 1.25)

    @asynccontextmanager
    async def slot(self, backend: str, estimate: float):
        if estimate > self.memory_mib:
            raise PdfError("Page exceeds the configured OCR memory budget; increase the budget or use a lower DPI.")
        deadline = time.monotonic() + self.wait_timeout
        async with self._condition:
            while True:
                available = memory_available_mib()
                worker_cap = self.max_workers if backend in self.calibrated and available is not None else 1
                reserved = sum(self.active.values())
                fits = reserved + estimate <= self.memory_mib
                # Reserving pending allocations as well as counting used RAM is conservative.
                headroom = available is None or available >= reserved + estimate + 256
                if len(self.active) < worker_cap and fits and headroom:
                    token = self._next
                    self._next += 1
                    self.active[token] = estimate
                    break
                if not self.active and not headroom and time.monotonic() >= deadline:
                    raise PdfError("Insufficient memory headroom to start this page; retry when memory is available.")
                try:
                    await asyncio.wait_for(self._condition.wait(), 0.25)
                except TimeoutError:
                    pass
        try:
            yield estimate
        finally:
            async with self._condition:
                self.active.pop(token, None)
                self._condition.notify_all()

    def observe(self, backend: str, peak: float):
        self.calibrated.add(backend)
        self.peaks[backend] = max(peak, self.peaks.get(backend, 0))

    def status(self):
        return {"max_workers": self.max_workers, "memory_budget_mib": self.memory_mib,
                "active_workers": len(self.active), "reserved_mib": round(sum(self.active.values()), 1),
                "observed_peak_mib": {k: round(v, 1) for k, v in self.peaks.items()}}
