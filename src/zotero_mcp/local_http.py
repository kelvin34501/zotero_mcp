"""Bounded local responses, including Zotero's close-delimited HTTP/1.0 JSON."""

import json
import socket


LOCAL_ORIGIN = ("http", "127.0.0.1", 23119)


class ResponseTooLarge(Exception):
    pass


class _JSONBoundary:
    """Find an object/array boundary in linear time, including split escapes.

    This is only a boundary detector. json.loads validates the entire buffer before
    any socket operation, and the caller validates the final body again after EOF.
    """
    def __init__(self):
        self.started = False
        self.depth = 0
        self.string = False
        self.escape = False
        self.finished = False

    def feed(self, chunk):
        for byte in chunk:
            if not self.started:
                if byte in b" \t\r\n":
                    continue
                self.started = True
                if byte not in b"{[":
                    self.finished = True
                    return False
            if self.string:
                if self.escape:
                    self.escape = False
                elif byte == 92:
                    self.escape = True
                elif byte == 34:
                    self.string = False
            elif byte == 34:
                self.string = True
            elif byte in b"{[":
                self.depth += 1
            elif byte in b"}]":
                self.depth -= 1
                if self.depth == 0:
                    self.finished = True
                    return True
        return False


def _completion_socket(response):
    url = response.request.url
    if ((url.scheme, url.host, url.port) != LOCAL_ORIGIN
        or response.extensions.get("http_version") != b"HTTP/1.0"
        or "content-length" in response.headers or "transfer-encoding" in response.headers
        or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
        or response.headers.get("content-encoding", "identity").lower() != "identity"):
        return None
    stream = response.extensions.get("network_stream")
    try:
        return stream.get_extra_info("socket") if stream else None
    except (AttributeError, NotImplementedError):
        return None


async def read_local_body(response, maximum):
    """Read through EOF; never infer success or retry a request from JSON alone.

    Only after a complete JSON object/array has arrived, finish the already-sent
    request stream. This avoids Zotero's close delay and keeps the request side open
    during authorization, upload, or an incomplete response.
    Framed responses and transports without a raw socket use ordinary HTTPX reads.
    """
    sock = _completion_socket(response)
    boundary = _JSONBoundary() if sock is not None else None
    body = bytearray()
    # A fixed chunk_size buffers small responses until EOF, hiding their boundary.
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > maximum:
            raise ResponseTooLarge
        body.extend(chunk)
        if boundary is not None and not boundary.finished and boundary.feed(chunk):
            try:
                json.loads(body)
            except (ValueError, RecursionError):
                continue
            try:
                sock.shutdown(socket.SHUT_WR)
            except (OSError, AttributeError, NotImplementedError):
                # An unsupported/already-closed socket needs no retry or fallback write.
                pass
    return body
