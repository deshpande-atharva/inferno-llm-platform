"""Phase 6: model pools. The request field `model` picks a pool; each pool has
its own URL (X-Model-Pool header upstream), /tokenize, admission limit and
context budget. A request without `model` is exactly the professor's contract."""

import json

import httpx
import pytest

from _gw import BASE_ENV, CHAT_URL, INFERENCE_URL, log_events, parse_sse, running, text_stream

SMART_URL = "http://inference-smart.test"
SMART_CHAT = SMART_URL + "/v1/chat/completions"
SMART_ENV = {"INFERENCE_URL_SMART": SMART_URL, "INFERENCE_SLOTS_SMART": "2", "INFERENCE_CTX_SMART": "4096"}
NON_STREAM_KEYS = {"text", "blocked", "output_tokens", "thinking_tokens", "ttft_ms", "total_ms", "tokens_per_second"}

pytestmark = pytest.mark.anyio


def body(model=None, stream=False, content="hello"):
    b = {"messages": [{"role": "user", "content": content}], "max_tokens": 16, "stream": stream, "user_id": "p6"}
    if model is not None:
        b["model"] = model
    return b


def settings(**env):
    from app.config import Settings

    return Settings.from_env({**BASE_ENV, **env})


# ------------------------------------------------------------------ config
def test_specs_fast_only_without_smart_url():
    from app.pools import pool_specs

    specs = pool_specs(settings())
    assert list(specs) == ["fast"]
    assert specs["fast"].url == INFERENCE_URL and specs["fast"].admission_limit == 4 * 1 + 2


def test_specs_with_smart_pool():
    from app.pools import pool_specs

    specs = pool_specs(settings(**SMART_ENV, INFERENCE_COUNT_SMART="3", ADMISSION_QUEUE_BUFFER="1"))
    smart = specs["smart"]
    assert (smart.url, smart.slots, smart.count) == (SMART_URL, 2, 3)
    assert smart.admission_limit == 2 * 3 + 1
    assert smart.ctx_per_slot == 4096 // 2
    assert smart.upstream_headers == {"X-Model-Pool": "smart"}


def test_inference_url_fast_wins_over_legacy_name():
    assert settings(INFERENCE_URL_FAST="http://fast.test").inference_url == "http://fast.test"
    assert settings().inference_url == INFERENCE_URL


def test_smart_slots_must_be_positive():
    with pytest.raises(ValueError):
        settings(**{**SMART_ENV, "INFERENCE_SLOTS_SMART": "0"})


def test_fast_keeps_the_old_admission_key():
    from app.admission import ADMISSION_LEASES_KEY
    from app.routes import admission_key

    assert admission_key(ADMISSION_LEASES_KEY, "fast") == ADMISSION_LEASES_KEY
    assert admission_key(ADMISSION_LEASES_KEY, "smart") == ADMISSION_LEASES_KEY + ":smart"


async def test_redis_lease_sets_are_per_pool():
    import fakeredis

    from app.routes import create_app

    redis = fakeredis.FakeAsyncRedis()
    app = create_app(settings(**SMART_ENV, ADMISSION_COUNTER="redis_lease"), redis_client=redis)
    pools = app.state.pools
    assert pools["smart"].admission.limit == 2 + 2 and pools["fast"].admission.limit == 4 + 2
    fast = await pools["fast"].admission.try_acquire()
    smart = await pools["smart"].admission.try_acquire()
    assert fast is not None and smart is not None
    assert await redis.zcard("inferno:admission:leases") == 1
    assert await redis.zcard("inferno:admission:leases:smart") == 1


# ------------------------------------------------------------ /v1/chat routing
async def test_no_model_field_is_the_professors_contract(gateway, upstream):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("hi", usage_tokens=1))
    async with gateway(**SMART_ENV) as client:
        resp = await client.post("/v1/chat", json=body())
    assert resp.status_code == 200
    assert set(resp.json()) == NON_STREAM_KEYS
    assert resp.headers["x-model-pool"] == "fast"
    assert route.calls.last.request.headers["X-Model-Pool"] == "fast"


async def test_smart_goes_to_the_smart_pool(gateway, upstream, capsys):
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("fast", usage_tokens=1))
    smart = upstream.post(SMART_CHAT).mock(return_value=text_stream("smart", usage_tokens=1))
    async with gateway(**SMART_ENV) as client:
        resp = await client.post("/v1/chat", json=body("smart"))
    data = resp.json()
    assert resp.status_code == 200 and data["text"] == "smart"
    assert data["model"] == "smart" and data["fallback"] is False
    assert set(data) == NON_STREAM_KEYS | {"model", "fallback"}
    assert resp.headers["x-model-pool"] == "smart"
    assert smart.calls.last.request.headers["X-Model-Pool"] == "smart" and not fast.called
    done = log_events(capsys.readouterr().out, "request_complete")[-1]
    assert (done["model_requested"], done["model_served"], done["fallback_reason"]) == ("smart", "smart", None)


async def test_explicit_fast_adds_the_pool_fields(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("hi", usage_tokens=1))
    async with gateway(**SMART_ENV) as client:
        data = (await client.post("/v1/chat", json=body("fast"))).json()
    assert data["model"] == "fast" and data["fallback"] is False


async def test_stream_done_event_names_the_pool(gateway, upstream):
    upstream.post(SMART_CHAT).mock(return_value=text_stream("a", "b", usage_tokens=2))
    async with gateway(**SMART_ENV) as client:
        resp = await client.post("/v1/chat", json=body("smart", stream=True))
    events = parse_sse(resp.text)
    assert resp.headers["x-model-pool"] == "smart"
    assert events[-1]["type"] == "done" and events[-1]["model"] == "smart" and events[-1]["fallback"] is False


