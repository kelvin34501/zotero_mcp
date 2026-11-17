import json
import asyncio
import logging
import stat

import httpx
import pytest

from zotero_mcp.local_api import ApiError, LocalAPI, creation_key
from zotero_mcp.library import LibraryService
from fake_local_api import FakeZotero


def test_creation_keys_use_zotero_alphabet_and_stable_partition():
    keys = [creation_key("server-one", f"request-{i:04d}", "items")[0] for i in range(100)]
    assert all(len(key) == 8 and not set(key) & {"0", "1", "O"} for key in keys)
    assert len(set(keys)) == 100
    assert creation_key("server-one", "request-0000", "items")[0] == keys[0]
    assert creation_key("server-two", "request-0000", "items")[0] != keys[0]


@pytest.fixture
def setup(tmp_path):
    fake = FakeZotero()
    fake.add()
    api = LocalAPI(tmp_path / "credential", transport=httpx.MockTransport(fake))
    return fake, api, LibraryService(api)


async def test_discovery_does_not_read_or_create_credentials(setup):
    fake, api, _ = setup
    context = await api.context(kind="items", key="ABCD1234")
    assert context["server_id"] == fake.server_id
    assert context["object"]["version"] == 10
    assert context["library_version"] == 10
    assert not api.credentials.directory.exists()
    assert all("Zotero-API-Key" not in request.headers for request in fake.requests)


async def test_remembered_authorization_private_storage_and_restart(setup):
    fake, api, library = setup
    result = await api.authorize(fake.server_id)
    assert fake.secret not in json.dumps(result)
    directory = api.credentials.directory
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "local-api.json").stat().st_mode) == 0o600
    restarted = LibraryService(LocalAPI(directory, transport=httpx.MockTransport(fake)))
    result = await restarted.update_item("ABCD1234", {"title": "Updated"}, fake.server_id, 10)
    assert result["version"] == 11
    assert fake.objects["items"]["ABCD1234"]["data"]["title"] == "Updated"
    assert "Zotero-API-Key" not in fake.requests[-2].headers
    assert fake.requests[-1].headers["Zotero-API-Key"] == fake.secret


async def test_single_use_never_persisted_and_no_automatic_prompt(setup):
    fake, api, library = setup
    fake.remember = False
    await api.authorize(fake.server_id)
    assert not (api.credentials.directory / "local-api.json").exists()
    await library.update_item("ABCD1234", {"title": "Changed"}, fake.server_id, 10)
    with pytest.raises(ApiError, match="authorization required"):
        await library.update_item("ABCD1234", {"title": "Again"}, fake.server_id, 11)
    assert len([r for r in fake.requests if r.url.path == "/api/local/authorize"]) == 1


async def test_instance_version_and_schema_conflicts_never_write(setup):
    fake, api, library = setup
    await api.authorize(fake.server_id)
    for server_id, version, fields in [("another-server", 10, {"title": "x"}),
        (fake.server_id, 9, {"title": "x"}), (fake.server_id, 10, {"md5": "x"}),
        (fake.server_id, 10, {"creators": [{"creatorType": "unknown", "name": "x"}]})]:
        before = len([r for r in fake.requests if r.method == "PATCH"])
        with pytest.raises(ApiError):
            await library.update_item("ABCD1234", fields, server_id, version)
        assert before == len([r for r in fake.requests if r.method == "PATCH"])


async def test_version_change_between_read_and_patch_is_rejected(setup):
    fake, api, library = setup
    await api.authorize(fake.server_id)
    original = fake.__call__
    async def changed(request):
        if request.method == "PATCH":
            fake.objects["items"]["ABCD1234"]["version"] += 1
        return await original(request)
    api.transport = httpx.MockTransport(changed)
    with pytest.raises(ApiError) as error:
        await library.update_item("ABCD1234", {"title": "stale"}, fake.server_id, 10)
    assert error.value.status == 412
    assert fake.objects["items"]["ABCD1234"]["data"]["title"] == "Synthetic title"


async def test_creation_stable_key_and_per_object_failure(setup):
    fake, api, library = setup
    await api.authorize(fake.server_id)
    fields = {"note": "<p>Synthetic note</p>", "parentItem": "ABCD1234", "tags": [{"tag": "new"}]}
    created = await library.create("items", fields, fake.server_id, "request-1234", item_type="note")
    assert created["succeeded"]
    again = await library.create("items", fields, fake.server_id, "request-1234", item_type="note")
    assert not again["succeeded"]
    assert again["key"] == created["key"]
    assert again["failed"]["0"]["code"] == 412
    assert "PRIVATE" not in json.dumps(again)
    assert len(fake.objects["items"]) == 2


