"""A bounded GET-only adapter. No endpoint accepts a caller-provided URL."""

import asyncio
import json
import logging
import re
from typing import Any, Literal

import httpx

ORIGIN = "http://127.0.0.1:23119"
PREFIX = "/api/users/0"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT = 15.0
KEY_PATTERN = r"[A-Z0-9]{8}"
_ITEM_ROUTE = re.compile(rf"/items/{KEY_PATTERN}(?:/children|/fulltext)?")
_COLLECTION_ROUTE = re.compile(rf"/collections/{KEY_PATTERN}/(?:items|collections)")
_LIST_PARAMS = {"limit", "start"}
_SEARCH_PARAMS = _LIST_PARAMS | {"q", "qmode"}


class ZoteroError(Exception):
    """A safe, user-facing error without upstream response bodies or secrets."""


class _NoProtocolTrace(logging.Filter):
    def filter(self, record):
        return False


def quiet_http_logs():
    """Protocol traces can contain cookies, upload tokens, or signed download URLs."""
    names = {"httpx", "httpcore"} | {name for name in logging.root.manager.loggerDict
                                    if name.startswith(("httpx.", "httpcore."))}
    for name in names:
        logger = logging.getLogger(name)
        logger.propagate = False
        if not any(isinstance(item, _NoProtocolTrace) for item in logger.filters):
            logger.addFilter(_NoProtocolTrace())
        if not logger.handlers:
            logger.addHandler(logging.NullHandler())


