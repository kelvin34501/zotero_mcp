"""Engine/model identities used to refuse incompatible OCR resumes."""

from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from .ocr_state import FileLock, PdfError, file_hash, pymupdf_identity


def rapid_engine(model_directory: Path):
    try:
        from rapidocr import RapidOCR
        import onnxruntime  # noqa: F401 — load the native binding in the worker
    except ImportError:
        raise PdfError("RapidOCR is unavailable. Install the ocr extra.") from None
    return RapidOCR(params={"Global.model_root_dir": str(model_directory),
                            "EngineConfig.onnxruntime.intra_op_num_threads": 1,
                            "EngineConfig.onnxruntime.inter_op_num_threads": 1})


def engine_identity(backend: str, languages: str, model_root: Path, *, prepare: bool = False,
                    check_rapidocr: bool = False) -> dict:
    result: dict = {"packages": pymupdf_identity(), "models": {}}
    if backend == "native":
        return result
    if backend == "rapidocr":
        for name in ("rapidocr", "onnxruntime", "numpy"):
            try:
                result["packages"][name] = version(name)
            except PackageNotFoundError:
                result["packages"][name] = None
        if result["packages"]["onnxruntime"] is None:
            # System-packaged bindings can lack Python distribution metadata.
            try:
                import onnxruntime
            except ImportError:
                raise PdfError("Install the ocr extra or a system ONNX Runtime binding for RapidOCR.") from None
            result["packages"]["onnxruntime"] = onnxruntime.__version__
    if backend == "tesseract":
        executable = shutil.which("tesseract")
        result["executable_sha256"] = file_hash(Path(executable)) if executable else None
        if executable:
            info = subprocess.run([executable, "--version"], capture_output=True, timeout=15)
            result["version"] = info.stdout.decode(errors="replace").splitlines()[0][:200]
            listed = subprocess.run([executable, "--list-langs"], capture_output=True, timeout=15)
            match = re.search(r'"([^"\n]+)"', listed.stdout.decode(errors="replace"))
            directory = os.environ.get("TESSDATA_PREFIX") or (match[1] if match else None)
            for language in languages.split("+"):
                path = Path(directory) / f"{language}.traineddata" if directory else None
                result["models"][language] = file_hash(path) if path and path.is_file() else None
        return result
    if prepare:
        if result["packages"]["rapidocr"] is None:
            raise PdfError("RapidOCR is unavailable; install the ocr extra.")
        model_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only one process may populate this cache. Inference occurs after releasing the lock.
        deadline = time.monotonic() + 60
        while True:
            try:
                lock = FileLock(model_root / ".download.lock")
                break
            except PdfError:
                if time.monotonic() >= deadline:
                    raise PdfError("Model preparation is busy; retry after the other job finishes.") from None
                time.sleep(0.1)
        try:
            import rapidocr
            import yaml
            from rapidocr.utils.download_models import download_models

            package = Path(rapidocr.__file__).parent
            # Some wheels ship the default models. Seed the private cache before
            # RapidOCR checks their hashes and retrieves any missing files.
            with tempfile.TemporaryDirectory(dir=model_root) as staging:
                for model in (package / "models").glob("*.onnx"):
                    destination = model_root / model.name
                    if not destination.exists():
                        staged = Path(staging) / model.name
                        shutil.copyfile(model, staged)
                        staged.replace(destination)
            config = yaml.safe_load((package / "config.yaml").read_text())
            config["Global"]["model_root_dir"] = str(model_root)
            path = model_root / "download.yaml"
            path.write_text(yaml.safe_dump(config))
            download_models(path)
        finally:
            lock.close()
        if check_rapidocr:
            import numpy as np

            # RapidOCR loads sessions lazily. Exercise detection separately
            # so a blank probe also reaches classification and recognition.
            engine = rapid_engine(model_root)
            probe = np.full((32, 96, 3), 255, dtype=np.uint8)
            engine(probe, use_det=True, use_cls=False, use_rec=False)
            engine(probe, use_det=False, use_cls=True, use_rec=True)
    if model_root.is_dir():
        for path in sorted(model_root.iterdir()):
            if path.suffix in (".onnx", ".txt") and path.is_file():
                result["models"][path.name] = file_hash(path)
    return result
