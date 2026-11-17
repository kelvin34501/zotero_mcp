"""Private subprocess entry point. Never writes to an input PDF or to stdout."""

import csv
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import signal
import threading
import time

from .ocr_engine import engine_identity
from .ocr_state import PdfError, atomic_json, select_pages


class ProcessingError(Exception):
    pass


def _watch_parent():
    """Do not leave a native OCR process tree behind after the MCP server crashes."""
    expected = os.environ.get("ZOTERO_MCP_WORKER_PARENT")
    if os.name != "posix" or not expected or not expected.isdigit():
        return
    def watch():
        while True:
            if os.getppid() != int(expected):
                if os.getpgrp() == os.getpid():
                    os.killpg(os.getpid(), signal.SIGKILL)
                os._exit(1)
            time.sleep(0.1)
    threading.Thread(target=watch, daemon=True).start()


def _render(page, dpi: int):
    import pymupdf

    width, height = page.rect.width * dpi / 72, page.rect.height * dpi / 72
    if not all(math.isfinite(n) and 0 < n <= 16000 for n in (width, height)) or width * height > 25_000_000:
        raise ProcessingError("Page exceeds the 25 megapixel rendering limit; use a lower DPI.")
    return page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)


def _tesseract(image: Path, languages: str, dpi: int) -> list[dict]:
    executable = shutil.which("tesseract")
    if executable is None:
        raise ProcessingError("Tesseract is not installed; install it and the requested language data.")
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", languages):
        raise ProcessingError("Invalid Tesseract language selection.")
    available = subprocess.run([executable, "--list-langs"], capture_output=True, timeout=15)
    installed = set(available.stdout.decode("utf-8", errors="replace").splitlines())
    if available.returncode or not set(languages.split("+")).issubset(installed):
        raise ProcessingError("Requested Tesseract language data is not installed.")
    output = image.with_suffix("")
    completed = subprocess.run(
        [executable, str(image), str(output), "-l", languages, "--dpi", str(dpi),
         "--oem", "1", "tsv"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
    )
    if completed.returncode:
        raise ProcessingError("Tesseract could not process this page.")
    path = output.with_suffix(".tsv")
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ProcessingError("OCR page result exceeds the 8 MiB limit.")
    records = csv.DictReader(io.StringIO(path.read_text(encoding="utf-8")), delimiter="\t", quoting=csv.QUOTE_NONE)
    blocks = []
    for row in records:
        if row.get("level") != "5" or not row.get("text", "").strip():
            continue
        x, y, w, h = (float(row[key]) for key in ("left", "top", "width", "height"))
        blocks.append({"text": row["text"], "bbox": [x, y, x + w, y + h],
                       "confidence": max(0.0, min(1.0, float(row["conf"]) / 100))})
    return blocks


def _rapid_engine(model_directory: Path):
    try:
        from rapidocr import RapidOCR
        import onnxruntime  # noqa: F401 — ensure a usable inference backend is installed
    except ImportError:
        raise ProcessingError("RapidOCR is unavailable; install the ocr extra.") from None
    return RapidOCR(params={"Global.model_root_dir": str(model_directory),
                            "EngineConfig.onnxruntime.intra_op_num_threads": 1,
                            "EngineConfig.onnxruntime.inter_op_num_threads": 1})


def _rapid(engine, image: Path) -> list[dict]:
    result = engine(str(image))
    if result.txts is None:
        return []
    blocks = []
    for box, text, score in zip(result.boxes, result.txts, result.scores, strict=True):
        xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
        blocks.append({"text": text, "bbox": [min(xs), min(ys), max(xs), max(ys)],
                       "confidence": float(score)})
    return blocks


def _ocr(document, directory: Path, request: dict) -> dict:
    first, count = request["page"], request["page_count"]
    if first > len(document):
        raise ProcessingError("Page is outside this PDF.")
    backend, dpi = request["backend"], request["dpi"]
    if backend == "rapidocr" and request["languages"] != "auto":
        raise ProcessingError("RapidOCR uses its installed model languages; select languages='auto'.")
    if backend == "tesseract" and request["languages"] == "auto":
        raise ProcessingError("Select Tesseract languages explicitly, for example 'eng' or 'eng+deu'.")
    engine = None
    pages = []
    characters = 0
    for number in range(first - 1, min(first - 1 + count, len(document))):
        page = document[number]
        native = page.get_text("blocks", sort=True)
        native = [block for block in native if block[6] == 0 and block[4].strip()]
        if native and not request["force"]:
            blocks = [{"text": block[4], "bbox": list(block[:4]), "confidence": None} for block in native]
            method = "native"
        else:
            pixmap = _render(page, dpi)
            image = directory / f"page-{number + 1}.png"
            pixmap.save(str(image))
            if backend == "tesseract":
                blocks = _tesseract(image, request["languages"], dpi)
            else:
                if engine is None:
                    engine = _rapid_engine(Path(request.get("model_root", directory.parent / "model")))
                blocks = _rapid(engine, image)
            # Raster coordinates are rotated; native PDF text uses unrotated coordinates.
            import pymupdf

            for block in blocks:
                rect = pymupdf.Rect([coordinate * 72 / dpi for coordinate in block["bbox"]])
                block["bbox"] = list(rect * page.derotation_matrix)
            method = backend
        # Small blocks make MCP pagination bounded without discarding recognized text.
        chunks = []
        for block in blocks:
            for offset in range(0, len(block["text"]), 2000):
                chunks.append({**block, "text": block["text"][offset:offset + 2000]})
        characters += sum(len(block["text"]) for block in chunks)
        if characters > 1_000_000 or sum(len(p["blocks"]) for p in pages) + len(chunks) > 20000:
            raise ProcessingError("OCR result is too large; request fewer pages.")
        pages.append({"page": number + 1, "method": method, "blocks": chunks})
    return {"backend": backend, "page_count": len(pages), "total_characters": characters,
            "coordinate_system": "unrotated PDF points (72 per inch), origin top-left",
            "output_kind": "text_and_coordinates", "pages": pages}


def process(directory: Path, request: dict) -> dict:
    try:
        import pymupdf
    except ImportError:
        raise ProcessingError("PDF support is unavailable; install the pdf extra.") from None
    # MuPDF diagnostics can contain document data; subprocess streams are discarded.
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    operation = request["operation"]
    if operation in ("export_layer", "export_assemble"):
        from .pdf_export_worker import process_export

        return process_export(directory, request)
    if operation == "identity":
        return {"identity": engine_identity(request["backend"], request["languages"],
                 Path(request["model_root"]), prepare=request.get("prepare", False))}
    if operation == "ocr_page":
        actual = engine_identity(request["backend"], request["languages"], Path(request["model_root"]))
        if actual != request["identity"]:
            raise ProcessingError("OCR engine or models changed; create a new job.")
    source = directory.parent / "input.pdf" if operation == "ocr_page" else directory / "input.pdf"
    with pymupdf.open(source) as document:
        if not document.is_pdf:
            raise ProcessingError("Input is not a PDF.")
        if document.needs_pass:
            raise ProcessingError("Encrypted PDFs requiring a password are not supported yet.")
        if len(document) == 0 or len(document) > 10000:
            raise ProcessingError("PDF must contain between 1 and 10000 pages.")
        common = {"source_sha256": request["source_sha256"], "total_pages": len(document)}
        if operation == "identify":
            from .metadata import candidates

            text = "\n".join(document[n].get_text()[:50000] for n in range(min(request["page_count"], len(document))))
            return {**common, "candidates": candidates(text),
                    "pdf_metadata": {name: str(document.metadata.get(name) or "")[:2000]
                                     for name in ("title", "author", "subject")},
                    "searched_pages": min(request["page_count"], len(document)),
                    "note": "Identifiers are candidates, including possible references; no external lookup or OCR was run."}
        if operation == "index_text":
            output = directory / "index.txt"
            size = 0
            has_text = False
            with output.open("wb") as stream:
                for page in document:
                    text = (page.get_text() + "\n").encode("utf-8")
                    has_text |= bool(text.strip())
                    size += len(text)
                    if size > 8 * 1024**2:
                        raise ProcessingError("Index text exceeds 8 MiB; no truncated index was uploaded.")
                    stream.write(text)
            if not has_text:
                raise ProcessingError("PDF has no extractable text; create a searchable OCR export before indexing.")
            return {**common, "output_path": str(output), "bytes": size}
        if operation == "catalog":
            selected = select_pages(len(document), request.get("pages"), request.get("page"), request.get("page_count"))
            geometry = {}
            for number in selected:
                rect = document[number - 1].rect
                pixels = rect.width * rect.height * (request["dpi"] / 72) ** 2
                geometry[str(number)] = math.ceil(pixels) if math.isfinite(pixels) and pixels >= 0 else 10**15
            return {**common, "page_pixels": geometry}
        if operation == "inspect":
            first = request["page"] - 1
            if first >= len(document):
                raise ProcessingError("Page is outside this PDF.")
            end = min(first + request["page_count"], len(document))
            pages = [{"page": i + 1, "width": document[i].rect.width,
                      "height": document[i].rect.height, "rotation": document[i].rotation}
                     for i in range(first, end)]
            return {**common, "repaired_on_open": document.is_repaired, "pages": pages,
                    "next_page": end + 1 if end < len(document) else None}
        if operation == "extract":
            if request["page"] > len(document):
                raise ProcessingError("Page is outside this PDF.")
            # Explicit native extraction; do not trigger model downloads or implicit OCR.
            text = document[request["page"] - 1].get_text("text", sort=True)
            start, limit = request["offset"], request["max_chars"]
            end = min(start + limit, len(text))
            return {**common, "page": request["page"], "text": text[start:end],
                    "total_characters": len(text), "next_offset": end if end < len(text) else None}
        if operation == "repair":
            if len(document) > 100:
                raise ProcessingError("Validated repair is limited to 100 pages per file.")
            # Reopen and render every page after rewriting; compare pixels to the readable input.
            output = directory / "repaired.pdf"
            document.save(output, garbage=3, deflate=True)
            with pymupdf.open(output) as repaired:
                if len(repaired) != len(document) or repaired.is_repaired:
                    raise ProcessingError("Rewritten PDF failed structural validation.")
                for before, after in zip(document, repaired, strict=True):
                    a, b = _render(before, 36), _render(after, 36)
                    if (a.width, a.height, a.digest) != (b.width, b.height, b.digest):
                        raise ProcessingError("Rewritten PDF failed rendered-page validation.")
            return {**common, "output_path": str(output), "validated_pages": len(document),
                    "validation_dpi": 36, "repaired_on_open": document.is_repaired,
                    "original_preserved": True}
        if operation in ("ocr", "ocr_page"):
            result = {**common, **_ocr(document, directory, request)}
            if operation == "ocr_page":
                actual = engine_identity(request["backend"], request["languages"], Path(request["model_root"]))
                if actual != request["identity"]:
                    raise ProcessingError("OCR engine or models changed while processing the page.")
            return result
        raise ProcessingError("Unsupported PDF operation.")


def main() -> None:
    os.umask(0o077)
    _watch_parent()
    directory = Path(sys.argv[1])
    try:
        request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
        if os.name == "posix":
            import resource

            maximum = 256 * 1024**2
            if request.get("operation") == "export_assemble":
                maximum = min(32 * 1024**3, max(maximum, request.get("max_output_bytes", maximum)))
            resource.setrlimit(resource.RLIMIT_FSIZE, (maximum, maximum))
        result = process(directory, request)
        if os.name == "posix":
            divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
            result["worker_peak_rss_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor, 2)
            result["child_peak_rss_mib"] = round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / divisor, 2)
        payload = json.dumps(result, ensure_ascii=False)
        if len(payload.encode("utf-8")) > 8 * 1024 * 1024:
            raise ProcessingError("PDF result exceeds the 8 MiB limit; request fewer pages.")
    except (ProcessingError, PdfError) as error:
        payload = json.dumps({"error": str(error)})
    except subprocess.TimeoutExpired:
        payload = json.dumps({"error": "OCR page timed out."})
    except Exception:
        payload = json.dumps({"error": "Cannot process PDF; check input validity and engine installation."})
    atomic_json(directory / "result.json", json.loads(payload))


if __name__ == "__main__":
    main()
