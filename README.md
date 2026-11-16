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
  src/zotero_mcp/server.py  # Six Zotero tools, seven optional PDF tools, stdio entry point
  src/zotero_mcp/pdf.py     # Configured file roots and worker lifecycle
  src/zotero_mcp/pdf_worker.py # Isolated PDF processing and OCR engines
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
| `pdf_ocr_result` | Paginated text blocks, bounding boxes, and confidence for a processed page |

PDF page numbers start at **1**. For OCR, omit `languages` to use `eng` with
Tesseract or `auto` with RapidOCR. Tesseract also accepts combinations such as
`eng+deu`; RapidOCR uses the languages supported by its installed default models.
RapidOCR may download public models on first use, caching them under the work
directory's `model/`. It does not upload document pages. Models are separate from
Python dependency lockfiles; record their versions/hashes for reproducible evaluations.

OCR produces a private JSON artifact containing text and coordinates. It currently
**does not embed a searchable PDF text layer, update Zotero's index, or replace an
attachment**. Native text is reused unless `force=true`; pages containing both
native text and scanned text may need `force=true`. Bounding boxes use unrotated
PDF coordinates in points, with a top-left origin. Confidence is engine-specific
and is null for native text; scores are not calibrated across engines. Reading
order follows the selected engine and may be imperfect for columns or tables.

Inputs are copied before processing. Repair always writes a separate file, reopens
it, checks the page count, and compares all rendered pages at 36 DPI. This detects
coarse visual changes, not every possible loss of PDF metadata, forms, signatures,
or annotation semantics. Missing content cannot be reconstructed. Password-protected
PDFs are rejected in this first implementation.

Limits: 128 MiB input, 10,000 total pages, 100 pages for repair, 10 pages per OCR
job, 25 megapixels per rendered page, and 8 MiB result JSON. OCR accepts 72–400 DPI.
One worker runs at a time, with at most eight pending/active operations. Ordinary
PDF operations time out after 90 seconds including queueing (60 seconds in the worker);
OCR has a ten-minute worker deadline and Tesseract a two-minute per-page deadline.
On POSIX, worker cancellation also terminates descendant processes, and generated
files are limited to 256 MiB each. These limits are not an OS security sandbox or
a hard RAM quota. Workers retain the server user's filesystem/network permissions.

The work directory is private (0700), and snapshots/results are 0600. Artifacts
remain for review; remove unused job directories when no jobs are running. Job IDs
are scoped to one server session; shutdown cancels outstanding OCR. A session retains
at most 100 OCR job records, while result content stays on disk.

To exercise installed engines on a generated English scan:

```bash
.venv/bin/python script/benchmark_ocr.py
```

Use `--backend tesseract` or `--backend rapidocr` to test one engine. For a real
comparison, supply `--manifest tmp/corpus.json`, a JSON list of objects containing
a PDF `path` (relative to the working directory or absolute), a 1-based `page`, and the expected `text`. The report gives
whitespace-normalized character error rates and elapsed times, without printing
paper text. On POSIX it also reports peak resident memory separately for the worker
and its children (these are not a combined simultaneous peak). Initial timings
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

Unit/protocol tests use synthetic PDFs and mocked OCR results; they do not require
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
