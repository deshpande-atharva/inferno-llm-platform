"""Phase 3b through the HTTP API: 429 bodies name the limit, x-ratelimit-*
headers, ITPM reconciliation with llama-server's usage, OTPM debt / cut,
refund on overloaded, tiers from the key record, and Scenario G (spoofable
body user_id) before/after."""

import json
import time
from functools import partial

import anyio
import fakeredis
import httpx
import pytest

from _gw import (
    BASE_ENV,
    CHAT_URL,
    INFERENCE_URL,
    SlowUpstream,
    load_gateway,
    log_events,
    metric_sum,
    parse_sse,
    running,
    text_stream,
)
from app.auth import hash_key
from app.config import Settings
from app.ratelimit import DEFAULT_TIERS, user_keys

pytestmark = pytest.mark.anyio

NON_STREAM_KEYS = {"text", "blocked", "output_tokens", "thinking_tokens", "ttft_ms", "total_ms", "tokens_per_second"}
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}
# client "hi" = ceil(2/4) + 4 = 5 tokens; system prompt via /tokenize = 50 + 4 = 54
SYSTEM_TOKENS = 54
INPUT_CHARGE = 5 + SYSTEM_TOKENS


def tiers(**free):
    doc = json.loads(json.dumps(DEFAULT_TIERS))
    doc["free"].update(free)
    return json.dumps(doc)


@pytest.fixture
def tokenize(upstream):
    return upstream.post(INFERENCE_URL + "/tokenize").mock(
        return_value=httpx.Response(200, json={"tokens": list(range(50))}))


def limited(monkeypatch, **env):
    base = {"RATE_LIMIT_ENABLED": "true", "RATE_LIMIT_BACKEND": "memory", "ANONYMOUS_TIER": "free"}
    return running(load_gateway(monkeypatch, **{**base, **env}))


async def test_headers_on_200_and_contract_unchanged(monkeypatch, upstream, tokenize):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a", "b", usage_tokens=2, prompt_tokens=60))
    async with limited(monkeypatch) as client:
        resp = await client.post("/v1/chat", json=BODY)
    assert resp.status_code == 200
    assert set(resp.json()) == NON_STREAM_KEYS
    h = resp.headers
    assert h["x-ratelimit-limit-requests"] == "10"
    assert h["x-ratelimit-remaining-requests"] == "9"
    assert h["x-ratelimit-limit-input-tokens"] == "2000"
    assert h["x-ratelimit-remaining-input-tokens"] == str(2000 - INPUT_CHARGE)
    assert h["x-ratelimit-limit-output-tokens"] == "400"
    assert h["x-ratelimit-limit-concurrency"] == "2"
    assert h["x-ratelimit-remaining-concurrency"] == "1"


async def test_stream_has_headers(monkeypatch, upstream, tokenize):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a", usage_tokens=1))
    async with limited(monkeypatch) as client:
        resp = await client.post("/v1/chat", json=dict(BODY, stream=True))
    assert resp.headers["x-ratelimit-limit-output-tokens"] == "400"
    assert [e["type"] for e in parse_sse(resp.text)] == ["delta", "done"]


@pytest.mark.parametrize("limit,free,expected_retry", [
    ("rpm", {"rpm": 1}, 60),
    ("itpm", {"itpm": 100}, 11),  # after one request 41 left; needs 18 more at 100/min = 10.8 s
])
async def test_429_names_the_limit(monkeypatch, upstream, tokenize, capsys, limit, free, expected_retry):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a", usage_tokens=1, prompt_tokens=INPUT_CHARGE))
    async with limited(monkeypatch, RATE_LIMIT_TIERS=tiers(**free)) as client:
        assert (await client.post("/v1/chat", json=BODY)).status_code == 200
        resp = await client.post("/v1/chat", json=BODY)
    assert resp.status_code == 429
    body = resp.json()
    assert body["error"] == "rate_limited" and body["limit"] == limit and body["tier"] == "free"
    assert body["retry_after_s"] == expected_retry
    assert resp.headers["retry-after"] == str(expected_retry)
    out = capsys.readouterr().out
    assert metric_sum(out, "RateLimited429") == 1
    emf = [d for d in out.splitlines() if "RateLimited429" in d]
    assert '"LimitType": "{}"'.format(limit) in emf[0]
    assert log_events(out, "rate_limited")[0]["limit"] == limit


