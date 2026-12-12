"""Tasks 5 and 6: api_key auth (body user_id ignored) and admin-only debug endpoints."""

import json

import pytest

from _gw import CHAT_URL, INFERENCE_URL, log_events, metric_sum, text_stream
from app.auth import AuthError, InMemoryKeyStore, bearer_token, hash_key

pytestmark = pytest.mark.anyio

USER_KEY = "inf_user_test_key"
ADMIN_KEY = "inf_admin_test_key"
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "user_id": "spoofed"}


@pytest.fixture
def keys_file(tmp_path):
    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"keys": {
        hash_key(USER_KEY): {"user_id": "alice", "role": "user", "tier": "free"},
        hash_key(ADMIN_KEY): {"user_id": "ops", "role": "admin", "tier": "admin"},
    }}))
    return str(path)


def bearer(key):
    return {"Authorization": "Bearer " + key}


def test_bearer_parsing():
    assert bearer_token(None) is None
    assert bearer_token("") is None
    assert bearer_token("Bearer ") is None  # load tests with API_KEY unset
    assert bearer_token("Bearer abc") == "abc"
    assert bearer_token("bearer  abc ") == "abc"
    with pytest.raises(AuthError):
        bearer_token("Basic Zm9vOmJhcg==")


async def test_keystore_reloads_when_file_changes(tmp_path):
    path = tmp_path / "k.json"
    store = InMemoryKeyStore(path=str(path))
    assert await store.get(hash_key("k1")) is None
    path.write_text(json.dumps({"keys": {hash_key("k1"): {"user_id": "u1"}}}))
    import os

    os.utime(path, (1, 1))
    rec = await store.get(hash_key("k1"))
    assert rec is not None and rec.user_id == "u1" and rec.role == "user"


async def test_keystore_skips_unknown_roles():
    recs = InMemoryKeyStore.parse({"keys": {"h": {"user_id": "u", "role": "root"}}})
    assert recs == {}


async def test_auth_none_trusts_body_user_id(gateway, upstream, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(AUTH_MODE="none") as client:
        resp = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer "})
    assert resp.status_code == 200
    assert log_events(capsys.readouterr().out, "request_complete")[0]["user_id"] == "spoofed"


@pytest.mark.parametrize(
    "headers,reason",
    [({}, "missing"), ({"Authorization": "Bearer "}, "missing"), (bearer("nope"), "invalid"),
     ({"Authorization": "Basic abc"}, "malformed")],
)
async def test_api_key_rejects(gateway, upstream, keys_file, capsys, headers, reason):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(AUTH_MODE="api_key", API_KEYS_FILE=keys_file) as client:
        resp = await client.post("/v1/chat", json=BODY, headers=headers)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert resp.json() == {"error": "unauthorized", "reason": reason}
    assert not route.called
    out = capsys.readouterr().out
    assert metric_sum(out, "AuthFailures") == 1
    assert "nope" not in out  # never log the presented key


async def test_api_key_user_id_from_key_record(gateway, upstream, keys_file, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(AUTH_MODE="api_key", API_KEYS_FILE=keys_file) as client:
        resp = await client.post("/v1/chat", json=BODY, headers=bearer(USER_KEY))
    assert resp.status_code == 200
    out = capsys.readouterr().out
    assert log_events(out, "request_complete")[0]["user_id"] == "alice"
    ignored = log_events(out, "user_id_ignored")[0]
    assert ignored["user_id_claimed"] == "spoofed" and ignored["user_id"] == "alice"


async def test_api_key_missing_file_rejects_everyone(gateway, tmp_path):
    async with gateway(AUTH_MODE="api_key", API_KEYS_FILE=str(tmp_path / "none.json")) as client:
        resp = await client.post("/v1/chat", json=BODY, headers=bearer(USER_KEY))
    assert resp.status_code == 401


async def test_debug_hidden_by_default(gateway, keys_file):
    async with gateway(API_KEYS_FILE=keys_file) as client:
        resp = await client.get("/debug/config", headers=bearer(ADMIN_KEY))
    assert resp.status_code == 404


@pytest.mark.parametrize("auth_mode", ["none", "api_key"])
async def test_debug_requires_admin_key(gateway, upstream, keys_file, auth_mode):
    upstream.get(INFERENCE_URL + "/metrics").respond(200, text="llamacpp:requests_processing 1\n")
    upstream.get(INFERENCE_URL + "/slots").respond(200, json=[{"id": 0}])
    async with gateway(EXPOSE_DEBUG="true", AUTH_MODE=auth_mode, API_KEYS_FILE=keys_file) as client:
        assert (await client.get("/debug/config")).status_code == 401
        assert (await client.get("/debug/config", headers=bearer(USER_KEY))).status_code == 403
        cfg = await client.get("/debug/config", headers=bearer(ADMIN_KEY))
        assert cfg.status_code == 200
        assert cfg.json()["admission_limit"] == 6
        assert (await client.get("/debug/metrics", headers=bearer(ADMIN_KEY))).status_code == 200
        assert (await client.get("/debug/slots", headers=bearer(ADMIN_KEY))).json() == [{"id": 0}]


async def test_health_needs_no_auth(gateway, keys_file):
    async with gateway(AUTH_MODE="api_key", API_KEYS_FILE=keys_file) as client:
        assert (await client.get("/health")).status_code == 200
