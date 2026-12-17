"""SPEC ui_models: which pools the chat UI path (/v1/conversations/*/messages) may use.

Grading profile: ui_models=smart + gpu_fallback=none, so classmates on the UI never take
a fast-pool slot while a TA runs Artillery on /v1/chat (the fast pool)."""

import json

import httpx
import pytest
from test_pools import AUTH, SMART_CHAT, SMART_URL, conv_app, settings

from _gw import CHAT_URL, INFERENCE_URL, log_events, metric_sum, running, text_stream

pytestmark = pytest.mark.anyio


@pytest.fixture
def keys_file(tmp_path):
    from app.auth import hash_key

    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"keys": {hash_key("sk-alice"): {"user_id": "alice", "role": "user", "tier": "free"}}}))
    return str(path)


def tokenize(upstream):
    for url in (INFERENCE_URL, SMART_URL):
        upstream.post(url + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))


def test_ui_models_parse():
    from app.config import Settings

    assert settings().ui_models == ("fast", "smart")
    assert settings(UI_MODELS="smart").ui_models == ("smart",)
    assert settings(UI_MODELS=" Smart , fast ").ui_models == ("smart", "fast")
    for bad in ("", "huge", "smart,smart", ","):
        with pytest.raises(ValueError, match="UI_MODELS"):
            Settings.from_env({"UI_MODELS": bad})


async def test_default_keeps_fast_as_the_ui_default(keys_file, upstream):
    tokenize(upstream)
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("quick", usage_tokens=1))
    async with running(conv_app(keys_file)) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        resp = await client.post("/v1/conversations/{}/messages".format(cid), json={"content": "hi"}, headers=AUTH)
        me = (await client.get("/v1/me", headers=AUTH)).json()
    assert resp.status_code == 200 and resp.json()["model"] == "fast" and fast.called
    assert me["ui_models"] == ["fast", "smart"]


async def test_smart_only_defaults_to_smart_and_refuses_fast(keys_file, upstream, capsys):
    tokenize(upstream)
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("quick", usage_tokens=1))
    smart = upstream.post(SMART_CHAT).mock(return_value=text_stream("deep", usage_tokens=1))
    app = conv_app(keys_file, UI_MODELS="smart", GPU_FALLBACK="none")
    async with running(app) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        url = "/v1/conversations/{}/messages".format(cid)
        refused = await client.post(url, json={"content": "hi", "model": "fast"}, headers=AUTH)
        ok = await client.post(url, json={"content": "hi"}, headers=AUTH)  # not locked by the refusal
        me = (await client.get("/v1/me", headers=AUTH)).json()
    assert refused.status_code == 403
    assert refused.json()["error"] == "model_not_offered" and refused.json()["offered"] == ["smart"]
    assert ok.status_code == 200 and ok.json()["model"] == "smart" and smart.called and not fast.called
    assert me["ui_models"] == ["smart"] and me["gpu_fallback"] == "none"
    out = capsys.readouterr().out
    assert metric_sum(out, "ModelNotOffered") == 1
    assert log_events(out, "model_not_offered")[0]["model"] == "fast"


@pytest.mark.parametrize("stream", [False, True])
async def test_smart_full_is_429_with_retry_after_and_never_touches_fast(keys_file, upstream, stream):
    tokenize(upstream)
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("quick", usage_tokens=1))
    app = conv_app(keys_file, UI_MODELS="smart", GPU_FALLBACK="none", INFERENCE_SLOTS_SMART="1",
                   ADMISSION_QUEUE_BUFFER="0")
    async with running(app) as client:
        pools = app.state.pools
        assert await pools["smart"].admission.try_acquire() is not None  # another UI user holds the slot
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "hi", "stream": stream}, headers=AUTH)
        fast_in_flight = await pools["fast"].admission.in_flight()
    assert resp.status_code == 429 and resp.json()["error"] == "overloaded"
    assert int(resp.headers["Retry-After"]) > 0
    assert not fast.called and fast_in_flight == 0


async def test_v1_chat_is_not_affected(keys_file, upstream):
    """The TAs' Artillery: POST /v1/chat without `model` stays on the fast pool."""
    tokenize(upstream)
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("quick", usage_tokens=1))
    async with running(conv_app(keys_file, UI_MODELS="smart", GPU_FALLBACK="none")) as client:
        resp = await client.post("/v1/chat", headers=AUTH, json={
            "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "stream": False, "user_id": "a"})
    assert resp.status_code == 200 and fast.called and "model" not in resp.json()
