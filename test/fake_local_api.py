"""Synthetic local Zotero protocol fixture. No live library or credentials."""

import json
from urllib.parse import parse_qs

import httpx


class FakeZotero:
    server_id = "synthetic-server"
    secret = "S" * 32
    upload_key = "U" * 32

    def __init__(self):
        self.requests = []
        self.objects = {"items": {}, "collections": {}}
        self.library_version = 10
        self.remember = True
        self.authorized = False
        self.pending = {}
        self.fulltext = {}
        self.fail_register_response = False

    def reply(self, data=None, status=200, headers=None):
        return httpx.Response(status, headers={"Content-Type": "application/json", "Zotero-API-Version": "3",
            "Zotero-Server-ID": self.server_id, "Last-Modified-Version": str(self.library_version), **(headers or {})},
            stream=httpx.ByteStream(b"" if data is None else json.dumps(data).encode()))

    def add(self, object_key="ABCD1234", item_type="journalArticle", **fields):
        self.objects["items"][object_key] = {"key": object_key, "version": self.library_version,
            "data": {"itemType": item_type, "title": "Synthetic title", "creators": [], "tags": [],
                     "collections": [], "relations": {}, **fields}}
        return self.objects["items"][object_key]

    async def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        assert request.url.host == "127.0.0.1"
        if path == "/api/":
            return httpx.Response(200, headers={"Zotero-API-Version": "3", "Zotero-Server-ID": self.server_id,
                "Content-Type": "text/plain"}, stream=httpx.ByteStream(b"Nothing to see here."))
        if request.headers.get("Zotero-Server-ID") != self.server_id and not path.startswith("/api/local/uploads/"):
            return self.reply({}, 412)
        if path == "/api/local/authorize":
            self.authorized = True
            return self.reply({"key": self.secret, "remember": self.remember})
        if request.method != "GET" and not path.startswith("/api/local/uploads/"):
            if not self.authorized or request.headers.get("Zotero-API-Key") != self.secret:
                return self.reply({}, 401)
            if not self.remember:
                self.authorized = False
        if path == "/api/itemTypeFields":
            names = ["title", "DOI", "ISBN", "date", "publicationTitle", "publisher", "volume", "issue", "pages",
                     "abstractNote", "extra", "url", "archive", "archiveID", "numPages", "bookTitle", "proceedingsTitle", "ISSN"]
            return self.reply([{"field": name} for name in names])
        if path == "/api/itemTypeCreatorTypes":
            return self.reply([{"creatorType": "author"}, {"creatorType": "editor"}])
        body = await request.aread()
        if path == "/api/users/0/fulltext":
            if request.headers.get("If-Unmodified-Since-Version") != str(self.library_version):
                return self.reply({}, 412)
            entry = json.loads(body)[0]
            self.fulltext[entry["key"]] = entry
            self.library_version += 1
            return self.reply({"successful": {"0": {"key": entry["key"]}}, "failed": {}, "unchanged": {}})
        if path.startswith("/api/local/uploads/"):
            if path.rsplit("/", 1)[1] != self.upload_key:
                return self.reply({}, 404)
            self.pending["body"] = body
            return self.reply(status=201)
        parts = path.split("/")
        kind = parts[4]
        objects = self.objects[kind]
        if len(parts) == 5:
            if request.method == "GET":
                return self.reply(list(objects.values())[:1])
            fields = json.loads(body)[0]
            object_key = fields.pop("key")
            fields.pop("version")
            if object_key in objects:
                return self.reply({"successful": {}, "failed": {"0": {"code": 412, "message": "PRIVATE"}}, "unchanged": {}})
            self.library_version += 1
            objects[object_key] = {"key": object_key, "version": self.library_version, "data": fields}
            return self.reply({"successful": {"0": objects[object_key]}, "failed": {}, "unchanged": {}})
        object_key = parts[5]
        if object_key not in objects:
            return self.reply({}, 404)
        current = objects[object_key]
        if len(parts) == 7:
            form = {name: vals[0] for name, vals in parse_qs(body.decode()).items()}
            old = current["data"].get("md5")
            if (request.headers.get("If-Match") and request.headers["If-Match"] != old or
                request.headers.get("If-None-Match") == "*" and old):
                return self.reply({}, 412)
            if "upload" not in form:
                self.pending = form
                return self.reply({"uploadKey": self.upload_key, "url": "https://evil.invalid/never-follow",
                                   "prefix": "", "suffix": "", "contentType": "application/pdf"})
            self.library_version += 1
            current["version"] = self.library_version
            current["data"].update(md5=self.pending["md5"], filename=self.pending["filename"])
            if self.fail_register_response:
                self.fail_register_response = False
                raise httpx.ReadError("Synthetic lost response with SECRET URL", request=request)
            return self.reply(status=204)
        if request.method == "GET":
            return self.reply(current)
        changes = json.loads(body)
        if changes.pop("version") != current["version"]:
            return self.reply({}, 412)
        self.library_version += 1
        current["version"] = self.library_version
        current["data"].update(changes)
        return self.reply(status=204)
