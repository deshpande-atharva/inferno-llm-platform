"""Phase 6: model pools. The request field `model` picks a pool; each pool has
its own URL (X-Model-Pool header upstream), /tokenize, admission limit and
context budget. A request without `model` is exactly the professor's contract."""

import json

import httpx
import pytest

from _gw import BASE_ENV, CHAT_URL, INFERENCE_URL, emf_lines, log_events, parse_sse, running, text_stream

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
    path.write_text(json.dumps({"keys": {hash_key("sk-alice"): {"user_id": "alice", "role": "user", "tier": "free"},
                                          hash_key("sk-admin"): {"user_id": "ops", "role": "admin", "tier": "admin"}}}))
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


# ------------------------------------------------------------ gpu_fallback
def router(fallback="cpu", smart=True):
    from app.admission import InMemoryAdmissionCounter
    from app.pools import Pool, PoolRouter, pool_specs

    specs = pool_specs(settings(**(SMART_ENV if smart else {})))
    return PoolRouter({n: Pool(s, InMemoryAdmissionCounter(s.admission_limit)) for n, s in specs.items()}, fallback)


def test_route_table():
    from app.pools import PoolUnavailable

    r = router().route("smart")
    assert (r.served, r.fallback_reason) == ("smart", None)
    r = router(smart=False).route("smart")
    assert (r.served, r.fallback_reason, r.fallback) == ("fast", "not_configured", True)
    down = router()
    down["smart"].health.mark_down("test")
    r = down.route("smart")
    assert (r.served, r.fallback_reason) == ("fast", "down")
    strict = router("none")
    strict["smart"].health.mark_down("test")
    with pytest.raises(PoolUnavailable) as exc:
        strict.route("smart")
    assert exc.value.reason == "down"
    strict["fast"].health.mark_down("test")
    assert strict.route("fast").served == "fast"  # fast is never refused for being down


async def test_smart_without_pool_falls_back_to_fast(gateway, upstream, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("fast answer", usage_tokens=2))
    async with gateway() as client:  # default gpu_fallback=cpu, no smart pool
        resp = await client.post("/v1/chat", json=body("smart"))
    data = resp.json()
    assert resp.status_code == 200 and data["text"] == "fast answer"
    assert data["model"] == "fast" and data["fallback"] is True
    assert resp.headers["x-model-pool"] == "fast"
    out = capsys.readouterr().out
    fb = log_events(out, "pool_fallback")
    assert fb and fb[0]["reason"] == "not_configured" and fb[0]["served"] == "fast"
    docs = [d for d in emf_lines(out) if "PoolFallbacks" in d]
    assert docs and docs[0]["Pool"] == "smart" and docs[0]["Reason"] == "not_configured"


async def test_smart_full_falls_back_when_fast_has_room(monkeypatch, upstream, capsys):
    from _gw import load_gateway

    upstream.post(CHAT_URL).mock(return_value=text_stream("fast", usage_tokens=1))
    smart_chat = upstream.post(SMART_CHAT).mock(return_value=text_stream("smart", usage_tokens=1))
    module = load_gateway(monkeypatch, **{**SMART_ENV, "INFERENCE_SLOTS_SMART": "1"}, ADMISSION_QUEUE_BUFFER="0")
    assert await module.app.state.pools["smart"].admission.try_acquire() is not None
    async with running(module) as client:
        data = (await client.post("/v1/chat", json=body("smart"))).json()
    assert data["model"] == "fast" and data["fallback"] is True and not smart_chat.called
    assert log_events(capsys.readouterr().out, "pool_fallback")[0]["reason"] == "full"


async def test_both_pools_full_is_429(monkeypatch, upstream):
    from _gw import load_gateway

    module = load_gateway(monkeypatch, **{**SMART_ENV, "INFERENCE_SLOTS_SMART": "1"}, INFERENCE_SLOTS="1",
                          ADMISSION_QUEUE_BUFFER="0")
    pools = module.app.state.pools
    assert await pools["smart"].admission.try_acquire() and await pools["fast"].admission.try_acquire()
    async with running(module) as client:
        resp = await client.post("/v1/chat", json=body("smart"))
    assert resp.status_code == 429 and resp.json()["error"] == "overloaded"


@pytest.mark.parametrize("stream", [False, True])
async def test_smart_down_before_first_token_retries_on_fast(monkeypatch, upstream, capsys, stream):
    from _gw import load_gateway

    upstream.post(SMART_CHAT).mock(side_effect=httpx.ConnectError("refused"))
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("from fast", usage_tokens=2))
    module = load_gateway(monkeypatch, **SMART_ENV)
    pools = module.app.state.pools
    async with running(module) as client:
        resp = await client.post("/v1/chat", json=body("smart", stream=stream))
        assert not pools["smart"].health.up  # marked down by the failure
        again = await client.post("/v1/chat", json=body("smart"))  # routed to fast up front
    if stream:
        done = parse_sse(resp.text)[-1]
        assert done["type"] == "done" and done["model"] == "fast" and done["fallback"] is True
    else:
        assert resp.json()["text"] == "from fast" and resp.json()["fallback"] is True
    assert again.json()["model"] == "fast" and fast.call_count == 2
    assert await pools["smart"].admission.in_flight() == 0 and await pools["fast"].admission.in_flight() == 0
    reasons = [e["reason"] for e in log_events(capsys.readouterr().out, "pool_fallback")]
    assert reasons == ["upstream_error", "down"]