async def test_collection_membership_and_trash_preserve_other_fields(setup):
    fake, api, library = setup
    await api.authorize(fake.server_id)
    created = await library.create("collections", {"name": "Research", "parentCollection": False}, fake.server_id, "collection-1234")
    collection = created["key"]
    await library.update_collection(collection, {"name": "Renamed"}, fake.server_id, 11)
    result = await library.membership("ABCD1234", collection, True, fake.server_id, 10)
    assert result["version"] == 13
    await library.update_item("ABCD1234", {"deleted": 1}, fake.server_id, 13)
    item = fake.objects["items"]["ABCD1234"]["data"]
    assert item["title"] == "Synthetic title"
    assert item["collections"] == [collection]
    assert item["deleted"] == 1
    await library.update_item("ABCD1234", {"deleted": 0}, fake.server_id, 14)
    assert item["deleted"] == 0


async def test_membership_uses_three_requests_and_retains_atomic_precondition(setup):
    fake, api, library = setup
    fake.objects["collections"]["COLL1234"] = {"version": 10, "data": {"name": "Synthetic"}}
    fake.objects["items"]["ABCD1234"]["data"]["collections"] = ["KEEP1234"]
    await api.authorize(fake.server_id)
    fake.requests.clear()
    await library.membership("ABCD1234", "COLL1234", True, fake.server_id, 10)
    assert [(r.method, r.url.path) for r in fake.requests] == [
        ("GET", "/api/users/0/items/ABCD1234"),
        ("GET", "/api/users/0/collections/COLL1234"),
        ("PATCH", "/api/users/0/items/ABCD1234")]
    assert fake.requests[-1].headers["If-Unmodified-Since-Version"] == "10"
    assert fake.objects["items"]["ABCD1234"]["data"]["collections"] == ["KEEP1234", "COLL1234"]


async def test_membership_race_after_collection_read_does_not_overwrite(setup):
    fake, api, library = setup
    fake.objects["collections"]["COLL1234"] = {"version": 10, "data": {"name": "Synthetic"}}
    await api.authorize(fake.server_id)
    async def racing(request):
        response = await fake(request)
        if request.url.path == "/api/users/0/collections/COLL1234":
            fake.objects["items"]["ABCD1234"]["version"] += 1
            fake.objects["items"]["ABCD1234"]["data"]["collections"] = ["RACE1234"]
        return response
    api.transport = httpx.MockTransport(racing)
    with pytest.raises(ApiError) as error:
        await library.membership("ABCD1234", "COLL1234", True, fake.server_id, 10)
    assert error.value.status == 412
    assert fake.objects["items"]["ABCD1234"]["data"]["collections"] == ["RACE1234"]


@pytest.mark.parametrize("collections", [["DUPL1234", "DUPL1234"], ["bad"], "COLL1234", [{}]])
async def test_collection_only_updates_validate_without_schema_requests(setup, collections):
    fake, _, library = setup
    with pytest.raises(ApiError):
        await library.update_item("ABCD1234", {"collections": collections}, fake.server_id, 10)
    assert len(fake.requests) == 1 and fake.requests[0].method == "GET"


async def test_schema_cache_is_shared_bounded_and_returns_independent_values(setup, monkeypatch):
    from zotero_mcp import library as module
    fake, _, library = setup
    results = await asyncio.gather(*(library.schema("book", fake.server_id) for _ in range(5)))
    assert len(fake.requests) == 2
    results[0]["fields"].append("privateMutation")
    results[0]["template"]["tags"].append({"tag": "mutation"})
    assert "privateMutation" not in (await library.schema("book", fake.server_id))["fields"]
    assert results[1]["template"]["tags"] == []
    monkeypatch.setattr(module, "SCHEMA_CACHE_SIZE", 2)
    await library.schema("note", fake.server_id)
    fake.server_id = "another-synthetic-server"
    await library.schema("book", fake.server_id)
    assert len(fake.requests) == 6 and len(library._schemas) == 2
    fake.server_id = "synthetic-server"
    await library.schema("book", fake.server_id)
    assert len(fake.requests) == 8  # The oldest server/type entry was evicted.


async def test_expired_or_failed_schemas_are_refetched(setup, monkeypatch):
    from zotero_mcp import library as module
    fake, api, library = setup
    monkeypatch.setattr(module, "SCHEMA_TTL", 0)
    await library.schema("book", fake.server_id)
    await library.schema("book", fake.server_id)
    assert len(fake.requests) == 4
    api.transport = httpx.MockTransport(lambda _: fake.reply({"invalid": True}))
    with pytest.raises(ApiError, match="schema"):
        await library.schema("note", fake.server_id)
    api.transport = httpx.MockTransport(fake)
    assert (await library.schema("note", fake.server_id))["fields"]


