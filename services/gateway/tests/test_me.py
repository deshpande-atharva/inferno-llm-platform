"""Phase 5: GET /v1/me (identity, limits, read-only usage peek, caps) and
PATCH /v1/conversations/{id} (rename) through the app."""

import json

import pytest

from _gw import CHAT_URL, INFERENCE_URL, metric_sum, text_stream
from app.auth import hash_key

pytestmark = pytest.mark.anyio

KEY = "inf_alice_key"
TRIAL_KEY = "inf_trial_key"
ADMIN_KEY = "inf_admin_key"


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"keys": {
        hash_key(KEY): {"user_id": "alice", "tier": "free"},
        hash_key(TRIAL_KEY): {"user_id": "tina", "tier": "trial"},
        hash_key(ADMIN_KEY): {"user_id": "ops", "role": "admin", "tier": "admin"},
    }}))
    return {"AUTH_MODE": "api_key", "API_KEYS_FILE": str(path), "RATE_LIMIT_ENABLED": "true",
            "RATE_LIMIT_BACKEND": "memory"}


def bearer(key):
    return {"Authorization": "Bearer " + key}


async def test_me_profile_and_peek(gateway, upstream, env, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("hello", usage_tokens=5, prompt_tokens=20))
    upstream.post(INFERENCE_URL + "/tokenize").respond(200, json={"tokens": list(range(20))})
    async with gateway(**env) as client:
        before = (await client.get("/v1/me", headers=bearer(KEY))).json()
        again = (await client.get("/v1/me", headers=bearer(KEY))).json()
        chat = await client.post("/v1/chat", headers=bearer(KEY),
                                 json={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8})
        after = (await client.get("/v1/me", headers=bearer(KEY))).json()
    assert before["user_id"] == "alice" and before["role"] == "user" and before["tier"] == "free"
    assert before["auth"] == "api_key"
    assert before["limits"] == {"requests": 10, "input_tokens": 2000, "output_tokens": 400, "concurrency": 2}
    assert before["remaining"] == before["limits"] == again["remaining"]  # peeking charges nothing
    assert chat.status_code == 200
    assert after["remaining"]["requests"] == 9
    assert after["remaining"]["output_tokens"] < 400
    assert before["caps"] == {"max_output_tokens": 512, "max_tokens_policy": "reject", "max_input_tokens": 1024,
                              "title_words": 6}
    assert [m["id"] for m in before["models"] if m["available"]] == ["fast"]
    assert metric_sum(capsys.readouterr().out, "MeRequests") == 3


async def test_me_tiers_and_auth(gateway, env):
    async with gateway(**env) as client:
        trial = (await client.get("/v1/me", headers=bearer(TRIAL_KEY))).json()
        admin = (await client.get("/v1/me", headers=bearer(ADMIN_KEY))).json()
        assert (await client.get("/v1/me")).status_code == 401
    assert trial["tier"] == "trial" and trial["limits"]["requests"] == 3
    assert admin["role"] == "admin"


async def test_me_needs_a_credential_even_with_auth_none(gateway, env):
    async with gateway(**{**env, "AUTH_MODE": "none"}) as client:
        assert (await client.get("/v1/me")).status_code == 401
        assert (await client.get("/v1/me", headers=bearer(KEY))).json()["user_id"] == "alice"


async def test_me_without_rate_limits(gateway, env):
    async with gateway(**{**env, "RATE_LIMIT_ENABLED": "false"}) as client:
        me = (await client.get("/v1/me", headers=bearer(KEY))).json()
    assert me["remaining"] is None and me["rate_limits_enabled"] is False


async def test_rename_conversation(gateway, env, capsys):
    async with gateway(**env) as client:
        conv = (await client.post("/v1/conversations", json={}, headers=bearer(KEY))).json()
        url = "/v1/conversations/" + conv["id"]
        resp = await client.patch(url, json={"title": "  Trip   planning  "}, headers=bearer(KEY))
        assert resp.status_code == 200 and resp.json()["title"] == "Trip planning"
        assert (await client.get(url, headers=bearer(KEY))).json()["title"] == "Trip planning"
        assert (await client.patch(url, json={"title": "x"}, headers=bearer(TRIAL_KEY))).status_code == 404
        assert (await client.patch(url, json={"title": ""}, headers=bearer(KEY))).status_code == 422
        assert (await client.patch(url, json={"title": "   "}, headers=bearer(KEY))).status_code == 422
        assert (await client.patch(url, json={"title": "a", "x": 1}, headers=bearer(KEY))).status_code == 422
        assert (await client.patch("/v1/conversations/nope", json={"title": "a"},
                                   headers=bearer(KEY))).status_code == 404
        assert (await client.patch(url, json={"title": "a"})).status_code == 401
    assert metric_sum(capsys.readouterr().out, "ConversationRenames") == 1
