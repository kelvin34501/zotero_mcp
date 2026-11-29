"""Terminal PDF processing with the same durable workspace as the MCP service."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import tomllib

from .ocr_state import PdfError
from .pdf import PdfService


def bounded(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"Expected an integer from {low} to {high}.") from None
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"Expected an integer from {low} to {high}.")
        return number
    return parse


def parser():
    # Suppressed defaults let common options appear before or after the command.
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--config", type=Path, help="TOML configuration file (or ZOTERO_PDF_CONFIG).")
    common.add_argument("--workspace", "--work-dir", dest="workspace", type=Path,
                        help="Checkpoint workspace (or ZOTERO_PDF_WORKSPACE; default: ./tmp/pdf).")
    common.add_argument("--file-root", action="append", type=Path,
                        help="Allowed input directory; repeat for multiple roots.")
    common.add_argument("--ocr-workers", type=bounded(1, 16))
    common.add_argument("--ocr-memory-mib", type=bounded(256, 1048576))
    common.add_argument("--max-input-mib", type=bounded(1, 16384))
    common.add_argument("--json", action="store_true", help="Print one JSON result to stdout.")
    cli = argparse.ArgumentParser(prog="zotero-pdf", parents=[common], description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("inspect", "Inspect PDF geometry and structure."),
        ("extract", "Extract existing text from one page; no OCR."),
        ("repair", "Create and validate a repaired copy."),
        ("ocr", "OCR selected pages; wait and checkpoint results."),
        ("jobs", "List saved OCR and export jobs."),
        ("status", "Show a saved job's progress."),
        ("result", "Read OCR text and coordinates for one completed page."),
        ("resume", "Resume saved OCR or export work and wait."),
        ("export", "Create a validated searchable copy from saved OCR."),
    ):
        command = commands.add_parser(name, parents=[common], help=help_text, description=help_text)
        if name in ("inspect", "extract", "repair", "ocr"):
            command.add_argument("path", type=Path)
        elif name != "jobs":
            command.add_argument("job_id")
        if name in ("inspect", "extract", "result"):
            command.add_argument("--page", type=bounded(1, 10000), default=1)
        if name == "inspect":
            command.add_argument("--page-count", type=bounded(1, 100), default=10)
        if name == "extract":
            command.add_argument("--offset", type=bounded(0, 10000000), default=0)
            command.add_argument("--max-chars", type=bounded(1, 50000), default=20000)
        if name in ("jobs", "status", "result"):
            command.add_argument("--start", type=bounded(0, 10000000), default=0)
            command.add_argument("--limit", type=bounded(1, 100), default=25)
        if name in ("ocr", "resume"):
            command.add_argument("--pages", default="all" if name == "ocr" else None,
                                 help="1-based selection, e.g. 1,3-6 or all; OCR defaults to all.")
        if name == "ocr":
            command.add_argument("--backend", choices=("auto", "tesseract", "rapidocr"), default="auto",
                                 help="Prefer RapidOCR with ONNX Runtime by default, then try Tesseract.")
            command.add_argument("--languages", help="Select Tesseract languages (e.g. eng+deu) or auto for RapidOCR.")
            command.add_argument("--dpi", type=bounded(72, 400), default=300)
            command.add_argument("--force", action="store_true", help="OCR even pages with native text.")
        if name == "resume":
            command.add_argument("--retry-failed", action="store_true")
        if name == "export":
            command.add_argument("--allow-partial", action="store_true")
    return cli


def configuration(args):
    """Resolve flags > environment (paths only) > TOML > defaults."""
    config_path = getattr(args, "config", None) or os.environ.get("ZOTERO_PDF_CONFIG")
    config, base = {}, Path.cwd()
    if config_path:
        try:
            config_path = Path(config_path).expanduser().resolve()
            with config_path.open("rb") as stream:
                config = tomllib.load(stream)
            base = config_path.parent
        except (OSError, ValueError):
            raise PdfError("Cannot read TOML configuration; check the file and its syntax.") from None
    allowed = {"workspace", "file_roots", "ocr_workers", "ocr_memory_mib", "max_input_mib"}
    if config.keys() - allowed:
        raise PdfError("Unknown configuration setting; use workspace, file_roots, ocr_workers, ocr_memory_mib, max_input_mib.")
    if "workspace" in config and (not isinstance(config["workspace"], str) or not config["workspace"].strip()):
        raise PdfError("Configured workspace must be a nonempty path string.")
    roots = config.get("file_roots", [])
    if not isinstance(roots, list) or any(not isinstance(root, str) or not root.strip() for root in roots):
        raise PdfError("Configured file_roots must be an array of nonempty path strings.")
    limits = {"ocr_workers": (1, 16, 2), "ocr_memory_mib": (256, 1048576, 2048),
              "max_input_mib": (1, 16384, 128)}
    resolved = {}
    for key, (low, high, default) in limits.items():
        value = config.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise PdfError(f"Configured {key} must be an integer from {low} to {high}.")
        resolved[key] = getattr(args, key, value)

    def config_relative(value):
        path = Path(value).expanduser()
        return path if path.is_absolute() else base / path

    workspace = getattr(args, "workspace", None) or os.environ.get("ZOTERO_PDF_WORKSPACE")
    if workspace is None:
        workspace = config_relative(config["workspace"]) if "workspace" in config else Path.cwd() / "tmp" / "pdf"
    resolved["workspace"] = Path(workspace).expanduser().resolve()
    resolved["roots"] = ([root.expanduser().resolve() for root in args.file_root]
                         if hasattr(args, "file_root") else [config_relative(root).resolve() for root in roots])
    return resolved


async def wait_for_job(service, status):
    previous = None
    while True:
        progress = status["progress"]
        message = (f"{status['job_id']}: {status['state']} "
                   f"({progress.get('completed', 0)}/{progress['total']} pages complete)")
        if message != previous:
            print(message, file=sys.stderr, flush=True)
            previous = message
        if status["state"] not in ("queued", "running"):
            return status
        await asyncio.sleep(0.2)
        status = service.status(status["job_id"])


async def execute(args, config):
    workspace = config["workspace"]
    roots = config["roots"]
    if not hasattr(args, "path"):
        # Saved jobs use their own snapshots even if original roots no longer exist.
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        roots = [workspace]
    elif not roots:
        roots = [args.path.expanduser().resolve().parent]
    service = PdfService(roots, workspace, max_workers=config["ocr_workers"],
                         memory_mib=config["ocr_memory_mib"], max_input_mib=config["max_input_mib"])
    print(f"Workspace: {workspace}", file=sys.stderr, flush=True)
    try:
        command = args.command
        if command in ("inspect", "extract", "repair"):
            options = {}
            if command == "inspect":
                options = {"page": args.page, "page_count": args.page_count}
            elif command == "extract":
                options = {"page": args.page, "offset": args.offset, "max_chars": args.max_chars}
            return await service.run(str(args.path.expanduser()), command, **options)
        if command == "jobs":
            return service.list_jobs(args.start, args.limit)
        if command == "status":
            return service.status(args.job_id, args.start, args.limit)
        if command == "result":
            return service.result(args.job_id, args.page, args.start, args.limit)
        if command == "ocr":
            status = await service.start_ocr(str(args.path.expanduser()), pages=args.pages,
                backend=args.backend, languages=args.languages,
                dpi=args.dpi, force=args.force)
        elif command == "resume":
            status = await service.resume(args.job_id, pages=args.pages, retry_failed=args.retry_failed)
        else:
            status = await service.exports.start(args.job_id, allow_partial=args.allow_partial)
        return await wait_for_job(service, status)
    finally:
        await service.close()


def display(args, result):
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "extract":
        print(result["text"], end="" if result["text"].endswith("\n") else "\n")
        if result["next_offset"] is not None:
            print(f"More text: --offset {result['next_offset']}", file=sys.stderr)
    elif args.command == "result":
        print("\n".join(block["text"] for block in result["blocks"]))
        if result["next_start"] is not None:
            print(f"More blocks: --start {result['next_start']}", file=sys.stderr)
    elif args.command == "jobs":
        for job in result["jobs"]:
            print(f"{job['job_id']}\t{job['state']}")
        if not result["jobs"]:
            print("No saved jobs in this range.")
        if result["next_start"] is not None:
            print(f"More jobs: --start {result['next_start']}", file=sys.stderr)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def main(argv=None):
    args = parser().parse_args(argv)
    interrupted = None

    async def run(config):
        nonlocal interrupted
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()

        def terminate():
            nonlocal interrupted
            interrupted = signal.SIGTERM
            task.cancel()

        installed = False
        if os.name == "posix":
            loop.add_signal_handler(signal.SIGTERM, terminate)
            installed = True
        try:
            return await execute(args, config)
        finally:
            if installed:
                loop.remove_signal_handler(signal.SIGTERM)

    try:
        result = asyncio.run(run(configuration(args)))
        display(args, result)
        code = 0
        if args.command in ("ocr", "resume", "export") and result["state"] != "succeeded":
            code = 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("Interrupted. Completed checkpoints are retained; use jobs and resume with the same workspace.",
              file=sys.stderr)
        code = 143 if interrupted == signal.SIGTERM else 130
    except PdfError as error:
        print(f"zotero-pdf: {error}", file=sys.stderr)
        code = 1
    except (OSError, ValueError):
        print("zotero-pdf: Cannot access input/workspace; check paths, permissions and available storage.",
              file=sys.stderr)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