async def test_alb_503_without_targets_counts_as_down(gateway, upstream):
    upstream.post(SMART_CHAT).mock(return_value=httpx.Response(503, text="Service Temporarily Unavailable"))
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok", usage_tokens=1))
    async with gateway(**SMART_ENV) as client:
        data = (await client.post("/v1/chat", json=body("smart"))).json()
    assert data["model"] == "fast" and data["fallback"] is True


async def test_no_fallback_with_gpu_fallback_none(monkeypatch, upstream):
    from _gw import load_gateway

    upstream.post(SMART_CHAT).mock(side_effect=httpx.ConnectError("refused"))
    fast = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    module = load_gateway(monkeypatch, **SMART_ENV, GPU_FALLBACK="none")
    async with running(module) as client:
        first = await client.post("/v1/chat", json=body("smart"))
        second = await client.post("/v1/chat", json=body("smart"))
    assert first.status_code == 503 and first.json()["error"] == "upstream"
    assert second.status_code == 503 and second.json()["error"] == "pool_unavailable"
    assert second.json()["reason"] == "down" and not fast.called


async def test_fast_errors_are_not_retried(gateway, upstream):
    fast = upstream.post(CHAT_URL).mock(side_effect=httpx.ConnectError("refused"))
    async with gateway(**SMART_ENV) as client:
        resp = await client.post("/v1/chat", json=body())
    assert resp.status_code == 503 and fast.call_count == 1


async def test_health_poll_marks_pools_down_and_up(monkeypatch, upstream, capsys):
    from _gw import load_gateway

    health = upstream.get(SMART_URL + "/health")
    module = load_gateway(monkeypatch, **SMART_ENV)
    app = module.app
    smart = app.state.pools["smart"]
    async with running(module):
        health.mock(return_value=httpx.Response(503, json={"error": "Loading model"}))
        await app.state.check_pool_health(smart)
        assert not smart.health.up and smart.health.reason == "health_503"
        health.mock(side_effect=httpx.ConnectError("refused"))
        await app.state.check_pool_health(smart)
        assert smart.health.reason == "health_ConnectError"
        health.mock(return_value=httpx.Response(200, json={"status": "ok"}))
        await app.state.check_pool_health(smart)
        assert smart.health.up
    assert health.calls.last.request.headers["X-Model-Pool"] == "smart"
    out = capsys.readouterr().out
    assert len(log_events(out, "pool_down")) == 1 and len(log_events(out, "pool_up")) == 1
    assert [d["PoolHealthy"] for d in emf_lines(out) if "PoolHealthy" in d] == [0, 0, 1]