async def test_concurrency_429(monkeypatch, upstream, tokenize):
    slow = SlowUpstream(first=1)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    async with limited(monkeypatch, RATE_LIMIT_TIERS=tiers(concurrency=1)) as client:
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(partial(client.post, "/v1/chat", json=BODY))
                while slow.sent < 1:
                    await anyio.sleep(0.01)
                resp = await client.post("/v1/chat", json=BODY)
                tg.cancel_scope.cancel()
    assert resp.status_code == 429
    assert resp.json()["limit"] == "concurrency"
    assert resp.headers["retry-after"] == "20"


async def test_itpm_reconciled_with_real_prompt_tokens(monkeypatch, upstream, tokenize, capsys):
    """Charge the FULL prompt_tokens (cache hits included), log cached separately."""
    upstream.post(CHAT_URL).mock(
        return_value=text_stream("a", "b", usage_tokens=2, prompt_tokens=67, cached_tokens=63))
    async with limited(monkeypatch) as client:
        await client.post("/v1/chat", json=BODY)
        nxt = await client.post("/v1/chat", json=BODY)
    settled = log_events(capsys.readouterr().out, "rate_limit_settled")[0]
    assert settled["input_estimate"] == INPUT_CHARGE
    assert settled["prompt_tokens"] == 67 and settled["cached_tokens"] == 63
    assert settled["input_delta"] == 67 - INPUT_CHARGE
    assert settled["output_tokens"] == 2
    # 2,000 - 67 (first, settled) - 59 (second, estimate); refill within a fast test < 1 token
    assert int(nxt.headers["x-ratelimit-remaining-input-tokens"]) in (2000 - 67 - INPUT_CHARGE,
                                                                       2000 - 67 - INPUT_CHARGE + 1)


async def test_otpm_finish_goes_into_debt(monkeypatch, upstream, tokenize, capsys):
    pieces = ["t{} ".format(i) for i in range(40)]
    upstream.post(CHAT_URL).mock(return_value=text_stream(*pieces, usage_tokens=40))
    env = {"RATE_LIMIT_TIERS": tiers(otpm=20), "OTPM_CHARGE_EVERY_N": "8"}
    async with limited(monkeypatch, **env) as client:
        first = await client.post("/v1/chat", json=dict(BODY, stream=True))
        second = await client.post("/v1/chat", json=BODY)
    events = parse_sse(first.text)
    assert events[-1]["type"] == "done" and events[-1]["output_tokens"] == 40
    assert sum(1 for e in events if e["type"] == "delta") == 40
    assert second.status_code == 429 and second.json()["limit"] == "otpm"
    settled = log_events(capsys.readouterr().out, "rate_limit_settled")[0]
    assert settled["in_debt"] is True and settled["otpm_balance"] == pytest.approx(-20, abs=1)


async def test_otpm_cut_stream(monkeypatch, upstream, tokenize, capsys):
    slow = SlowUpstream(first=100)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    env = {"RATE_LIMIT_TIERS": tiers(otpm=20), "OTPM_CHARGE_EVERY_N": "8", "OTPM_EXHAUSTION_POLICY": "cut"}
    async with limited(monkeypatch, **env) as client:
        with anyio.fail_after(5):
            resp = await client.post("/v1/chat", json=dict(BODY, stream=True))
    events = parse_sse(resp.text)
    assert [e["type"] for e in events][-2:] == ["error", "done"]
    err = events[-2]
    assert err["error"] == "rate_limited" and err["limit"] == "otpm" and err["status"] == 429
    assert sum(1 for e in events if e["type"] == "delta") == 24  # charged at 8, 16, 24 -> -4
    assert slow.closed  # the slot is freed
    out = capsys.readouterr().out
    assert log_events(out, "otpm_cut")[0]["stream"] is True


