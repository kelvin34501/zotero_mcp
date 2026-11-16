# zotero_mcp

A small Python MCP server for the **personal library** exposed by the local Zotero API.
It uses the official MCP Python SDK and a bounded HTTP adapter. The server runs over
stdio and reads only `http://127.0.0.1:23119/api/users/0`.

Keep Zotero running with local API access enabled. No API key or database mount is needed.

## Files

```text
./
  src/zotero_mcp/client.py  # Fixed destination, endpoint allowlist, bounded GET requests
  src/zotero_mcp/server.py  # Six MCP tools and stdio entry point
  test/                   # Adapter security tests and real stdio handshake
  script/smoke.py          # Explicit live, read-only library check
  script/audit_dependencies.py
  uv.lock                 # Authoritative dependency resolution and artifact hashes
  requirements.txt        # Generated runtime export for pip users
  requirements_dev.txt    # Generated runtime + development export for pip users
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

`requirements.txt` contains runtime dependencies; `requirements_dev.txt` contains
runtime and test dependencies. Both are standard pip requirements files generated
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
- Tools cannot supply URLs, arbitrary paths, HTTP methods, credentials, or headers.
  Redirects and remote pagination links are never followed.
- HTTP proxy environment variables are ignored for Zotero requests. No `.env` or saved Zotero credentials are loaded.
- Each request has a 15-second overall deadline, a 10-second socket timeout and a
  3-second connect timeout. Up to four requests can run concurrently.
- Upstream JSON is limited to 2 MiB, including bodies without a Content-Length.
  Compressed responses are rejected. Full-text output is capped at 50,000 characters
  per call; pagination does not bypass the upstream 2 MiB limit.
- There are no write tools, authorization requests, file access tools, PDF parsers,
  cloud embedding calls or automatic schema refreshes in the application.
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
uv sync --locked --python 3.13
uv run --locked pytest -q
uv run --locked python script/smoke.py
uv run --locked python script/audit_dependencies.py
```

Unit/protocol tests do not require a running Zotero. The explicit smoke script performs
bounded read-only requests and reports counts, not paper contents. Its full-text check
is skipped if the bounded sample contains no indexed attachment.

The dependency audit sends only public package names and versions to OSV. A clean
result means no published matching advisories were found; it does not establish safety.
The audit reads all registry packages in `uv.lock`, including development and
platform-specific dependencies; it excludes the local project. It does not audit
the separately installed uv executable or isolated build dependencies.

To update to the latest stable versions allowed by the declared compatibility
ranges, resolve once and regenerate both exports from that same lock:

```bash
uv lock --upgrade
uv export --locked --no-dev --no-emit-project --output-file requirements.txt
uv export --locked --no-emit-project --output-file requirements_dev.txt
uv sync --locked
uv run --locked pytest -q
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
