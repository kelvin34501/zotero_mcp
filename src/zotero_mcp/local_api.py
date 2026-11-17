"""Bounded, instance-bound local API writes with explicit authorization."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode

import httpx

from .client import ORIGIN, KEY_PATTERN, ZoteroError, quiet_http_logs
from .ocr_state import atomic_json
from .local_http import ResponseTooLarge, read_local_body

SERVER_PATTERN = r"[A-Za-z0-9_-]{1,128}"
MAX_JSON = 2 * 1024**2


class ApiError(ZoteroError):
    def __init__(self, message, *, status=None, uncertain=False):
        super().__init__(message)
        self.status, self.uncertain = status, uncertain


class CredentialStore:
    """Read only on explicit auth/write operations; never expose values through tools."""
    def __init__(self, directory: Path):
        self.directory = directory.absolute()
        if self.directory.name != "credential" or self.directory.is_symlink():
            raise ValueError("Credentials must use a credential directory, not a symlink.")

    def _path(self, name):
        if not re.fullmatch(r"[a-z0-9_-]{1,100}", name):
            raise ApiError("Invalid credential record.")
        if self.directory.is_symlink():
            raise ApiError("Credential directory cannot be a symlink.")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        return self.directory / (name + ".json")

    def read(self, name):
        path = self._path(name)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise OSError
                os.fchmod(stream.fileno(), 0o600)
                body = stream.read(65537)
            value = json.loads(body) if len(body) <= 65536 else None
            if not isinstance(value, dict):
                raise ValueError
            return value
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise ApiError("Cannot read credential record; check local permissions and integrity.") from None

    def write(self, name, value):
        try:
            atomic_json(self._path(name), value)
        except OSError:
            raise ApiError("Cannot persist credentials; check credential directory permissions.") from None

    def remove(self, name):
        try:
            self._path(name).unlink(missing_ok=True)
        except OSError:
            raise ApiError("Cannot remove local credential record.") from None


def check_server(server_id):
    if not isinstance(server_id, str) or not re.fullmatch(SERVER_PATTERN, server_id):
        raise ApiError("Invalid Zotero server ID; obtain a fresh write context.")


def check_route(method, path, params):
    item = rf"/api/users/0/items/{KEY_PATTERN}"
    collection = rf"/api/users/0/collections/{KEY_PATTERN}"
    allowed = False
    if method == "GET":
        allowed = path in ("/api/", "/api/itemTypes") and not params
        allowed |= path in ("/api/itemTypeFields", "/api/itemTypeCreatorTypes") and set(params) == {"itemType"}
        allowed |= bool(re.fullmatch(item + "|" + collection, path)) and not params
        allowed |= path == "/api/users/0/items" and params == {"limit": 1, "start": 0}
    elif method == "POST":
        allowed = (path in ("/api/local/authorize", "/api/users/0/items", "/api/users/0/collections",
                            "/api/users/0/fulltext") or bool(re.fullmatch(item + "/file", path)) or
                   bool(re.fullmatch(r"/api/local/uploads/[A-Za-z0-9]{32}", path))) and not params
    elif method == "PATCH":
        allowed = bool(re.fullmatch(item + "|" + collection, path)) and not params
    if not allowed:
        raise ApiError("Request is outside the local API allowlist.")


class LocalAPI:
    def __init__(self, credentials: Path, *, transport=None):
        quiet_http_logs()
        self.credentials = CredentialStore(credentials)
        self.transport = transport
        self._auth = None
        self._auth_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(4)

    async def request(self, method, path, *, server_id=None, params=None, data=None,
                      form=None, headers=None, content=None, timeout=30, authenticated=False):
        params = params or {}
        check_route(method, path, params)
        if server_id is not None:
            check_server(server_id)
        if method != "GET" and not path.startswith("/api/local/uploads/") and server_id is None:
            raise ApiError("Writes require an expected Zotero server ID.")
        outgoing = {"Zotero-API-Version": "3", "Accept": "application/json", "Accept-Encoding": "identity"}
        if server_id:
            outgoing["Zotero-Server-ID"] = server_id
        outgoing.update(headers or {})
        if data is not None:
            try:
                content = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            except (ValueError, TypeError, RecursionError):
                raise ApiError("Invalid JSON request.") from None
            maximum = 10 * 1024**2 if path.endswith("/fulltext") else 1024**2
            if len(content) > maximum:
                raise ApiError("Write payload exceeds the bounded request size.")
            outgoing["Content-Type"] = "application/json"
        if form is not None:
            content = urlencode(form).encode()
            outgoing["Content-Type"] = "application/x-www-form-urlencoded"
        if authenticated:
            async with self._auth_lock:
                entry = self._auth or self.credentials.read("local-api")
                if not entry or entry.get("server_id") != server_id:
                    raise ApiError("Write authorization required; call zotero_authorize_write for this server.", status=401)
                key = entry.get("key")
                if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9]{32}", key):
                    raise ApiError("Invalid saved authorization; authorize again.", status=401)
                outgoing["Zotero-API-Key"] = key
                if not entry.get("remember"):
                    self._auth = None  # Consumed conservatively, including uncertain network outcomes.
        try:
            async with asyncio.timeout(timeout), self._slots:
                async with httpx.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(timeout, connect=5)) as client:
                    async with client.stream(method, ORIGIN + path, params=params, headers=outgoing,
                                             content=content) as response:
                        status = response.status_code
                        if authenticated and status == 401:
                            async with self._auth_lock:
                                if self._auth and self._auth.get("key") == outgoing["Zotero-API-Key"]:
                                    self._auth = None
                                saved = self.credentials.read("local-api")
                                if saved and saved.get("key") == outgoing["Zotero-API-Key"]:
                                    self.credentials.remove("local-api")
                        if status not in (200, 201, 204):
                            messages = {401: "Authorization expired or consumed; authorize explicitly again.",
                                403: "Zotero denied authorization or this operation.",
                                404: "Zotero object or endpoint was not found.",
                                409: "Zotero library is locked; no automatic retry was made.",
                                412: "Zotero server, object version, or file hash changed; refresh before retrying.",
                                429: "Zotero rate limit reached; wait before explicitly retrying."}
                            message = messages.get(status, f"Zotero returned HTTP {status}; no automatic retry was made.")
                            raise ApiError(message, status=status, uncertain=method != "GET" and status >= 500)
                        if server_id and response.headers.get("Zotero-Server-ID") != server_id:
                            raise ApiError("Zotero server identity changed or is missing; refresh the write context.",
                                           status=412, uncertain=method != "GET")
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise ApiError("Compressed API responses are not accepted.", uncertain=method != "GET")
                        result_headers = dict(response.headers)
                        if path == "/api/":
                            # Discovery uses headers only; close this GET without draining its text body.
                            return None, result_headers
                        try:
                            body = await read_local_body(response, MAX_JSON)
                        except ResponseTooLarge:
                            raise ApiError("Zotero response exceeds the 2 MiB limit.", uncertain=method != "GET") from None
                        if not body:
                            return None, result_headers
                        if response.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                            raise ApiError("Unexpected Zotero response type.", uncertain=method != "GET")
                        try:
                            return json.loads(body), result_headers
                        except (ValueError, RecursionError):
                            raise ApiError("Zotero returned invalid JSON.", uncertain=method != "GET") from None
        except (httpx.HTTPError, TimeoutError):
            raise ApiError("Zotero request failed or timed out. A write may have succeeded; inspect state before retrying.",
                           uncertain=method != "GET") from None

    async def context(self, *, kind=None, key=None):
        _, headers = await self.request("GET", "/api/")
        server_id = headers.get("zotero-server-id")
        check_server(server_id)
        if headers.get("zotero-api-version") != "3":
            raise ApiError("This server does not report Zotero local API version 3.")
        _, headers = await self.request("GET", "/api/users/0/items", server_id=server_id,
                                        params={"limit": 1, "start": 0})
        library_version = headers.get("last-modified-version", "")
        if not re.fullmatch(r"[0-9]{1,16}", library_version):
            raise ApiError("Zotero did not report a usable library version.")
        result = {"server_id": server_id, "library_version": int(library_version)}
        if kind is not None:
            if kind not in ("items", "collections") or not re.fullmatch(KEY_PATTERN, key or ""):
                raise ApiError("Invalid object selection.")
            result["object"], _ = await self.request("GET", f"/api/users/0/{kind}/{key}", server_id=server_id)
        return result

    async def authorize(self, server_id):
        # Only this explicit tool triggers a Zotero dialog; writes never prompt automatically.
        data, _ = await self.request("POST", "/api/local/authorize", server_id=server_id,
                                      data={"appName": "zotero_mcp"}, timeout=120)
        if (not isinstance(data, dict) or not isinstance(data.get("key"), str) or
            not re.fullmatch(r"[A-Za-z0-9]{32}", data["key"]) or
            type(data.get("remember")) is not bool):
            raise ApiError("Zotero returned an invalid authorization response.")
        entry = {"server_id": server_id, "key": data["key"], "remember": data["remember"]}
        async with self._auth_lock:
            self.credentials.remove("local-api")
            self._auth = entry
            if entry["remember"]:
                self.credentials.write("local-api", entry)
        return {"authorized": True, "server_id": server_id, "remembered": entry["remember"],
                "single_use": not entry["remember"]}


def creation_key(server_id, request_id, kind):
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError("request_id must be 8–64 letters, digits, underscores or hyphens; reuse it only for the same creation.")
    digest = hashlib.sha256(f"{server_id}:{kind}:{request_id}".encode()).digest()
    # Zotero object keys exclude 0, 1 and O; ordinary hex/base32 can emit invalid keys.
    alphabet = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"
    number, letters = int.from_bytes(digest, "big"), []
    for _ in range(8):
        number, index = divmod(number, len(alphabet))
        letters.append(alphabet[index])
    return "".join(letters), digest.hex()[:32]


def batch_result(data):
    if not isinstance(data, dict):
        raise ApiError("Unexpected Zotero write result; inspect the object before retrying.", uncertain=True)
    failed = data.get("failed", {})
    success = data.get("successful", data.get("success", {}))
    unchanged = data.get("unchanged", {})
    if any(not isinstance(value, dict) or len(value) > 50 for value in (success, unchanged, failed)):
        raise ApiError("Unexpected Zotero batch result; inspect state before retrying.", uncertain=True)
    # Never return server error bodies, which may contain credentials or private request values.
    return {"succeeded": not bool(failed) and bool(success or unchanged),
            "successful": success, "unchanged": unchanged,
            "failed": {str(index): {"code": value.get("code") if isinstance(value, dict) and type(value.get("code")) is int else None}
                       for index, value in failed.items()}}