def object_key(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(KEY_PATTERN, value):
        raise ValueError("A Zotero key must contain exactly 8 uppercase letters or digits.")
    return value


def page_parameters(limit: int, start: int) -> dict[str, int]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100.")
    if type(start) is not int or not 0 <= start <= 1_000_000:
        raise ValueError("start must be an integer between 0 and 1000000.")
    return {"limit": limit, "start": start}


def _check_route(path: str, params: dict[str, Any]) -> None:
    """Enforce the endpoint/query allowlist even for internal callers."""
    if path == "/items" or (_COLLECTION_ROUTE.fullmatch(path) and path.endswith("/items")):
        allowed = _SEARCH_PARAMS
    elif path == "/collections" or _COLLECTION_ROUTE.fullmatch(path) or (
        _ITEM_ROUTE.fullmatch(path) and path.endswith("/children")
    ):
        allowed = _LIST_PARAMS
    elif _ITEM_ROUTE.fullmatch(path):
        allowed = set()
    else:
        raise ValueError("Endpoint is outside the read-only allowlist.")
    if set(params) - allowed:
        raise ValueError("Query parameter is outside the read-only allowlist.")
    if allowed:
        page_parameters(params.get("limit"), params.get("start"))
    if "q" in params and (not isinstance(params["q"], str) or len(params["q"]) > 500):
        raise ValueError("Search query must be at most 500 characters.")
    if "qmode" in params and params["qmode"] not in ("titleCreatorYear", "everything"):
        raise ValueError("Unsupported search mode.")


class ZoteroClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        # Transport injection is for tests, never an MCP argument or environment option.
        self._transport = transport
        self._slots = asyncio.Semaphore(4)

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> tuple[Any, int | None]:
        params = dict(params or {})
        _check_route(path, params)
        try:
            # Includes queueing, connection setup, body transfer, and cleanup.
            async with asyncio.timeout(REQUEST_TIMEOUT), self._slots:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(10.0, connect=3.0),
                    headers={"Zotero-API-Version": "3", "Accept": "application/json",
                             "Accept-Encoding": "identity"},
                ) as client:
                    async with client.stream("GET", ORIGIN + PREFIX + path, params=params) as response:
                        if 300 <= response.status_code < 400:
                            raise ZoteroError("Zotero returned a redirect; redirects are blocked.")
                        if response.status_code == 404:
                            raise ZoteroError("Item or collection not found, or attachment text is not indexed.")
                        if response.status_code != 200:
                            raise ZoteroError(f"Zotero returned HTTP {response.status_code}; no retry was made.")
                        if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                            raise ZoteroError("Zotero returned an unexpected content type.")
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise ZoteroError("Compressed responses are blocked to bound memory usage.")
                        length = response.headers.get("content-length")
                        if length is not None:
                            try:
                                size = int(length)
                            except ValueError:
                                raise ZoteroError("Zotero returned an invalid Content-Length.") from None
                            if size < 0 or size > MAX_RESPONSE_BYTES:
                                raise ZoteroError("Response exceeds the 2 MiB limit; request a smaller page.")
                        body = bytearray()
                        async for chunk in response.aiter_raw(chunk_size=65536):
                            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                                raise ZoteroError("Response exceeds the 2 MiB limit; request a smaller page.")
                            body.extend(chunk)
                        total_header = response.headers.get("total-results", "")
                        total = int(total_header) if re.fullmatch(r"[0-9]{1,12}", total_header) else None
            try:
                return json.loads(body), total
            except (ValueError, RecursionError):
                raise ZoteroError("Zotero returned invalid JSON.") from None
        except (TimeoutError, httpx.TimeoutException):
            raise ZoteroError("Zotero request timed out; check that Zotero is running.") from None
        except httpx.HTTPError:
            raise ZoteroError("Cannot read the local Zotero API at 127.0.0.1:23119; check that local API access is enabled.") from None

    async def _page(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        data, total = await self._get(path, params)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ZoteroError("Zotero returned an unexpected list response.")
        if len(data) > params["limit"]:
            raise ZoteroError("Zotero returned more items than requested.")
        next_start = params["start"] + len(data)
        more = bool(data) and (next_start < total if total is not None else len(data) == params["limit"])
        return {"items": data, "total_results": total, "start": params["start"],
                "returned": len(data), "next_start": next_start if more else None}

    async def search(self, query: str = "", *, mode: Literal["titleCreatorYear", "everything"] = "titleCreatorYear",
                     limit: int = 25, start: int = 0) -> dict[str, Any]:
        params = page_parameters(limit, start) | {"q": query, "qmode": mode}
        return await self._page("/items", params)

    async def item(self, key: str) -> dict[str, Any]:
        data, _ = await self._get(f"/items/{object_key(key)}")
        if not isinstance(data, dict):
            raise ZoteroError("Zotero returned an unexpected item response.")
        return data

    async def collections(self, parent_key: str | None = None, *, limit: int = 25, start: int = 0) -> dict[str, Any]:
        path = f"/collections/{object_key(parent_key)}/collections" if parent_key is not None else "/collections"
        return await self._page(path, page_parameters(limit, start))

    async def collection_items(self, key: str, *, limit: int = 25, start: int = 0) -> dict[str, Any]:
        return await self._page(f"/collections/{object_key(key)}/items", page_parameters(limit, start))

    async def children(self, key: str, *, limit: int = 25, start: int = 0) -> dict[str, Any]:
        return await self._page(f"/items/{object_key(key)}/children", page_parameters(limit, start))

    async def fulltext(self, key: str, *, offset: int = 0, max_chars: int = 20000) -> dict[str, Any]:
        if type(offset) is not int or not 0 <= offset <= MAX_RESPONSE_BYTES:
            raise ValueError("offset must be an integer between 0 and 2097152.")
        if type(max_chars) is not int or not 1 <= max_chars <= 50000:
            raise ValueError("max_chars must be an integer between 1 and 50000.")
        data, _ = await self._get(f"/items/{object_key(key)}/fulltext")
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise ZoteroError("Zotero did not return indexed attachment text.")
        content = data["content"]
        end = min(offset + max_chars, len(content))
        return {"attachment_key": key, "content": content[offset:end], "offset": offset,
                "total_characters": len(content), "next_offset": end if end < len(content) else None,
                "indexed_pages": data.get("indexedPages"), "total_pages": data.get("totalPages")}
