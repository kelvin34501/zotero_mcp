import asyncio
from types import SimpleNamespace

import pytest

from zotero_mcp import ocr_schedule
from zotero_mcp.ocr_schedule import Scheduler
from zotero_mcp.ocr_state import PdfError


async def test_memory_budget_bounds_simultaneous_reservations(monkeypatch):
    monkeypatch.setattr(ocr_schedule, "memory_available_mib", lambda: 10000)
    scheduler = Scheduler(max_workers=3, memory_mib=1024)
    scheduler.calibrated.add("tesseract")
    entered, release = asyncio.Queue(), asyncio.Queue()

    async def work(number):
        async with scheduler.slot("tesseract", 400):
            await entered.put(number)
            await release.get()

    tasks = [asyncio.create_task(work(number)) for number in range(3)]
    try:
        await asyncio.wait_for(entered.get(), 1)
        await asyncio.wait_for(entered.get(), 1)
        assert scheduler.status()["active_workers"] == 2
        assert scheduler.status()["reserved_mib"] == 800
        assert entered.empty()
        await release.put(True)
        await asyncio.wait_for(entered.get(), 1)
        await release.put(True)
        await release.put(True)
        await asyncio.gather(*tasks)
        assert not scheduler.active
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_single_worker_before_calibration_and_with_unknown_memory(monkeypatch):
    monkeypatch.setattr(ocr_schedule, "memory_available_mib", lambda: None)
    scheduler = Scheduler(max_workers=4, memory_mib=4096)
    scheduler.calibrated.add("rapidocr")
    async with scheduler.slot("rapidocr", 600):
        entered = asyncio.Event()
        async def second():
            async with scheduler.slot("rapidocr", 600):
                entered.set()
        task = asyncio.create_task(second())
        await asyncio.sleep(0)
        assert not entered.is_set() and len(scheduler.active) == 1
    await task


async def test_large_page_and_low_headroom_are_actionable(monkeypatch):
    scheduler = Scheduler(memory_mib=512)
    with pytest.raises(PdfError, match="memory budget"):
        async with scheduler.slot("rapidocr", 600):
            pytest.fail("Should not dispatch")
    monkeypatch.setattr(ocr_schedule, "memory_available_mib", lambda: 100)
    scheduler.wait_timeout = 0
    with pytest.raises(PdfError, match="headroom"):
        async with scheduler.slot("tesseract", 300):
            pytest.fail("Should not dispatch")


def test_cgroup_parent_headroom_is_respected(monkeypatch, tmp_path):
    psutil = pytest.importorskip("psutil")
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(available=4096 * 1024**2))
    membership = tmp_path / "proc/self/cgroup"
    membership.parent.mkdir(parents=True)
    group = tmp_path / "sys/fs/cgroup"
    child = group / "child"
    child.mkdir(parents=True)
    membership.write_text(f"0::/{child.name}\n")
    for directory, limit, used in [(child, 512, 400), (group, 1024, 1000)]:
        (directory / "memory.max").write_text(str(limit * 1024**2))
        (directory / "memory.current").write_text(str(used * 1024**2))
    assert ocr_schedule.memory_available_mib(tmp_path) == 24


def test_model_and_render_memory_are_reserved():
    scheduler = Scheduler()
    assert scheduler.estimate("rapidocr", 0, 0) > scheduler.estimate("tesseract", 0, 0)
    assert scheduler.estimate("rapidocr", 20_000_000, 0) > scheduler.estimate("rapidocr", 1_000_000, 0)
    scheduler.observe("rapidocr", 1200)
    assert scheduler.estimate("rapidocr", 0, 0) == 1500


async def test_calibration_limits_first_dispatch(monkeypatch):
    monkeypatch.setattr(ocr_schedule, "memory_available_mib", lambda: 10000)
    scheduler = Scheduler(max_workers=3)
    entered = asyncio.Event()
    async def second():
        async with scheduler.slot("rapidocr", 600):
            entered.set()
    async with scheduler.slot("rapidocr", 600):
        task = asyncio.create_task(second())
        await asyncio.sleep(0)
        assert len(scheduler.active) == 1 and not entered.is_set()
        scheduler.observe("rapidocr", 400)
    await task
