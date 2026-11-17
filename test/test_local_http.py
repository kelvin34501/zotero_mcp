"""Real sockets exercise delayed EOF, fragmented bodies and streamed requests."""

import asyncio
from contextlib import asynccontextmanager
import json

import httpx
import pytest

from zotero_mcp import client, local_api, local_http


@asynccontextmanager
async def endpoint(monkeypatch, handler):
    tasks = []

    async def connection(reader, writer):
        try:
            await handler(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    def connected(reader, writer):
        tasks.append(asyncio.create_task(connection(reader, writer)))

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(client, "ORIGIN", origin)
    monkeypatch.setattr(local_api, "ORIGIN", origin)
    monkeypatch.setattr(local_http, "LOCAL_ORIGIN", ("http", "127.0.0.1", port))
    try:
        yield origin
    finally:
        server.close()
        await server.wait_closed()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)


HEADERS = (b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n"
           b"Zotero-Server-ID: synthetic-server\r\n\r\n")


@pytest.mark.parametrize("adapter", ["read", "write"])
async def test_complete_json_releases_delayed_eof(monkeypatch, tmp_path, adapter):
    saw_eof = asyncio.Event()

    async def handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(HEADERS + b'{"key":"ABCD1234"}')
        await writer.drain()
        # A client that waits for server EOF instead will hit this deadline.
        assert await asyncio.wait_for(reader.read(), 1) == b""
        saw_eof.set()

    async with endpoint(monkeypatch, handler):
        if adapter == "read":
            result = await client.ZoteroClient().item("ABCD1234")
        else:
            api = local_api.LocalAPI(tmp_path / "credential")
            result, _ = await api.request("GET", "/api/users/0/items/ABCD1234", server_id="synthetic-server")
        assert result == {"key": "ABCD1234"}
        assert saw_eof.is_set()


async def test_slow_fragmented_response_not_half_closed_early(monkeypatch):
    expected = {"text": 'é \\" } [ ] ' * 16000, "nested": [{"a": [1, 2]}]}
    body = json.dumps(expected, ensure_ascii=False).encode()

    async def handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        eof = asyncio.create_task(reader.read())
        try:
            writer.write(HEADERS + body[:17])
            await writer.drain()
            # Keep the response incomplete long enough to detect an early FIN.
            await asyncio.sleep(0.65)
            assert not eof.done(), "request EOF arrived before the complete JSON body"
            for i in range(17, len(body), 8191):
                writer.write(body[i:i + 8191])
                await writer.drain()
                await asyncio.sleep(0)
            assert await asyncio.wait_for(eof, 1) == b""
        finally:
            eof.cancel()
            await asyncio.gather(eof, return_exceptions=True)

    async with endpoint(monkeypatch, handler):
        assert await client.ZoteroClient().item("ABCD1234") == expected


@pytest.mark.parametrize("adapter", ["read", "write"])
async def test_trailing_data_after_half_close_is_still_rejected(monkeypatch, tmp_path, adapter):
    async def handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(HEADERS + b'{"key":"ABCD1234"}')
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.write(b"invalid trailing data")
        await writer.drain()

    async with endpoint(monkeypatch, handler):
        with pytest.raises(client.ZoteroError, match="invalid JSON"):
            if adapter == "read":
                await client.ZoteroClient().item("ABCD1234")
            else:
                await local_api.LocalAPI(tmp_path / "credential").request(
                    "GET", "/api/users/0/items/ABCD1234", server_id="synthetic-server")


