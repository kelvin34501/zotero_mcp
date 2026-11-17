# zotero_mcp

A small Python MCP server for the **personal library** exposed by the local Zotero API.
It uses the official MCP Python SDK and a bounded HTTP adapter. The server runs over
stdio. Zotero access remains read-only at `http://127.0.0.1:23119/api/users/0`.
Optional PDF tools use PyMuPDF directly, with Tesseract or RapidOCR for local OCR.
There is no Pyzotero dependency.

Keep Zotero running with local API access enabled. No API key or database mount is needed.

## Files

```text
./
  src/zotero_mcp/client.py  # Fixed destination, endpoint allowlist, bounded GET requests
  src/zotero_mcp/server.py  # Six Zotero tools, ten optional PDF tools, stdio entry point
  src/zotero_mcp/pdf.py     # Configured file roots and worker lifecycle
  src/zotero_mcp/pdf_worker.py # Isolated PDF processing and OCR engines
  src/zotero_mcp/pdf_export.py # Persistent searchable PDF export jobs
  src/zotero_mcp/pdf_export_worker.py # Invisible text layers and validated assembly
  src/zotero_mcp/ocr_state.py # Durable manifests, page checkpoints, interprocess locks
  src/zotero_mcp/ocr_schedule.py # Memory admission and process-tree monitoring
  src/zotero_mcp/ocr_engine.py # Engine and model fingerprints for resume compatibility
  test/                   # Adapter security tests and real stdio handshake
  script/smoke.py          # Explicit live, read-only library check
  script/audit_dependencies.py
  uv.lock                 # Authoritative dependency resolution and artifact hashes
  requirements.txt        # Generated runtime export for pip users
  requirements_dev.txt    # Generated runtime + all extras + development export
  requirements_pdf.txt    # Generated runtime + PDF export for pip users
  requirements_ocr.txt    # Generated runtime + PDF + RapidOCR export for pip users
  pyproject.toml
  AGENTS.md               # Local agent instructions; ignored by Git
  credential/             # Sensitive local credentials; ignored by Git
  tmp/                    # Local implementation plan and working files; ignored by Git
  .venv/                  # Local Python environment; not source-controlled
```

## Install and run

Run the commands below from the repository root. The installed server executable is:

```text
.venv/bin/zotero_mcp
```

