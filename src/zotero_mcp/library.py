"""Schema-aware item and collection editing through Zotero's local API."""

import re

from .client import KEY_PATTERN
from .local_api import ApiError, LocalAPI, batch_result, creation_key


def key(value):
    if not isinstance(value, str) or not re.fullmatch(KEY_PATTERN, value):
        raise ApiError("Invalid Zotero object key.")
    return value


def version(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ApiError("Expected version must be a nonnegative integer.")
    return value


def short_text(value, maximum=10000):
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise ApiError("Invalid or oversized text field.")


class LibraryService:
    def __init__(self, api: LocalAPI):
        self.api = api

    async def schema(self, item_type, server_id):
        if not isinstance(item_type, str) or not re.fullmatch(r"[a-zA-Z]{1,40}", item_type):
            raise ApiError("Invalid item type.")
        fields, _ = await self.api.request("GET", "/api/itemTypeFields", server_id=server_id,
                                         params={"itemType": item_type})
        creators, _ = await self.api.request("GET", "/api/itemTypeCreatorTypes", server_id=server_id,
                                           params={"itemType": item_type})
        if not isinstance(fields, list) or not isinstance(creators, list):
            raise ApiError("Zotero returned invalid schema information.")
        try:
            names = [entry["field"] for entry in fields]
            types = [entry["creatorType"] for entry in creators]
            if not all(isinstance(name, str) for name in names + types):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ApiError("Zotero returned invalid schema information.") from None
        return {"server_id": server_id, "item_type": item_type, "fields": names, "creator_types": types,
                "template": {"itemType": item_type, "tags": [], "collections": [], "relations": {}}}

    async def validate_item(self, item_type, fields, server_id, *, attachment=False):
        if not isinstance(fields, dict) or not fields:
            raise ApiError("Provide a nonempty field object.")
        schema = await self.schema(item_type, server_id)
        structural = {"creators", "tags", "collections", "parentItem", "note", "deleted", "relations"}
        if attachment:
            structural |= {"linkMode", "contentType", "filename"}
        if set(fields) - set(schema["fields"]) - structural:
            raise ApiError("A field is not editable for this item type; consult zotero_item_schema.")
        for name, value in fields.items():
            if name == "creators":
                if not isinstance(value, list) or len(value) > 200:
                    raise ApiError("Creators must be a list of at most 200 entries.")
                for creator in value:
                    if (not isinstance(creator, dict) or creator.get("creatorType") not in schema["creator_types"] or
                        set(creator) - {"creatorType", "name", "firstName", "lastName"} or
                        ("name" in creator and ("firstName" in creator or "lastName" in creator)) or
                        not (creator.get("name") or creator.get("lastName"))):
                        raise ApiError("Invalid creator fields or creator type.")
                    for text in creator.values():
                        short_text(text, 1000)
            elif name == "tags":
                if not isinstance(value, list) or len(value) > 100:
                    raise ApiError("Tags must be a list of at most 100 entries.")
                for tag in value:
                    if (not isinstance(tag, dict) or set(tag) - {"tag", "type"} or not tag.get("tag") or
                        type(tag.get("type", 0)) is not int or tag.get("type", 0) not in (0, 1)):
                        raise ApiError("Invalid tag.")
                    short_text(tag["tag"], 500)
            elif name == "collections":
                if (not isinstance(value, list) or len(value) > 100 or
                    not all(isinstance(entry, str) for entry in value) or len(set(value)) != len(value)):
                    raise ApiError("Collections must be a unique list of at most 100 keys.")
                for entry in value:
                    key(entry)
            elif name == "parentItem":
                if item_type not in ("note", "attachment"):
                    raise ApiError("Only notes and attachments can have a parent item.")
                if value is not False:
                    key(value)
            elif name == "deleted":
                if type(value) is not int or value not in (0, 1):
                    raise ApiError("deleted must be 0 or 1; use trash instead of permanent deletion.")
            elif name == "relations":
                if not isinstance(value, dict) or len(value) > 20:
                    raise ApiError("Invalid relations object.")
                for relation, targets in value.items():
                    short_text(relation, 200)
                    targets = [targets] if isinstance(targets, str) else targets
                    if not isinstance(targets, list) or len(targets) > 100:
                        raise ApiError("Invalid relation targets.")
                    for target in targets:
                        short_text(target, 2000)
            else:
                if name == "note" and item_type not in ("note", "attachment"):
                    raise ApiError("Note content belongs to a note or attachment item.")
                short_text(value, 200000 if name == "note" else 10000)
        return fields

    async def get(self, kind, object_key, server_id):
        if kind not in ("items", "collections"):
            raise ApiError("Invalid object kind.")
        data, headers = await self.api.request("GET", f"/api/users/0/{kind}/{key(object_key)}", server_id=server_id)
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict) or type(data.get("version")) is not int:
            raise ApiError("Zotero returned an invalid editable object.")
        return data

    async def checked(self, kind, object_key, server_id, expected_version):
        version(expected_version)
        data = await self.get(kind, object_key, server_id)
        if data["version"] != expected_version:
            raise ApiError("Object version changed; obtain fresh context before editing.", status=412)
        return data

    async def create(self, kind, fields, server_id, request_id, *, item_type=None, attachment=False):
        object_key, token = creation_key(server_id, request_id, kind)
        if kind == "items":
            await self.validate_item(item_type, fields, server_id, attachment=attachment)
            fields = {**fields, "itemType": item_type}
        elif kind == "collections":
            self.validate_collection(fields)
        else:
            raise ApiError("Invalid creation kind.")
        # Stable keys + version=0 prevent duplicate creation even after Zotero restarts.
        try:
            data, _ = await self.api.request("POST", f"/api/users/0/{kind}", server_id=server_id,
                data=[{**fields, "key": object_key, "version": 0}], headers={"Zotero-Write-Token": token}, authenticated=True)
        except ApiError as error:
            raise ApiError(f"{error} Creation key: {object_key}; retain the same request_id for recovery.",
                           status=error.status, uncertain=error.uncertain) from None
        return {"key": object_key, "server_id": server_id, "request_id": request_id, **batch_result(data)}

    async def update_item(self, object_key, changes, server_id, expected_version):
        current = await self.checked("items", object_key, server_id, expected_version)
        await self.validate_item(current["data"]["itemType"], changes, server_id)
        _, headers = await self.api.request("PATCH", f"/api/users/0/items/{key(object_key)}", server_id=server_id,
            data={**changes, "version": expected_version},
            headers={"If-Unmodified-Since-Version": str(expected_version)}, authenticated=True)
        return {"key": object_key, "server_id": server_id, "succeeded": True,
                "version": self.response_version(headers)}

    @staticmethod
    def response_version(headers):
        value = headers.get("last-modified-version", "")
        return int(value) if re.fullmatch(r"[0-9]{1,16}", value) else None

    @staticmethod
    def validate_collection(fields):
        if not isinstance(fields, dict) or not fields or set(fields) - {"name", "parentCollection"}:
            raise ApiError("Collection edits accept name and parentCollection only.")
        if "name" in fields:
            short_text(fields["name"], 1000)
            if not fields["name"].strip():
                raise ApiError("Collection name cannot be empty.")
        if fields.get("parentCollection", False) is not False:
            key(fields["parentCollection"])

    async def update_collection(self, object_key, changes, server_id, expected_version):
        self.validate_collection(changes)
        await self.checked("collections", object_key, server_id, expected_version)
        _, headers = await self.api.request("PATCH", f"/api/users/0/collections/{key(object_key)}", server_id=server_id,
            data={**changes, "version": expected_version}, authenticated=True,
            headers={"If-Unmodified-Since-Version": str(expected_version)})
        return {"key": object_key, "server_id": server_id, "succeeded": True,
                "version": self.response_version(headers)}

    async def membership(self, object_key, collection_key, add, server_id, expected_version):
        current = await self.checked("items", object_key, server_id, expected_version)
        await self.get("collections", collection_key, server_id)
        keys = list(current["data"].get("collections", []))
        if add and collection_key not in keys:
            keys.append(collection_key)
        if not add and collection_key in keys:
            keys.remove(collection_key)
        return await self.update_item(object_key, {"collections": keys}, server_id, expected_version)
