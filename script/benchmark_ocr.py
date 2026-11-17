"""Compare OCR engines on a synthetic scan or a local, transcribed corpus.

Manifest format: [{"path": "tmp/papers/sample.pdf", "page": 1, "text": "expected text"}].
Store real papers, transcripts and reports under ignored tmp/. No corpus is uploaded.
"""

import argparse
import asyncio
import json
from pathlib import Path
import time

from zotero_mcp.pdf import PdfService


def character_error_rate(expected: str, actual: str) -> float:
    # Compare case-sensitive text with normalized whitespace; retain punctuation.
    expected, actual = " ".join(expected.split()), " ".join(actual.split())
    if len(expected) > 10000 or len(actual) > 10000:
        raise ValueError("Benchmark transcripts must be at most 10000 characters per page.")
    previous = list(range(len(actual) + 1))
    for row, a in enumerate(expected, 1):
        current = [row]
        for column, b in enumerate(actual, 1):
            current.append(min(current[-1] + 1, previous[column] + 1,
                               previous[column - 1] + (a != b)))
        previous = current
    return previous[-1] / max(1, len(expected))


def synthetic_sample(directory: Path) -> list[dict]:
    import pymupdf

    text = "Synthetic OCR test.\nThe quick brown fox jumps over the lazy dog.\nResearch paper 2026."
    path = directory / "synthetic-scan.pdf"
    with pymupdf.open() as original, pymupdf.open() as scanned:
        page = original.new_page(width=600, height=300)
        page.insert_text((40, 70), text, fontsize=20)
        raster = page.get_pixmap(dpi=150)
        scanned.new_page(width=600, height=300).insert_image(page.rect, stream=raster.tobytes("png"))
        scanned.save(path)
    return [{"path": str(path), "page": 1, "text": text}]


async def benchmark(args) -> dict:
    workspace = args.work_dir.resolve()
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    samples = json.loads(args.manifest.read_text()) if args.manifest else synthetic_sample(workspace)
    roots = list({Path(sample["path"]).resolve().parent for sample in samples})
    service = PdfService(roots, workspace / "job")
    results = []
    try:
        for sample_number, sample in enumerate(samples, 1):
            for backend in args.backend or ["tesseract", "rapidocr"]:
                started = time.monotonic()
                job = await service.start_ocr(sample["path"], backend=backend,
                    languages=args.languages if backend == "tesseract" else "auto",
                    page=sample["page"], page_count=1, dpi=300, force=True)
                while service.status(job["job_id"])["state"] in ("queued", "running"):
                    await asyncio.sleep(0.1)
                status = service.status(job["job_id"])
                record = {"sample": sample_number, "backend": backend, "state": status["state"],
                          "seconds": round(time.monotonic() - started, 3)}
                if status["state"] == "succeeded":
                    blocks, offset = [], 0
                    while True:
                        result = service.result(job["job_id"], sample["page"], offset, 100)
                        blocks.extend(result["blocks"])
                        if result["next_start"] is None:
                            break
                        offset = result["next_start"]
                    record.update(result["metrics"])
                    actual = " ".join(block["text"] for block in blocks)
                    record["character_error_rate"] = character_error_rate(sample["text"], actual)
                else:
                    record["error"] = status.get("error") or next(
                        (page["error"] for page in status["pages"] if page["error"]), "Job did not succeed.")
                results.append(record)
    finally:
        await service.close()
    return {"corpus": "local" if args.manifest else "synthetic English smoke test",
            "timing": "Includes worker startup and any first-run model downloads; not a warm benchmark.",
            "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", action="append", choices=["tesseract", "rapidocr"])
    parser.add_argument("--languages", default="eng")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--work-dir", type=Path, default=Path("tmp/ocr-benchmark"))
    args = parser.parse_args()
    result = asyncio.run(benchmark(args))
    print(json.dumps(result, indent=2))
    raise SystemExit(any(row["state"] != "succeeded" for row in result["results"]))


if __name__ == "__main__":
    main()