It waits for MCP messages on stdin; it is not an interactive shell command.
The previous `local-zotero-mcp` executable remains as a compatibility alias.
Both pip and uv are supported. To install with pip on Python 3.13:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.txt
.venv/bin/python -m pip install --no-deps -e .
```

Alternatively, install [uv](https://docs.astral.sh/uv/getting-started/installation/)
version **0.13.8** (enforced for uv commands by `pyproject.toml`) and run:

```bash
uv sync --locked --no-dev --python 3.13
```

`uv.lock` is the source of truth for exact runtime and development dependency
versions and hashes. `pyproject.toml` declares compatible version ranges; ordinary
syncs preserve the locked versions. The lock covers Python 3.11+ and platform
markers; only Python 3.13 on Linux x86_64 has been tested here. Setuptools is pinned
separately in `[build-system]` because build dependencies are outside this lock.

`requirements.txt` contains core runtime dependencies; `requirements_dev.txt` contains
runtime, all optional extras, and test dependencies. The requirements files are standard pip exports generated
from the same resolution. Using pip does not require installing uv.

The SHA-256 hashes are enforced by pip: any `--hash` entry enables hash checking
for the entire requirements file. The explicit `--require-hashes` flag documents
that intent. Multiple hashes permit the wheels and source archives available for
different platforms and Python versions. See
[pip hash-checking mode](https://pip.pypa.io/en/stable/topics/secure-installs/).

In this workspace, the bootstrapped uv executable is `tmp/uv-tool/bin/uv`.
If uv is not on your PATH, prepend `$PWD/tmp/uv-tool/bin` to PATH before running
the commands below. Use `UV_CACHE_DIR="$PWD/tmp/uv-cache"` for a local cache.

Set the MCP client's working directory to the repository root and launch the executable shown above with **stdio**, no
arguments, and no Zotero credentials. This project has not changed any client configuration.

## Optional local PDF tools

Install PDF support with `uv sync --locked --extra pdf`, or with pip:

```bash
.venv/bin/python -m pip install --require-hashes -r requirements_pdf.txt
.venv/bin/python -m pip install --no-deps -e .
```

For RapidOCR, use `uv sync --locked --extra ocr` or install `requirements_ocr.txt`
instead. The `ocr` extra includes PDF support and ONNX Runtime. Tesseract is a
separate system executable, not a pip package: for example, on Debian/Ubuntu,
install `tesseract-ocr` and the required `tesseract-ocr-LANGUAGE` packages. Its
executable must be on the server's PATH; `TESSDATA_PREFIX` can select a custom model
directory. No OCRmyPDF or Pyzotero package is required.

Enable file access explicitly in your MCP launch arguments:

```bash
.venv/bin/zotero_mcp --file-root tmp/papers --work-dir tmp/pdf
```

Repeat `--file-root` for additional directories. Choose narrow directories containing
documents; avoid granting access to credentials or an entire home directory.
Paths passed to tools must resolve inside a configured root or the work directory.
The default work directory is `./tmp/pdf` relative to the server's working directory.
Without `--file-root`, only the original six Zotero read tools are exposed.
Create the input directory and place the PDFs there before starting the server.

| Optional tool | Purpose |
| --- | --- |
| `pdf_inspect` | Page count, geometry, rotation, and whether MuPDF recovered structural damage |
| `pdf_extract_text` | Existing text from one page, with character pagination; never runs OCR |
| `pdf_repair` | Rewrite to a new PDF and validate page count and rendered appearance |
| `pdf_start_ocr` | Start a job using `tesseract` or `rapidocr` |
| `pdf_job_status` | Job state, summary, and output artifact path |
| `pdf_cancel_job` | Cancel a queued/running job and terminate its worker |
| `pdf_ocr_result` | Paginated text blocks, bounding boxes, and confidence for any completed page |
| `pdf_list_jobs` | Discover saved jobs and progress after reconnecting |
| `pdf_resume_job` | Resume unfinished pages or explicitly retry failed pages |
| `pdf_export_searchable` | Create a validated searchable PDF copy from saved OCR checkpoints |

PDF page numbers start at **1**. For OCR, omit `languages` to use `eng` with
Tesseract or `auto` with RapidOCR. Tesseract also accepts combinations such as
`eng+deu`; RapidOCR uses the languages supported by its installed default models.
RapidOCR may download public models on first use, caching them under the work
directory's `model/`. It does not upload document pages. Model downloads are serialized
across processes. Job manifests record engine/package versions and model hashes;
resuming with different engines or models is refused. Model files are separate from
Python dependency lockfiles. Keep the model cache for resumption.

OCR produces private JSON checkpoints containing text and coordinates. Use the separate
`pdf_export_searchable` tool to embed saved results in a new PDF. These tools **do not
update Zotero's index or replace an attachment**. Native text is reused unless `force=true`; pages containing both
native text and scanned text may need `force=true`. Bounding boxes use unrotated
PDF coordinates in points, with a top-left origin. Confidence is engine-specific
and is null for native text; scores are not calibrated across engines. Reading
order follows the selected engine and may be imperfect for columns or tables.

Inputs are copied before processing. Repair always writes a separate file, reopens
it, checks the page count, and compares all rendered pages at 36 DPI. This detects
coarse visual changes, not every possible loss of PDF metadata, forms, signatures,
or annotation semantics. Missing content cannot be reconstructed. Password-protected
PDFs are rejected in this first implementation.

### Page selection and resumption

The following are MCP tool arguments (not shell commands):

```json
{"path": "tmp/papers/book.pdf", "pages": "1,3-6,12", "backend": "tesseract", "languages": "eng"}
```

Pass these to `pdf_start_ocr`. Use `pages: "all"` for the whole book. Selections are
validated, deduplicated, and sorted. The existing `page`/`page_count` arguments still
select a contiguous range, clipped at the last page; omit all selectors to process
page 1. Do not combine `pages` with `page` or `page_count`.

Each job has one immutable input snapshot, a versioned `manifest.json`, and one
checksummed result file per completed page. Page results are committed atomically,
then reflected in the manifest. `pdf_ocr_result` can read completed pages while the
rest of the book is still running. `pdf_job_status` includes completed, pending,
running, failed, and interrupted counts plus paginated page states. Follow its
`next_start` to see the rest of the page list. Completion order may differ from
document order; result retrieval preserves page numbers.

`pdf_cancel_job` stops unfinished work while keeping completed checkpoints. After
restarting the MCP server with the **same work directory**, use `pdf_list_jobs` to
find the ID, then `pdf_resume_job` with `{"job_id": "job-..."}`. Resumption is explicit;
server startup never automatically launches saved jobs. A page interrupted during
recognition restarts from its beginning; completed pages are not OCRed again.

To resume only a subset, pass `{"job_id": "job-...", "pages": "3-6"}`. The subset
must belong to the original selection. Failed pages need `retry_failed: true`;
each page has at most three scheduling attempts, including interrupted attempts.
`partial` means some pages completed and others failed. A subset resume can leave
the job `interrupted` with remaining pages pending. A fully completed job returns
its existing result when resumed.

Resumption uses the saved snapshot even if the original file changes or disappears.
It validates snapshot and checkpoint hashes and rejects corrupted/missing data or
changed OCR settings, engine versions, or model hashes. Settings changes require a
new job. A checkpoint committed just before a crash is recovered even if the manifest
had not yet recorded its completion. Incomplete attempt files are never accepted
as checkpoints. Old session-only jobs from the initial implementation have no
manifest and cannot be resumed.

### Parallelism and large books

Configure resource limits in the MCP server launch arguments, for example:

```bash
.venv/bin/zotero_mcp --file-root tmp/papers --work-dir tmp/pdf \
  --ocr-workers 2 --ocr-memory-mib 2048 --max-input-mib 1024
