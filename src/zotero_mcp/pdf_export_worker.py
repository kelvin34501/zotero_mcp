"""Invisible Unicode layers and validated assembly, run only in PDF subprocesses."""

from collections import Counter
import math
import os
from pathlib import Path
import shutil
import unicodedata

from .ocr_state import PdfError, atomic_json, file_hash, fingerprint, read_json
from .pdf_export import ExportManifest, layer_checkpoint, renderer_identity


def normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFC", text).split())


def ocr_record(directory: Path, key: str, checksum: str, source_hash: str) -> dict:
    envelope = read_json(directory / f"ocr-{key}.json")
    data = envelope.get("data")
    if (not isinstance(data, dict) or fingerprint(data) != checksum or envelope.get("checksum") != checksum or
        data.get("source_sha256") != source_hash or data.get("record", {}).get("page") != int(key)):
        raise PdfError("Saved export OCR checkpoint is corrupt or changed.")
    record = data["record"]
    blocks = record.get("blocks")
    if (record.get("method") not in ("native", "tesseract", "rapidocr") or not isinstance(blocks, list) or
        len(blocks) > 20000):
        raise PdfError("Invalid OCR page record for export.")
    characters = 0
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            raise PdfError("Invalid OCR text block for export.")
        characters += len(block["text"])
        bbox = block.get("bbox")
        if (not isinstance(bbox, list) or len(bbox) != 4 or
            any(type(n) not in (int, float) or not math.isfinite(n) for n in bbox) or
            not bbox[0] < bbox[2] or not bbox[1] < bbox[3]):
            raise PdfError("Invalid OCR coordinates for export.")
    if characters > 1_000_000:
        raise PdfError("OCR page text exceeds the export limit.")
    return record


def prepare_layer(directory, request):
    import pymupdf

    if request["renderer"] != renderer_identity():
        raise PdfError("PDF renderer changed; create a new export.")
    key = str(request["page"])
    record = ocr_record(directory.parent, key, request["checkpoint"], request["source_sha256"])
    with pymupdf.open(directory.parent / "input.pdf") as source:
        page = source[int(key) - 1]
        result = {"page": int(key), "context": request["context"], "blocks": 0}
        # Even force-OCR results must not silently duplicate/replace a native layer.
        if page.get_text().strip():
            return {**result, "disposition": "native"}
        if record["method"] == "native":
            raise PdfError("Native OCR checkpoint no longer matches the saved page.")
        blocks = [block for block in record["blocks"] if block["text"].strip()]
        if not blocks:
            return {**result, "disposition": "empty"}
        with pymupdf.open() as layer:
            target = layer.new_page(width=page.rect.width, height=page.rect.height)
            font = pymupdf.Font("cjk")
            expected = []
            for block in blocks:
                text = " ".join(block["text"].split())
                box = pymupdf.Rect(block["bbox"]) * page.rotation_matrix
                # OCR may round a raster edge by less than one PDF point.
                if not (target.rect + (-1, -1, 1, 1)).contains(box):
                    raise PdfError("OCR text coordinates are outside the saved page.")
                box &= target.rect
                if box.is_empty:
                    raise PdfError("OCR text box has no visible page area.")
                size = box.height / (font.ascender - font.descender)
                width = font.text_length(text, fontsize=size)
                if not math.isfinite(width) or width <= 0:
                    raise PdfError("OCR text cannot be laid out with the export font.")
                origin = pymupdf.Point(box.x0, box.y0 + size * font.ascender)
                writer = pymupdf.TextWriter(target.rect)
                writer.append(origin, text, font=font, fontsize=size)
                writer.write_text(target, render_mode=3,
                                  morph=(origin, pymupdf.Matrix(box.width / width, 1)))
                expected.append(text)
            layer.subset_fonts()
            output = directory / "layer.pdf"
            layer.save(output, deflate=True, garbage=3)
        with pymupdf.open(output) as check:
            if normalized(check[0].get_text()) != normalized("".join(expected)):
                raise PdfError("Text layer failed Unicode extraction validation; unsupported text or layout.")
        with output.open("rb") as stream:
            os.fsync(stream.fileno())
        return {**result, "blocks": len(blocks), "disposition": "added"}


