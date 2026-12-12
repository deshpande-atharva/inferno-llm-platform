"""Phase 3c: API keys in DynamoDB (PK=KEY#sha256), behind an in-process cache."""

import pytest
from botocore.exceptions import ClientError

from _gw import BASE_ENV, CHAT_URL, log_events, metric_sum, running, text_stream

pytestmark = pytest.mark.anyio

KEY = "inf_dynamo_test_key"
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "user_id": "spoofed"}


async def put_key(table, raw: str, **fields):
    from app.auth import hash_key, key_pk

    await table.put({"PK": key_pk(hash_key(raw)), "SK": "KEY", **fields})


class CountingStore:
    """A remote KeyStore stand-in: counts calls, can be made to fail."""

    def __init__(self, records=None):
        self.records = dict(records or {})
        self.calls = 0
        self.fail = False

    async def get(self, key_hash):
        self.calls += 1
        if self.fail:
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "down"}}, "GetItem")
        return self.records.get(key_hash)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


async def test_dynamo_key_store_reads_records(dynamo_table):
    from app.auth import ApiKeyRecord, DynamoKeyStore, hash_key

    await put_key(dynamo_table, KEY, user_id="alice", role="user", tier="pro", limits={"otpm": 800})
    await put_key(dynamo_table, "revoked", user_id="bob", role="user", tier="free", revoked=True)
    await put_key(dynamo_table, "badtier", user_id="carol", role="user", tier="platinum")
    store = DynamoKeyStore(dynamo_table)
    assert await store.get(hash_key(KEY)) == ApiKeyRecord("alice", "user", "pro", (("otpm", 800),))
    assert await store.get(hash_key(KEY).upper()) is not None  # hashes are case-insensitive hex
    assert await store.get(hash_key("unknown")) is None
    assert await store.get(hash_key("revoked")) is None
    assert await store.get(hash_key("badtier")) is None


async def test_cache_hit_within_ttl_and_refresh_after():
    from app.auth import ApiKeyRecord, CachedKeyStore

    rec = ApiKeyRecord("alice")
    inner, clock = CountingStore({"h": rec}), Clock()
    store = CachedKeyStore(inner, ttl_s=60, clock=clock)
    assert await store.get("h") == rec
    clock.now += 59
    assert await store.get("h") == rec
    assert inner.calls == 1
    clock.now += 2  # past the TTL: a revocation shows up now
    inner.records.clear()
    assert await store.get("h") is None
    assert inner.calls == 2


async def test_negative_cache_is_short():
    from app.auth import ApiKeyRecord, CachedKeyStore

    inner, clock = CountingStore(), Clock()
    store = CachedKeyStore(inner, ttl_s=60, clock=clock)
    assert await store.get("new") is None
    assert await store.get("new") is None
    assert inner.calls == 1  # a flood of one bad key costs one read
    inner.records["new"] = ApiKeyRecord("minted-later")
    clock.now += 5
    assert (await store.get("new")).user_id == "minted-later"


async def test_stale_record_served_when_store_fails_else_unavailable():
    from app.auth import ApiKeyRecord, CachedKeyStore, KeyStoreUnavailable

    inner, clock = CountingStore({"h": ApiKeyRecord("alice")}), Clock()
    store = CachedKeyStore(inner, ttl_s=60, clock=clock)
    await store.get("h")
    clock.now += 600
    inner.fail = True
    assert (await store.get("h")).user_id == "alice"  # stale-on-error
    with pytest.raises(KeyStoreUnavailable):
        await store.get("never-seen")


async def test_cache_is_bounded():
    from app.auth import CachedKeyStore

    store = CachedKeyStore(CountingStore(), ttl_s=60, clock=Clock(), max_entries=3)
    for i in range(10):
        await store.get("k{}".format(i))
    assert len(store._cache) == 3


def dynamo_app(table, **env):
    from app.config import Settings
    from app.routes import create_app

    full = {**BASE_ENV, "AUTH_MODE": "api_key", "KEY_STORE": "dynamodb", **env}
    return create_app(Settings.from_env(full), table=table)


async def test_gateway_authenticates_against_dynamodb(dynamo_table, upstream, capsys):
    await put_key(dynamo_table, KEY, user_id="alice", role="user", tier="free")
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    async with running(dynamo_app(dynamo_table)) as client:
        ok = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer " + KEY})
        again = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer " + KEY})
        bad = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer nope"})
    assert ok.status_code == 200 and again.status_code == 200
    assert bad.status_code == 401
    out = capsys.readouterr().out
    done = log_events(out, "request_complete")
    assert {d["user_id"] for d in done} == {"alice"}  # body user_id ignored
    assert metric_sum(out, "KeyStoreLookups") == 3  # miss, hit, miss


async def test_gateway_503_when_key_store_down(dynamo_table, upstream, capsys):
    class DownTable:
        async def get(self, pk, sk, consistent=False):
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "down"}}, "GetItem")

    async with running(dynamo_app(DownTable())) as client:
        resp = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer " + KEY})
    assert resp.status_code == 503
    assert resp.json()["error"] == "auth_unavailable"
    assert resp.headers["retry-after"] == "5"
    assert log_events(capsys.readouterr().out, "auth_failure")[0]["reason"] == "unavailable"


def test_store_init_refuses_without_local_endpoint():
    from app.store_init import main

    assert main({"DYNAMODB_ENDPOINT_URL": ""}) == 2


def test_ulids_sort_in_creation_order():
    from app.ids import UlidGenerator, is_ulid

    gen = UlidGenerator(clock=lambda: 1797000000.0)  # every id in the same millisecond
    ids = [gen.new() for _ in range(200)]
    assert ids == sorted(ids) and len(set(ids)) == 200
    assert all(is_ulid(i) for i in ids)
    later = UlidGenerator(clock=lambda: 1797000000.002).new()
    assert later > ids[-1]
