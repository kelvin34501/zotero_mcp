import asyncio
import json

import httpx
import pytest

import zotero_mcp.client as module
from zotero_mcp.client import MAX_RESPONSE_BYTES, ZoteroClient, ZoteroError


def reply(data, *, status=200, headers=None):
    return httpx.Response(status, headers={"Content-Type": "application/json", **(headers or {})},
                          stream=httpx.ByteStream(json.dumps(data).encode()))


def client_with(handler):
    return ZoteroClient(transport=httpx.MockTransport(handler))


async def test_search_encodes_input_and_preserves_child_matches():
    seen = []

    def handler(request):
        seen.append(request)
        return reply([{"key": "ABCD1234", "data": {"parentItem": "EFGH5678"}}],
                     headers={"Total-Results": "2", "Link": '<http://evil.invalid/>; rel="next"'})

    result = await client_with(handler).search("a&url=http://evil.invalid/#x", limit=1)
    assert result["items"][0]["data"]["parentItem"] == "EFGH5678"
    assert result["next_start"] == 1
    assert len(seen) == 1  # Never follows pagination links or prefetches.
    request = seen[0]
    assert request.method == "GET"
    assert request.url.host == "127.0.0.1"
    assert request.url.port == 23119
    assert request.url.path == "/api/users/0/items"
    assert request.url.params["q"] == "a&url=http://evil.invalid/#x"
    assert "url" not in request.url.params
    assert "authorization" not in request.headers
    assert request.headers["zotero-api-version"] == "3"


@pytest.mark.parametrize("key", ["../items", "ABCD1234/children", "abcd1234", "ABCD1234\n",
                                  "http://x", "%2e%2e%2f", "", "A" * 1000])
async def test_invalid_keys_do_not_reach_network(key):
    def fail(_):
        pytest.fail("Invalid key reached network")
    with pytest.raises(ValueError):
        await client_with(fail).item(key)


@pytest.mark.parametrize("path,params", [
    ("/keys/secret", {}), ("/items/ABCD1234/file", {}),
    ("/local/authorize", {}), ("http://evil.invalid", {}),
    ("/items", {"limit": 1, "start": 0, "style": "http://evil.invalid"}),
    ("/items", {}), ("/items", {"limit": 101, "start": 0}),
    ("/items", {"limit": True, "start": 0}),
    ("/items", {"limit": 1, "start": -1}),
    ("/items", {"limit": 1, "start": 0, "q": "x" * 501}),
])
async def test_adapter_enforces_allowlist_and_bounds(path, params):
    def fail(_):
        pytest.fail("Forbidden request reached network")
    with pytest.raises(ValueError):
        await client_with(fail)._get(path, params)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirects_are_rejected(status):
    seen = []
    def handler(request):
        seen.append(request)
        return reply({}, status=status, headers={"Location": "http://127.0.0.1:9999/private"})
    with pytest.raises(ZoteroError, match="redirect"):
        await client_with(handler).item("ABCD1234")
    assert len(seen) == 1


async def test_declared_size_and_compression_are_rejected():
    for headers in [{"Content-Length": str(MAX_RESPONSE_BYTES + 1)}, {"Content-Encoding": "gzip"}]:
        with pytest.raises(ZoteroError):
            await client_with(lambda _: reply({}, headers=headers)).item("ABCD1234")


async def test_stream_without_length_is_bounded_and_closed():
    class LargeStream(httpx.AsyncByteStream):
        chunks = 0
        closed = False
        async def __aiter__(self):
            for _ in range(100):
                self.chunks += 1
                yield b"x" * 65536
        async def aclose(self):
            self.closed = True
    stream = LargeStream()
    with pytest.raises(ZoteroError, match="2 MiB"):
        await client_with(lambda _: httpx.Response(200, headers={"Content-Type": "application/json"},
                                                   stream=stream)).item("ABCD1234")
    assert stream.chunks <= MAX_RESPONSE_BYTES // 65536 + 1
    assert stream.closed


async def test_total_timeout_and_cancellation(monkeypatch):
    monkeypatch.setattr(module, "REQUEST_TIMEOUT", 0.03)
    entered = asyncio.Event()
    closed = asyncio.Event()
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.sleep(10)
            yield b"{}"
        async def aclose(self):
            closed.set()
    client = client_with(lambda _: httpx.Response(200, headers={"Content-Type": "application/json"},
                                                  stream=SlowStream()))
    with pytest.raises(ZoteroError, match="timed out"):
        await client.item("ABCD1234")
    assert closed.is_set()
    entered.clear()
    closed.clear()
    monkeypatch.setattr(module, "REQUEST_TIMEOUT", 5)
    task = asyncio.create_task(client.item("ABCD1234"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


async def test_pagination_and_fulltext_slicing():
    result = await client_with(lambda _: reply([], headers={"Total-Results": "0"})).collections()
    assert result["next_start"] is None
    client = client_with(lambda _: reply({"content": "abcdefghij", "indexedPages": 1, "totalPages": 2}))
    result = await client.fulltext("ABCD1234", offset=2, max_chars=3)
    assert result["content"] == "cde"
    assert result["next_offset"] == 5
    assert result["total_pages"] == 2
    assert (await client.fulltext("ABCD1234", offset=10))["next_offset"] is None


async def test_errors_do_not_echo_upstream_body():
    with pytest.raises(ZoteroError) as error:
        await client_with(lambda _: reply({"secret": "SENSITIVE"}, status=500)).item("ABCD1234")
    assert "HTTP 500" in str(error.value)
    assert "SENSITIVE" not in str(error.value)


async def test_malformed_json_is_reported():
    with pytest.raises(ZoteroError, match="invalid JSON"):
        await client_with(lambda _: httpx.Response(200, headers={"Content-Type": "application/json"},
                                                   stream=httpx.ByteStream(b"not-json"))).item("ABCD1234")


async def test_environment_proxy_is_not_used(monkeypatch):
    # Observe the actual AsyncClient configuration; mocks alone bypass proxy selection.
    original = httpx.AsyncClient
    settings = []
    def spy(**kwargs):
        settings.append(kwargs)
        return original(**kwargs)
    monkeypatch.setenv("HTTP_PROXY", "http://untrusted.invalid:8080")
    monkeypatch.setattr(httpx, "AsyncClient", spy)
    await client_with(lambda _: reply({})).item("ABCD1234")
    assert settings[0]["trust_env"] is False
    assert settings[0]["follow_redirects"] is False