async def test_large_upload_is_fully_sent_before_completion_signal(monkeypatch, tmp_path):
    payload = bytes(range(256)) * 8192
    received = []

    async def handler(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        assert f"Content-Length: {len(payload)}".encode() in headers
        received.append(await reader.readexactly(len(payload)))
        # A slow server must be allowed to finish processing the complete upload.
        eof = asyncio.create_task(reader.read())
        try:
            await asyncio.sleep(0.1)
            assert not eof.done()
            writer.write(HEADERS + b'{"ok":true}')
            await writer.drain()
            assert await asyncio.wait_for(eof, 1) == b""
        finally:
            eof.cancel()
            await asyncio.gather(eof, return_exceptions=True)

    async def chunks():
        for i in range(0, len(payload), 65536):
            yield payload[i:i + 65536]
            await asyncio.sleep(0)

    async with endpoint(monkeypatch, handler):
        api = local_api.LocalAPI(tmp_path / "credential")
        result, _ = await api.request("POST", "/api/local/uploads/" + "U" * 32,
            content=chunks(), headers={"Content-Length": str(len(payload))})
        assert result == {"ok": True}
    assert received == [payload]


async def test_complete_json_does_not_bypass_eof_or_deadline(monkeypatch):
    release = asyncio.Event()
    async def handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(HEADERS + b"{}")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 1) == b""
        await release.wait()
    async with endpoint(monkeypatch, handler):
        monkeypatch.setattr(client, "REQUEST_TIMEOUT", 0.2)
        try:
            with pytest.raises(client.ZoteroError, match="timed out"):
                await client.ZoteroClient().item("ABCD1234")
        finally:
            release.set()


class ProbeSocket:
    def __init__(self):
        self.calls = 0

    def get_extra_info(self, _):
        return self

    def shutdown(self, _):
        self.calls += 1


@pytest.mark.parametrize("width", [1, 2, 7])
async def test_json_boundary_handles_split_escapes_and_utf8(width):
    sock = ProbeSocket()
    body = json.dumps({"text": 'é\\"}[]', "nested": [{"x": [1, 2]}]}, ensure_ascii=False).encode()
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(body), width):
                assert sock.calls == 0
                yield body[i:i + width]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, headers={"Content-Type": "application/json"},
        extensions={"http_version": b"HTTP/1.0", "network_stream": sock}, stream=Stream()))) as c:
        async with c.stream("GET", "http://127.0.0.1:23119/api/") as response:
            assert await local_http.read_local_body(response, 1000) == body
    assert sock.calls == 1


@pytest.mark.parametrize("change", ["length", "chunked", "http11", "https", "remote", "text", "compressed", "no_socket"])
async def test_optimization_is_limited_to_local_unframed_json(change):
    sock = ProbeSocket()
    headers = {"Content-Type": "application/json"}
    extensions = {"http_version": b"HTTP/1.0", "network_stream": sock}
    url = "http://127.0.0.1:23119/api/"
    if change == "length": headers["Content-Length"] = "2"
    if change == "chunked": headers["Transfer-Encoding"] = "chunked"
    if change == "http11": extensions["http_version"] = b"HTTP/1.1"
    if change == "https": url = "https://127.0.0.1:23119/api/"
    if change == "remote": url = "http://example.invalid:23119/api/"
    if change == "text": headers["Content-Type"] = "text/plain"
    if change == "compressed": headers["Content-Encoding"] = "gzip"
    if change == "no_socket": extensions.pop("network_stream")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, headers=headers, extensions=extensions, stream=httpx.ByteStream(b"{}")))) as c:
        async with c.stream("GET", url) as response:
            assert await local_http.read_local_body(response, 100) == b"{}"
    assert sock.calls == 0


@pytest.mark.parametrize("body", [b'{"unclosed":', b'{bad}', b'{}junk', b'"scalar"', b'[[[['])
async def test_invalid_or_incomplete_json_never_triggers_half_close(body):
    sock = ProbeSocket()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, headers={"Content-Type": "application/json"},
        extensions={"http_version": b"HTTP/1.0", "network_stream": sock},
        stream=httpx.ByteStream(body)))) as c:
        async with c.stream("GET", "http://127.0.0.1:23119/api/") as response:
            assert await local_http.read_local_body(response, 100) == body
    assert sock.calls == 0