async def test_otpm_cut_non_stream(monkeypatch, upstream, tokenize):
    slow = SlowUpstream(first=100)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    env = {"RATE_LIMIT_TIERS": tiers(otpm=20), "OTPM_CHARGE_EVERY_N": "8", "OTPM_EXHAUSTION_POLICY": "cut"}
    async with limited(monkeypatch, **env) as client:
        with anyio.fail_after(5):
            resp = await client.post("/v1/chat", json=BODY)
    assert resp.status_code == 429
    assert resp.json()["limit"] == "otpm"
    assert slow.closed


async def test_overloaded_refunds_and_names_limit(monkeypatch, upstream, tokenize):
    slow = SlowUpstream(first=1)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    module = load_gateway(monkeypatch, RATE_LIMIT_ENABLED="true", ANONYMOUS_TIER="free",
                          INFERENCE_SLOTS="1", ADMISSION_QUEUE_BUFFER="0")
    async with running(module) as client:
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(partial(client.post, "/v1/chat", json=dict(BODY, user_id="hog")))
                while slow.sent < 1:
                    await anyio.sleep(0.01)
                resp = await client.post("/v1/chat", json=dict(BODY, user_id="victim"))
                tg.cancel_scope.cancel()
        rl = module.app.state.rate_limiter
        from app.ratelimit import Limits

        d = await rl.check("victim", Limits(**DEFAULT_TIERS["free"]), 0)
    assert resp.status_code == 429
    assert resp.json()["error"] == "overloaded" and resp.json()["limit"] == "overloaded"
    # victim: its ITPM charge was refunded and its concurrency lease released; RPM stays charged
    assert d.remaining["input_tokens"] == 2000
    assert d.remaining["concurrency"] == 1
    assert d.remaining["requests"] == 8


# ------------------------------------------------------- tiers and identity
@pytest.fixture
def keys_file(tmp_path):
    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"keys": {
        hash_key("k_free"): {"user_id": "alice", "role": "user", "tier": "free"},
        hash_key("k_grader"): {"user_id": "ta", "role": "grader", "tier": "grader"},
        hash_key("k_custom"): {"user_id": "bob", "role": "user", "tier": "free", "limits": {"rpm": 3}},
    }}))
    return str(path)


@pytest.mark.parametrize("key,rpm", [("k_free", "10"), ("k_grader", "1200"), ("k_custom", "3")])
async def test_tier_and_overrides_from_key(monkeypatch, upstream, tokenize, keys_file, key, rpm):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a"))
    async with limited(monkeypatch, AUTH_MODE="api_key", API_KEYS_FILE=keys_file) as client:
        resp = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer " + key})
    assert resp.headers["x-ratelimit-limit-requests"] == rpm


async def test_anonymous_tier_applies_in_auth_none(monkeypatch, upstream, tokenize):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a"))
    async with limited(monkeypatch, ANONYMOUS_TIER="grader") as client:
        resp = await client.post("/v1/chat", json=BODY)
    assert resp.headers["x-ratelimit-limit-requests"] == "1200"