@pytest.mark.parametrize("status", [401, 403, 412, 429, 500, 302])
async def test_errors_never_echo_body_or_prompt_repeatedly(tmp_path, status):
    def handler(_):
        return httpx.Response(status, text="PRIVATE SECRET key=http://secret.invalid/credential")
    api = LocalAPI(tmp_path / "credential", transport=httpx.MockTransport(handler))
    with pytest.raises(ApiError) as error:
        await api.authorize("synthetic-server")
    assert "PRIVATE" not in str(error.value)
    assert "secret.invalid" not in str(error.value)
    assert error.value.status == status


async def test_revoked_key_removed_and_uncertain_writes_not_retried(setup):
    fake, api, library = setup
    await api.authorize(fake.server_id)
    fake.authorized = False
    with pytest.raises(ApiError) as error:
        await library.update_item("ABCD1234", {"title": "x"}, fake.server_id, 10)
    assert error.value.status == 401
    assert not (api.credentials.directory / "local-api.json").exists()
    await api.authorize(fake.server_id)
    count = 0
    async def broken(request):
        nonlocal count
        if request.method == "PATCH":
            count += 1
            raise httpx.ReadError("PRIVATE", request=request)
        return await fake(request)
    api.transport = httpx.MockTransport(broken)
    with pytest.raises(ApiError) as error:
        await library.update_item("ABCD1234", {"title": "x"}, fake.server_id, 10)
    assert error.value.uncertain and count == 1
    assert "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("method,path", [("GET", "https://evil.invalid"), ("DELETE", "/api/users/0/items/ABCD1234"),
    ("POST", "/api/local/uploads/../secret"), ("POST", "/api/users/1/items"), ("GET", "/api/users/0/items/ABCD1234/file")])
async def test_local_route_allowlist(setup, method, path):
    fake, api, _ = setup
    with pytest.raises(ApiError):
        await api.request(method, path, server_id=fake.server_id)
    assert not fake.requests


async def test_credential_symlink_is_not_read(setup, tmp_path):
    fake, api, library = setup
    directory = api.credentials.directory
    directory.mkdir()
    secret = tmp_path / "unrelated"
    secret.write_text("PRIVATE unrelated data")
    (directory / "local-api.json").symlink_to(secret)
    with pytest.raises(ApiError, match="credential record"):
        await library.update_item("ABCD1234", {"title": "x"}, fake.server_id, 10)
    assert secret.read_text() == "PRIVATE unrelated data"


async def test_lost_creation_response_exposes_recovery_key_without_duplicate(setup):
    fake, api, library = setup
    await api.authorize(fake.server_id)
    async def lost(request):
        response = await fake(request)
        if request.method == "POST" and request.url.path.endswith("/items"):
            raise httpx.ReadError("PRIVATE lost response", request=request)
        return response
    api.transport = httpx.MockTransport(lost)
    expected, _ = creation_key(fake.server_id, "lost-creation-1234", "items")
    with pytest.raises(ApiError) as error:
        await library.create("items", {"title": "Created once"}, fake.server_id, "lost-creation-1234", item_type="book")
    assert error.value.uncertain and expected in str(error.value)
    assert "PRIVATE" not in str(error.value)
    api.transport = httpx.MockTransport(fake)
    retry = await library.create("items", {"title": "Created once"}, fake.server_id, "lost-creation-1234", item_type="book")
    assert not retry["succeeded"] and len(fake.objects["items"]) == 2


async def test_parallel_calls_do_not_reuse_single_use_key(setup):
    fake, api, library = setup
    fake.remember = False
    await api.authorize(fake.server_id)
    results = await asyncio.gather(*(library.update_item("ABCD1234", {"title": "Once"}, fake.server_id, 10)
                                     for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1
    assert len([r for r in fake.requests if r.method == "PATCH"]) == 1


async def test_protocol_logging_does_not_emit_upload_capability(setup, caplog):
    _, api, _ = setup
    # Real HTTPX request logging normally includes the full request URL.
    api.transport = httpx.MockTransport(lambda _: httpx.Response(201, stream=httpx.ByteStream(b"")))
    with caplog.at_level(logging.DEBUG):
        await api.request("POST", "/api/local/uploads/" + "U" * 32, content=b"synthetic")
    assert "U" * 32 not in caplog.text


async def test_oversized_and_malformed_write_response_are_uncertain(setup):
    fake, api, _ = setup
    await api.authorize(fake.server_id)
    for body in (b"not-json", b"x" * (2 * 1024**2 + 1)):
        api.transport = httpx.MockTransport(lambda _: httpx.Response(200,
            headers={"Zotero-Server-ID": fake.server_id, "Content-Type": "application/json"},
            stream=httpx.ByteStream(body)))
        with pytest.raises(ApiError) as error:
            await api.request("POST", "/api/users/0/items", server_id=fake.server_id,
                              data=[{"itemType": "book"}], authenticated=True)
        assert error.value.uncertain
