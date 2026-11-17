"""Bounded public HTTPS access. Resolve and pin a public address for each hop."""

import asyncio
import ipaddress
import socket
import time

import httpx

from .client import ZoteroError, quiet_http_logs


class PublicTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.inner = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request):
        hostname = request.url.host
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(row[4][0] for row in addresses))
            if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
                raise ZoteroError("Download/metadata destination is not a public Internet address.")
        except (OSError, ValueError):
            raise ZoteroError("Cannot resolve the public destination.") from None
        # The connection uses the vetted IP, while TLS validates the original hostname.
        pinned = httpx.Request(request.method, request.url.copy_with(host=ips[0]),
            headers=request.headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": hostname})
        return await self.inner.handle_async_request(pinned)

    async def aclose(self):
        await self.inner.aclose()


def public_url(value):
    try:
        url = httpx.URL(value)
        if (len(value) > 4096 or url.scheme != "https" or not url.host or url.port not in (None, 443) or
            url.username or url.password or url.fragment or any(ord(c) < 32 for c in value)):
            raise ValueError
        try:
            ip = ipaddress.ip_address(url.host)
        except ValueError:
            if url.host.lower() in ("localhost",) or url.host.lower().endswith((".localhost", ".local", ".internal")):
                raise ValueError
        else:
            if not ip.is_global:
                raise ValueError
        return url
    except (ValueError, httpx.InvalidURL):
        raise ZoteroError("Use a public HTTPS URL on port 443, without credentials or a fragment.") from None


class PublicHTTP:
    def __init__(self, *, transport=None):
        quiet_http_logs()
        self.transport = transport
        self._slots = asyncio.Semaphore(3)
        self._lock = asyncio.Lock()
        self._last = {}

    async def fetch(self, url, *, limit=2 * 1024**2, destination=None, timeout=45):
        current = public_url(url)
        try:
            async with asyncio.timeout(timeout), self._slots:
                async with httpx.AsyncClient(transport=self.transport or PublicTransport(), trust_env=False,
                    follow_redirects=False, timeout=httpx.Timeout(20, connect=5),
                    headers={"Accept-Encoding": "identity", "User-Agent": "zotero_mcp/0.1 (metadata and PDF retrieval)"}) as client:
                    for hop in range(6):
                        # Polite per-provider pacing, shared across all lookup calls.
                        delay = 3.1 if current.host == "export.arxiv.org" else 1.1
                        async with self._lock:
                            if len(self._last) >= 1024 and current.host not in self._last:
                                self._last.pop(min(self._last, key=self._last.get))
                            wait = self._last.get(current.host, 0) + delay - time.monotonic()
                            if wait > 0:
                                await asyncio.sleep(wait)
                            self._last[current.host] = time.monotonic()
                        async with client.stream("GET", current) as response:
                            if response.status_code in (301, 302, 303, 307, 308):
                                location = response.headers.get("location")
                                if not location or hop == 5:
                                    raise ZoteroError("Too many or invalid public redirects.")
                                current = public_url(str(current.join(location)))
                                client.cookies.clear()
                                continue
                            if response.status_code != 200:
                                raise ZoteroError(f"Public service returned HTTP {response.status_code}; no automatic retry was made.")
                            if response.headers.get("content-encoding", "identity").lower() != "identity":
                                raise ZoteroError("Compressed transfer was rejected to bound resource use.")
                            length = response.headers.get("content-length")
                            if length and (not length.isdigit() or int(length) > limit):
                                raise ZoteroError("Public response exceeds the configured size limit.")
                            body, received = bytearray(), 0
                            async for chunk in response.aiter_raw(chunk_size=65536):
                                received += len(chunk)
                                if received > limit:
                                    raise ZoteroError("Public response exceeds the configured size limit.")
                                if destination:
                                    destination.write(chunk)
                                else:
                                    body.extend(chunk)
                            if length and int(length) != received:
                                raise ZoteroError("Public transfer ended before the declared length.")
                            return bytes(body), {"host": current.host, "bytes": received,
                                "content_type": response.headers.get("content-type", "").split(";", 1)[0]}
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, OSError):
            raise ZoteroError("Public request failed or timed out; no URL or server response was logged.") from None