def geometry(page):
    return (list(page.mediabox), list(page.cropbox), list(page.rect), page.rotation)


def assemble(directory, request):
    import pymupdf
    from .pdf_worker import _render

    manifest = ExportManifest.model_validate(read_json(directory / "manifest.json"))
    if manifest.renderer != renderer_identity():
        raise PdfError("PDF renderer changed; create a new export.")
    source_path = directory / "input.pdf"
    if file_hash(source_path) != manifest.source_sha256:
        raise PdfError("Saved export snapshot changed; assembly refused.")
    if set(manifest.completed) != set(manifest.checkpoints):
        raise PdfError("Export layer preparation is incomplete.")
    required = source_path.stat().st_size + request.get("extra_input_bytes", 0) + 64 * 1024**2
    if shutil.disk_usage(directory).free < required:
        raise PdfError("Insufficient disk space for searchable PDF assembly.")
    # Unique partial output means a crash cannot be mistaken for a finished file.
    partial = directory / "searchable.partial.pdf"
    if partial.exists() or partial.is_symlink():
        partial.unlink()
    counts = Counter()
    with pymupdf.open(source_path) as document:
        if len(document) != manifest.total_pages or not document.is_pdf or document.needs_pass:
            raise PdfError("Saved export snapshot is not the expected PDF.")
        for key in sorted(manifest.checkpoints, key=int):
            data = layer_checkpoint(directory, manifest, key)["data"]
            counts[data["disposition"]] += 1
            if data["disposition"] != "added":
                continue
            page = document[int(key) - 1]
            rotation = page.rotation
            with pymupdf.open(directory / f"layer-{key}.pdf") as layer:
                if len(layer) != 1 or layer[0].rect != page.rect:
                    raise PdfError("Export layer geometry does not match the saved page.")
                page.set_rotation(0)
                page.show_pdf_page(page.rect, layer, rotate=rotation, keep_proportion=False)
                page.set_rotation(rotation)
        document.save(partial, deflate=True, garbage=3)
    # Open a fresh original: the assembly document has already been modified.
    with pymupdf.open(source_path) as before, pymupdf.open(partial) as after:
        if after.is_repaired or len(before) != len(after):
            raise PdfError("Searchable PDF failed structural validation.")
        for number in range(len(before)):
            original, generated = before[number], after[number]
            if geometry(original) != geometry(generated):
                raise PdfError("Searchable PDF changed page geometry.")
            a, b = _render(original, 36), _render(generated, 36)
            if (a.width, a.height, a.digest) != (b.width, b.height, b.digest):
                raise PdfError("Searchable PDF changed rendered page appearance.")
            del a, b
            key = str(number + 1)
            expected = original.get_text()
            if key in manifest.checkpoints:
                data = layer_checkpoint(directory, manifest, key, verify_file=False)["data"]
                if data["disposition"] == "added":
                    record = ocr_record(directory, key, manifest.checkpoints[key], manifest.source_sha256)
                    expected = "".join(block["text"] for block in record["blocks"])
            if normalized(generated.get_text()) != normalized(expected):
                raise PdfError("Searchable PDF failed text extraction validation.")
    if partial.stat().st_size > request["max_output_bytes"]:
        raise PdfError("Searchable PDF exceeds its output size limit.")
    if file_hash(source_path) != manifest.source_sha256:
        raise PdfError("Saved snapshot changed during PDF assembly.")
    digest = file_hash(partial)
    with partial.open("rb") as stream:
        os.fsync(stream.fileno())
    output = directory / "searchable.pdf"
    partial.replace(output)
    info = output.stat()
    validation = {"total_pages": manifest.total_pages, "validated_pages": manifest.total_pages,
                  "validation_dpi": 36, "added_pages": counts["added"], "native_pages": counts["native"],
                  "empty_ocr_pages": counts["empty"], "unprocessed_selected_pages": len(manifest.unprocessed),
                  "original_preserved": True}
    # Publishing is committed only after both the PDF and this marker are durable.
    atomic_json(directory / "complete.json", {"context": manifest.context(), "sha256": digest,
        "size": info.st_size, "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns,
        "validation": validation})
    return validation


def process_export(directory, request):
    if request["operation"] == "export_layer":
        return prepare_layer(directory, request)
    return assemble(directory, request)