async def test_unknown_model_is_422(gateway, upstream):
    async with gateway(**SMART_ENV) as client:
        resp = await client.post("/v1/chat", json=body("huge"))
    assert resp.status_code == 422


async def test_smart_without_a_smart_pool_is_503(gateway, upstream, capsys):
    chat = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(GPU_FALLBACK="none") as client:
        resp = await client.post("/v1/chat", json=body("smart"))
    assert resp.status_code == 503
    assert resp.json()["error"] == "pool_unavailable" and resp.json()["reason"] == "not_configured"
    assert "Retry-After" in resp.headers and not chat.called
    assert log_events(capsys.readouterr().out, "pool_unavailable")


async def test_tokenize_goes_to_the_requests_pool(gateway, upstream):
    fast_tok = upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    smart_tok = upstream.post(SMART_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(SMART_CHAT).mock(return_value=text_stream("ok", usage_tokens=1))
    async with gateway(**SMART_ENV, TOKEN_COUNT_MODE="tokenize") as client:
        assert (await client.post("/v1/chat", json=body("smart"))).status_code == 200
    assert smart_tok.called and not fast_tok.called
    assert smart_tok.calls.last.request.headers["X-Model-Pool"] == "smart"


async def test_admission_limits_are_per_pool(monkeypatch, upstream):
    from _gw import load_gateway

    upstream.post(CHAT_URL).mock(return_value=text_stream("fast", usage_tokens=1))
    upstream.post(SMART_CHAT).mock(return_value=text_stream("smart", usage_tokens=1))
    module = load_gateway(monkeypatch, **{**SMART_ENV, "INFERENCE_SLOTS_SMART": "1"}, ADMISSION_QUEUE_BUFFER="0",
                          GPU_FALLBACK="none")
    smart_admission = module.app.state.pools["smart"].admission
    held = await smart_admission.try_acquire()  # the smart pool's only slot
    assert held is not None
    async with running(module) as client:
        smart = await client.post("/v1/chat", json=body("smart"))
        fast = await client.post("/v1/chat", json=body("fast"))
    assert smart.status_code == 429 and smart.json()["error"] == "overloaded"
    assert smart.headers["x-model-pool"] == "smart"
    assert fast.status_code == 200 and fast.json()["text"] == "fast"


# ------------------------------------------------------- conversation endpoint
@pytest.fixture
def keys_file(tmp_path):
    from app.auth import hash_key

    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"keys": {hash_key("sk-alice"): {"user_id": "alice", "role": "user", "tier": "free"}}}))
    return str(path)


def conv_app(keys_file, **env):
    from app.config import Settings
    from app.routes import create_app

    full = {**BASE_ENV, "AUTH_MODE": "none", "KEY_STORE": "file", "API_KEYS_FILE": keys_file, **SMART_ENV, **env}
    return create_app(Settings.from_env(full))


AUTH = {"Authorization": "Bearer sk-alice"}


async def test_conversation_message_on_the_smart_pool(keys_file, upstream):
    upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(SMART_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    smart = upstream.post(SMART_CHAT).mock(return_value=text_stream("deep answer", usage_tokens=2))
    async with running(conv_app(keys_file)) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "think hard", "model": "smart"}, headers=AUTH)
        bad = await client.post("/v1/conversations/{}/messages".format(cid),
                                json={"content": "x", "model": "huge"}, headers=AUTH)
    data = resp.json()
    assert resp.status_code == 200 and data["text"] == "deep answer"
    assert data["model"] == "smart" and data["fallback"] is False and smart.called
    assert bad.status_code == 422


async def test_conversation_history_budget_uses_the_pools_context(keys_file, upstream):
    """Same conversation, same messages: the smart pool's smaller context per
    slot trims history that the fast pool keeps."""

    def tok(request):
        return httpx.Response(200, json={"tokens": list(range(len(json.loads(request.content)["content"].split())))})

    upstream.post(INFERENCE_URL + "/tokenize").mock(side_effect=tok)
    upstream.post(SMART_URL + "/tokenize").mock(side_effect=tok)
    long_answer = " ".join(["word"] * 120)
    upstream.post(CHAT_URL).mock(return_value=text_stream(long_answer, usage_tokens=120))
    upstream.post(SMART_CHAT).mock(return_value=text_stream(long_answer, usage_tokens=120))
    # fast: 8192 / 4 = 2048 per slot (no trimming); smart: 980 / 2 = 490 per slot.
    async with running(conv_app(keys_file, INFERENCE_CTX_SMART="980")) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        url = "/v1/conversations/{}/messages".format(cid)
        for i in range(2):
            await client.post(url, json={"content": "question {}".format(i)}, headers=AUTH)
        fast = (await client.post(url, json={"content": "question 2"}, headers=AUTH)).json()
        smart = (await client.post(url, json={"content": "question 3", "model": "smart"}, headers=AUTH)).json()
    assert fast["history_trimmed"] == 0
    assert smart["history_trimmed"] > 0


async def test_conversation_smart_without_pool_is_503_and_frees_the_turn(keys_file, upstream):
    upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok", usage_tokens=1))
    async with running(conv_app(keys_file, INFERENCE_URL_SMART="", GPU_FALLBACK="none")) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        url = "/v1/conversations/{}/messages".format(cid)
        first = await client.post(url, json={"content": "hi", "model": "smart"}, headers=AUTH)
        second = await client.post(url, json={"content": "hi"}, headers=AUTH)  # lock was released
    assert first.status_code == 503 and first.json()["error"] == "pool_unavailable"
    assert second.status_code == 200