async def test_scenario_g_spoofing(monkeypatch, upstream, tokenize, keys_file):
    """G before (auth_mode=none): a fresh body user_id is a fresh, full bucket.
    G after (api_key): the same key is the same bucket whatever the body says."""
    upstream.post(CHAT_URL).mock(return_value=text_stream("a"))
    one_rpm = tiers(rpm=1)
    async with limited(monkeypatch, RATE_LIMIT_TIERS=one_rpm) as client:
        codes = [(await client.post("/v1/chat", json=dict(BODY, user_id="u{}".format(i)))).status_code
                 for i in range(5)]
    assert codes == [200] * 5
    async with limited(monkeypatch, RATE_LIMIT_TIERS=one_rpm, AUTH_MODE="api_key",
                       API_KEYS_FILE=keys_file) as client:
        codes = [(await client.post("/v1/chat", json=dict(BODY, user_id="u{}".format(i)),
                                    headers={"Authorization": "Bearer k_free"})).status_code
                 for i in range(5)]
    assert codes == [200, 429, 429, 429, 429]


async def test_limits_off_sends_no_headers(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=BODY)
    assert not any(k.startswith("x-ratelimit") for k in resp.headers)


# ------------------------------------------------------- Redis-backed app
def redis_app(redis, clock=None, **env):
    from app.routes import create_app

    full = {**BASE_ENV, "RATE_LIMIT_ENABLED": "true", "RATE_LIMIT_BACKEND": "redis",
            "ADMISSION_COUNTER": "redis_lease", "ANONYMOUS_TIER": "free", **env}
    if clock is None:
        return create_app(Settings.from_env(full), redis_client=redis)
    return create_app(Settings.from_env(full), redis_client=redis, clock=clock)


@pytest.mark.parametrize("stream", [False, True])
async def test_redis_app_settles_and_releases(upstream, tokenize, stream):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    upstream.post(CHAT_URL).mock(return_value=text_stream("a", "b", usage_tokens=2, prompt_tokens=67))
    # Frozen clock: with the real one the buckets refill between requests and
    # the exact-balance asserts below flake on a slow machine.
    now = time.time()
    app = redis_app(redis, clock=lambda: now)
    async with running(app) as client:
        for _ in range(3):
            resp = await client.post("/v1/chat", json=dict(BODY, stream=stream, user_id="r"))
            assert resp.status_code == 200
    bucket, leases = user_keys("r")
    assert await redis.exists(leases) == 0
    state = await redis.hgetall(bucket)
    assert float(state["rpm"]) == pytest.approx(7, abs=0.01)
    assert float(state["itpm"]) == pytest.approx(2000 - 3 * 67, abs=1)
    assert float(state["otpm"]) == pytest.approx(400 - 6, abs=1)
    assert app.state.renewer.held() == 0


@pytest.mark.parametrize("mode,status", [("open", 200), ("closed", 503)])
async def test_redis_app_fail_modes(upstream, tokenize, mode, status):
    server = fakeredis.FakeServer()
    server.connected = False
    redis = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    upstream.post(CHAT_URL).mock(return_value=text_stream("a"))
    async with running(redis_app(redis, RATELIMIT_FAIL_MODE=mode)) as client:
        resp = await client.post("/v1/chat", json=BODY)
    assert resp.status_code == status
    if status == 503:
        assert resp.json()["limit"] == "unavailable"
    else:
        assert not any(k.startswith("x-ratelimit") for k in resp.headers)


async def test_redis_timing_logged_per_request(upstream, tokenize, capsys):
    """Phase 3b overhead measurement: every admitted request logs its Redis time."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    pieces = ["t{} ".format(i) for i in range(20)]
    upstream.post(CHAT_URL).mock(return_value=text_stream(*pieces, usage_tokens=20))
    async with running(redis_app(redis)) as client:
        await client.post("/v1/chat", json=dict(BODY, stream=True))
    t = log_events(capsys.readouterr().out, "redis_timing")
    assert len(t) == 1
    t = t[0]
    assert t["backend"] == "redis" and t["admission_counter"] == "redis_lease"
    assert t["stream_calls"] == 1  # 20 tokens, charged every 16
    for k in ("check_ms", "admission_ms", "settle_ms", "release_ms", "before_first_token_ms", "total_ms"):
        assert t[k] >= 0
    assert t["total_ms"] >= t["before_first_token_ms"]