```

`--ocr-workers` defaults to 2 and accepts 1–16. The global scheduler shares a
memory admission budget across jobs; it does not create an independent worker
pool per book. `--ocr-memory-mib` defaults to 2048. Estimates include model state,
PDF parsing, rendered pixels, temporary image/tensor buffers, and observed worker
memory. The first page for an engine runs alone to establish observed demand;
additional workers run only when the budget and available-memory headroom permit.
Unknown available memory falls back to one worker. Linux cgroup v2 ancestor limits
and the conventional cgroup v1 memory mount are considered where readable.

Workers process one page at a time from the shared on-disk snapshot. Only page IDs
are queued; rasters and a book's complete OCR text are never accumulated in the
coordinator. This implementation starts a fresh process for each page to release
native allocations reliably; model files are cached, but model objects are loaded
again per process. Native ONNX/OpenMP/BLAS thread counts are capped at one to avoid
multiplying page parallelism by engine parallelism.

The coordinator samples worker process-tree RSS every 100 ms and terminates a worker
that exceeds its reservation. Observed peaks raise estimates for later pages. New
dispatch waits when memory headroom is low; an idle scheduler reports a resource
failure after 60 seconds without sufficient headroom. Requested DPI is never silently
reduced. Memory admission and sampled monitoring are **not hard OS memory quotas**:
brief spikes between samples are possible, and shared pages may be counted more
than once. Use an OS/container memory limit if strict enforcement is required.

Limits: 128 MiB input by default (configurable with `--max-input-mib`), 10,000 total
pages, 100 pages for repair, 25 megapixels per rendered page, and 8 MiB result JSON
per page. OCR accepts 72–400 DPI; whole-book jobs have no ten-page limit. Snapshot
creation checks free disk space. At most eight operations/jobs are admitted at a
time. Ordinary PDF operations time out after 90 seconds including queueing (60
seconds in the worker); OCR initialization and each page have separate ten-minute
worker deadlines, with a two-minute Tesseract per-page deadline. The book as a
whole has no ten-minute cutoff.

On POSIX, cancellation terminates worker process groups, and a worker watchdog
terminates its group if the MCP parent crashes. Generated worker files are limited
to 256 MiB each, with the searchable export assembly exception below.
Workers retain the server user's filesystem/network permissions;
this is not an OS security sandbox.

The work directory is private (0700), and snapshots/results are 0600. Completed
results remain on disk across sessions. Intermediate page images are removed after
each normal attempt; crashed attempts may leave files that can be cleaned up later.
Interprocess locks prevent duplicate resumption; only one executing server may own
a work directory at a time (other instances can read job status). Shut down the owner
before handing the directory to another server. Retain the work directory to retain
resumability; deleting a job directory deletes its checkpoints and snapshot.

### Searchable PDF copies

Call `pdf_export_searchable` with a saved OCR job ID:

```json
{"job_id": "job-..."}
```

The response contains an `export-...` job ID. Use `pdf_job_status`, `pdf_cancel_job`,
`pdf_resume_job`, and `pdf_list_jobs` with that ID. When status is `succeeded`,
`result.output_path` identifies the validated new PDF. The original file and Zotero
attachment are preserved. Export needs the `pdf` extra only: it uses the captured
text and coordinates, without OCR engines, model downloads, or recognition work.

By default, every page in the OCR job's selection must be completed. Set
`allow_partial: true` to capture only its currently completed pages. Unprocessed
selected pages are reported in the paginated status and completion counts; finishing
OCR later does not change an existing export. Every source page remains in the PDF,
including pages outside the OCR selection. Existing text pages are preserved, even
when recognition used `force=true`; replacing a broken existing layer or adding
scanned text to a mixed native/scanned page is not implemented. Empty OCR pages are
reported separately and receive no text layer.

Export keeps its own snapshot and a frozen copy of each selected OCR checkpoint.
It prepares small invisible text-only PDFs per page, checkpoints their checksums,
then merges them into the source document. Page preparation shares the global worker
and memory limits with OCR. Final assembly uses one worker and reads layers one at
a time; it does not rasterize the book into memory. Memory admission includes the
input and layer sizes, and sampled RSS monitoring remains in effect.

Cancellation/restart retains completed layers. Resume with just
`{"job_id": "export-..."}`; `pages` and `retry_failed` apply only to OCR jobs.
**An interrupted final merge restarts from the beginning using the prepared layers.**
It does not rerun OCR or regenerate completed layers. A separate atomic completion
marker prevents partial files from being published. Resume checks snapshot/layer
hashes and the PDF renderer version; a changed renderer requires a new export.
Completed exports verify the output hash on resume. Keep the export directory to
retain this ability; its original OCR job and model cache are no longer required.

Unicode text uses PyMuPDF's bundled fonts and fallback support. Crop offsets and
page rotation are handled when fitting text to saved OCR boxes. Unsupported text
or a layout that fails extraction validation causes a reported failure. Selection
positions approximate OCR bounding boxes; reading order and recognition accuracy
remain those of the OCR engine. This is not tagged PDF or PDF/A generation.
See [PyMuPDF TextWriter](https://pymupdf.readthedocs.io/en/latest/textwriter.html)
for font and text-rendering behavior.

Before publishing, export reopens the PDF and checks every page's count, geometry,
whitespace-normalized extracted text, and rendered appearance at 36 DPI. This detects
coarse visual changes, not every document feature or signature change; rewriting a
digitally signed PDF does not preserve signature validity. Tests cover bookmarks,
links, annotations, and form fields, but do not establish support for every PDF feature.

Each layer has the ordinary OCR worker deadline. Assembly gets at least that deadline
(normally ten minutes), extended by two seconds per document page up to one hour.
Its output ceiling is the larger of 256 MiB or twice the combined input/layer size
plus 64 MiB, capped at 32 GiB; POSIX also enforces this as a file-size limit. Available
disk space is checked before snapshotting and assembly. A memory, disk, or timeout
failure leaves checkpoints available for an explicit resume.

To exercise installed engines on a generated English scan:

```bash
.venv/bin/python script/benchmark_ocr.py
```

Use `--backend tesseract` or `--backend rapidocr` to test one engine. For a real
comparison, supply `--manifest tmp/corpus.json`, a JSON list of objects containing
a PDF `path` (relative to the working directory or absolute), a 1-based `page`, and the expected `text`. The report gives
whitespace-normalized character error rates and elapsed times, without printing
paper text. On POSIX it also reports peak resident memory separately for the worker
and its children, plus sampled process-tree RSS (these are different measurements).
Initial timings
include process startup and model downloads. The small
synthetic example is a smoke test, not evidence of quality on a research corpus.

## Tools

| Tool | Purpose |
| --- | --- |
| `zotero_search_items` | Search titles/creators/year, or indexed text with `mode="everything"`; an empty query browses |
| `zotero_get_item` | Read complete item metadata, note HTML, or annotation fields |
| `zotero_list_collections` | List collections or the direct children of a collection |
| `zotero_list_collection_items` | List items in a collection |
| `zotero_get_children` | Read an item's notes/attachments, or an attachment's annotations |
| `zotero_get_fulltext` | Read a character slice of an attachment's Zotero-indexed text |

List tools default to 25 results and allow at most 100. Supply `next_start` as the next
call's `start`. Search results preserve matching child items; `data.parentItem` links
them to their parent. Full text requires an **attachment key**, not its parent key.
Use `next_offset` as the next full-text call's `offset`. Text offsets count Unicode
characters, not bytes. Zotero's indexing may be partial; returned page counts help
identify that. Missing indexing is reported as an error, not an empty successful read.

## Security boundaries

- The adapter only sends GET requests to a fixed numeric loopback address and an
  explicit allowlist of personal-library endpoints. Keys and query parameters are validated.
- Zotero tools cannot supply URLs, paths, HTTP methods, credentials, or headers.
  Redirects and remote pagination links are never followed.
- HTTP proxy environment variables are ignored for Zotero requests. No `.env` or saved Zotero credentials are loaded.
- Each request has a 15-second overall deadline, a 10-second socket timeout and a
  3-second connect timeout. Up to four requests can run concurrently.
- Upstream JSON is limited to 2 MiB, including bodies without a Content-Length.
  Compressed responses are rejected. Full-text output is capped at 50,000 characters
  per call; pagination does not bypass the upstream 2 MiB limit.
- There are no Zotero write tools, authorization requests, cloud embedding calls,
  or automatic schema refreshes. Optional PDF tools access configured file roots
  and create local working artifacts; they do not modify library items or source files.
- Titles, notes and full text remain untrusted content. MCP tool annotations and
  instructions are hints, not protection against all prompt injection. Content returned
  to an AI client can be sent to that client's model provider.
- This is an application-level restriction, **not an OS sandbox**. The Python process
  retains its user's filesystem and network permissions. Compromised dependencies could
  bypass these checks.

## Verification and maintenance

Development uses the `dev` branch. Keep credentials only in `./credential/`,
with directory permissions `0700` and credential file permissions `0600`.
The current read-only implementation neither requires nor loads credentials.
Keep the implementation plan and temporary artifacts in `./tmp/`.
Both directories are ignored by Git; do not force-add their contents. Root
directories use singular names: `credential/`, `script/`, and `test/`.

With pip, after installing the project as above:

```bash
.venv/bin/python -m pip install --require-hashes -r requirements_dev.txt
.venv/bin/python -m pytest -q
.venv/bin/python script/smoke.py
.venv/bin/python script/audit_dependencies.py
```

Or with uv:

```bash
uv sync --locked --all-extras --python 3.13
uv run --locked --all-extras pytest -q
uv run --locked python script/smoke.py
uv run --locked python script/audit_dependencies.py
```

Unit/protocol tests cover synthetic PDFs, checkpoint recovery, concurrent resume,
memory admission, searchable export, and mocked OCR results; they do not require
model downloads, Tesseract, or a running Zotero. PDF tests are skipped if the PDF
extra is absent; install all development requirements to run the complete suite.
The explicit smoke script performs
bounded read-only requests and reports counts, not paper contents. Its full-text check
is skipped if the bounded sample contains no indexed attachment.

The dependency audit sends only public package names and versions to OSV. A clean
result means no published matching advisories were found; it does not establish safety.
The audit reads all registry packages in `uv.lock`, including development and
platform-specific dependencies; it excludes the local project. It does not audit
the separately installed uv executable or isolated build dependencies.

To update to the latest stable versions allowed by the declared compatibility
ranges, resolve once and regenerate all exports from that same lock:

```bash
uv lock --upgrade
uv export --locked --no-dev --no-emit-project --output-file requirements.txt
uv export --locked --all-extras --no-emit-project --output-file requirements_dev.txt
uv export --locked --no-dev --extra pdf --no-emit-project --output-file requirements_pdf.txt
uv export --locked --no-dev --extra ocr --no-emit-project --output-file requirements_ocr.txt
uv sync --locked --all-extras
uv run --locked --all-extras pytest -q
uv run --locked python script/audit_dependencies.py
```

Review the lockfile changes and any compatibility constraints before committing.
For a targeted upgrade, use `uv lock --upgrade-package PACKAGE`. Major upgrades
outside the declared ranges require deliberately changing `pyproject.toml` first.
Use `uv lock --check` to detect an out-of-date lock without changing it. Never
hand-edit `uv.lock` or the generated requirements exports. See
[uv locking and syncing](https://docs.astral.sh/uv/concepts/projects/sync/).

Reference documentation: [MCP Python SDK](https://py.sdk.modelcontextprotocol.io/)
and [Zotero API reads](https://www.zotero.org/support/dev/web_api/v3/basics).