async def test_request_metrics_carry_the_pool_dimension(gateway, upstream, capsys):
    upstream.post(SMART_CHAT).mock(return_value=text_stream("a", usage_tokens=1))
    async with gateway(**SMART_ENV) as client:
        await client.post("/v1/chat", json=body("smart"))
    docs = [d for d in emf_lines(capsys.readouterr().out) if "TTFTms" in d]
    assert docs[0]["Pool"] == "smart"
    assert docs[0]["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [["Service", "Pool"]]


async def test_conversation_budget_fits_both_pools_under_fallback(keys_file, upstream):
    """gpu_fallback=cpu: a smart turn may end up on fast, so the history must fit
    the smaller of the two contexts per slot."""

    def tok(request):
        return httpx.Response(200, json={"tokens": list(range(len(json.loads(request.content)["content"].split())))})

    upstream.post(INFERENCE_URL + "/tokenize").mock(side_effect=tok)
    upstream.post(SMART_URL + "/tokenize").mock(side_effect=tok)
    long_answer = " ".join(["word"] * 120)
    upstream.post(CHAT_URL).mock(return_value=text_stream(long_answer, usage_tokens=120))
    upstream.post(SMART_CHAT).mock(return_value=text_stream(long_answer, usage_tokens=120))
    # smart: 8192 / 2 = 4096 per slot; fast: 1960 / 4 = 490 per slot.
    for fallback, trimmed in (("cpu", True), ("none", False)):
        app = conv_app(keys_file, INFERENCE_CTX="1960", INFERENCE_CTX_SMART="8192", GPU_FALLBACK=fallback)
        async with running(app) as client:
            cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
            url = "/v1/conversations/{}/messages".format(cid)
            for i in range(2):
                await client.post(url, json={"content": "q {}".format(i), "model": "smart"}, headers=AUTH)
            last = (await client.post(url, json={"content": "q 2", "model": "smart"}, headers=AUTH)).json()
        assert (last["history_trimmed"] > 0) is trimmed, fallback


# ---------------------------------------------- stored model, /v1/me, admin
async def test_answer_model_is_stored_with_the_message(keys_file, upstream):
    upstream.post(SMART_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(SMART_CHAT).mock(return_value=text_stream("smart", usage_tokens=1))
    upstream.post(CHAT_URL).mock(return_value=text_stream("fast", usage_tokens=1))
    async with running(conv_app(keys_file)) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        url = "/v1/conversations/{}/messages".format(cid)
        await client.post(url, json={"content": "a", "model": "smart"}, headers=AUTH)
        await client.post(url, json={"content": "b"}, headers=AUTH)
        msgs = (await client.get("/v1/conversations/" + cid, headers=AUTH)).json()["messages"]
    assert [(m["role"], m["model"]) for m in msgs] == [
        ("user", None), ("assistant", "smart"), ("user", None), ("assistant", "fast")]
    assert all(m["fallback_reason"] is None for m in msgs)


async def test_fallback_reason_is_stored_for_the_badge(keys_file, upstream):
    upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(CHAT_URL).mock(return_value=text_stream("fast", usage_tokens=1))
    async with running(conv_app(keys_file, INFERENCE_URL_SMART="")) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        await client.post("/v1/conversations/{}/messages".format(cid), json={"content": "a", "model": "smart"},
                          headers=AUTH)
        answer = (await client.get("/v1/conversations/" + cid, headers=AUTH)).json()["messages"][1]
    assert (answer["model"], answer["fallback_reason"]) == ("fast", "not_configured")


async def test_conversation_done_event_says_why_it_fell_back(keys_file, upstream):
    upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(200, json={"tokens": [1]}))
    upstream.post(CHAT_URL).mock(return_value=text_stream("fast", usage_tokens=1))
    async with running(conv_app(keys_file, INFERENCE_URL_SMART="")) as client:
        cid = (await client.post("/v1/conversations", json={}, headers=AUTH)).json()["id"]
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "a", "model": "smart", "stream": True}, headers=AUTH)
    done = parse_sse(resp.text)[-1]
    assert (done["model"], done["fallback"], done["fallback_reason"]) == ("fast", True, "not_configured")


async def test_dynamo_message_keeps_the_model(dynamo_table):
    from app.conversations import DynamoConversationRepository, Message

    repo = DynamoConversationRepository(dynamo_table, ttl_days=0)
    conv = await repo.create("alice")
    await repo.append_turn("alice", conv.id, [Message("01A", "user", "q", 2, 1.0),
                                              Message("01B", "assistant", "a", 2, 1.0, model="fast",
                                                      fallback_reason="full")])
    assert [(m.model, m.fallback_reason) for m in await repo.messages(conv.id)] == [(None, None), ("fast", "full")]


async def test_me_lists_pool_availability(keys_file, upstream):
    async with running(conv_app(keys_file)) as client:
        app_pools = client._transport.app.state.pools  # type: ignore[attr-defined]
        up = (await client.get("/v1/me", headers=AUTH)).json()
        app_pools["smart"].health.mark_down("health_503")
        down = (await client.get("/v1/me", headers=AUTH)).json()
    assert up["models"] == [{"id": "fast", "available": True, "reason": None, "slots": 4},
                            {"id": "smart", "available": True, "reason": None, "slots": 2}]
    assert up["gpu_fallback"] == "cpu"
    assert down["models"][1] == {"id": "smart", "available": False, "reason": "health_503", "slots": 2}


async def test_me_without_smart_pool(keys_file, upstream):
    async with running(conv_app(keys_file, INFERENCE_URL_SMART="")) as client:
        me = (await client.get("/v1/me", headers=AUTH)).json()
    assert me["models"][1] == {"id": "smart", "available": False, "reason": "not_configured", "slots": 0}


async def test_admin_stats_live_per_pool(keys_file, upstream):
    prom = "llamacpp:requests_processing 1\nllamacpp:requests_deferred 0\n"
    upstream.get(INFERENCE_URL + "/metrics").mock(return_value=httpx.Response(200, text=prom))
    smart_metrics = upstream.get(SMART_URL + "/metrics").mock(side_effect=httpx.ConnectError("down"))
    async with running(conv_app(keys_file)) as client:
        live = (await client.get("/v1/admin/stats", headers={"Authorization": "Bearer sk-admin"})).json()["live"]
    assert live["slots_busy"] == 1 and live["slots_total"] == 4  # top level = fast, as before
    assert live["pools"]["fast"]["inference_up"] is True
    smart = live["pools"]["smart"]
    assert smart["inference_up"] is False and smart["slots_total"] == 2 and smart["admission_limit"] == 4
    assert smart_metrics.calls.last.request.headers["X-Model-Pool"] == "smart"
