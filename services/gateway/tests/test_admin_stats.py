"""Phase 5: admin usage counters (in memory and Redis, same results) and
GET /v1/admin/stats (admin only, live gauges, 429s by limit, per-user usage)."""

import json

import fakeredis
import pytest

from _gw import BASE_ENV, CHAT_URL, INFERENCE_URL, metric_sum, running, text_stream
from app.auth import hash_key
from app.config import Settings
from app.redis_util import RedisHealth
from app.stats import InMemoryStatsRecorder, RedisStatsRecorder

pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self, t: float = 1_797_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture(params=["memory", "redis"])
def recorder(request):
    clock = Clock()
    if request.param == "memory":
        return InMemoryStatsRecorder(clock), clock
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    return RedisStatsRecorder(redis, RedisHealth(5), clock=clock), clock


async def flush(rec):
    if isinstance(rec, RedisStatsRecorder):
        await rec.flush()


async def test_counters_by_minute_and_user(recorder):
    rec, clock = recorder
    rec.record("alice", "free", admitted=1)
    rec.record("alice", "free", input_tokens=60, output_tokens=200)
    rec.record("bob", "pro", **{"429:rpm": 1})
    clock.t += 60
    rec.record("alice", "free", admitted=1, input_tokens=40)
    rec.record("bob", "pro", **{"429:overloaded": 1})
    rec.record("carol", "trial", admitted=0)  # zero counters are not written
    await flush(rec)
    out = await rec.read(window_min=3, top_n=10)
    assert [m["t"] for m in out["minutes"]] == [(int(clock.t // 60) - 2 + i) * 60 for i in range(3)]
    assert out["minutes"][0] == {"t": out["minutes"][0]["t"], "admitted": 0, "rejected": {},
                                 "input_tokens": 0, "output_tokens": 0}
    assert out["minutes"][1]["admitted"] == 1 and out["minutes"][1]["rejected"] == {"rpm": 1}
    assert out["minutes"][2]["rejected"] == {"overloaded": 1}
    assert out["totals"] == {"admitted": 2, "rejected": {"rpm": 1, "overloaded": 1},
                             "input_tokens": 100, "output_tokens": 200}
    rows = {r["user_id"]: r for r in out["users"]}
    assert set(rows) == {"alice", "bob"} and out["users_total"] == 2
    assert rows["alice"] == {"user_id": "alice", "tier": "free", "requests": 2, "rejected": 0,
                             "input_tokens": 100, "output_tokens": 200}
    assert rows["bob"]["rejected"] == 2 and rows["bob"]["tier"] == "pro"
    assert out["users"][0]["user_id"] == "alice"  # busiest first
    assert len((await rec.read(window_min=3, top_n=1))["users"]) == 1


async def test_window_drops_old_minutes(recorder):
    rec, clock = recorder
    rec.record("alice", "free", admitted=5)
    clock.t += 20 * 60
    await flush(rec)
    out = await rec.read(window_min=15, top_n=10)
    assert out["totals"]["admitted"] == 0 and out["users"] == []


async def test_user_ids_with_separator():
    rec = InMemoryStatsRecorder(Clock())
    rec.record("team|ops", "free", admitted=1)
    out = await rec.read(1, 10)
    assert out["users"][0]["user_id"] == "team|ops"


async def test_redis_keys_expire():
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    rec = RedisStatsRecorder(redis, RedisHealth(5), clock=Clock())
    rec.record("alice", "free", admitted=1)
    await rec.flush()
    keys = await redis.keys("inferno:stats:*")
    assert len(keys) == 3
    for k in keys:
        assert 0 < await redis.ttl(k) <= 7200


async def test_redis_down_never_raises_and_reads_none():
    server = fakeredis.FakeServer()
    server.connected = False
    health = RedisHealth(5)
    rec = RedisStatsRecorder(fakeredis.FakeAsyncRedis(server=server, decode_responses=True), health)
    rec.record("alice", "free", admitted=1)  # scheduled; the failure is swallowed
    await rec.flush()
    assert health.degraded
    rec.record("alice", "free", admitted=1)  # breaker open: not even scheduled
    assert not rec._pending
    assert await rec.read(15, 20) is None


# ------------------------------------------------------------ the endpoint
ADMIN, USER, TRIAL = "inf_admin_k", "inf_user_k", "inf_trial_k"
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}


@pytest.fixture
def keys(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"keys": {
        hash_key(ADMIN): {"user_id": "ops", "role": "admin", "tier": "admin"},
        hash_key(USER): {"user_id": "alice", "tier": "free"},
        hash_key(TRIAL): {"user_id": "tina", "tier": "trial"},
    }}))
    return str(path)


def bearer(k):
    return {"Authorization": "Bearer " + k}


def app_with_redis(redis, keys, **env):
    from app.routes import create_app

    full = {**BASE_ENV, "AUTH_MODE": "api_key", "API_KEYS_FILE": keys, "RATE_LIMIT_ENABLED": "true",
            "RATE_LIMIT_BACKEND": "redis", "ADMISSION_COUNTER": "redis_lease", **env}
    return create_app(Settings.from_env(full), redis_client=redis)


async def test_admin_stats_endpoint(upstream, keys, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok", usage_tokens=3, prompt_tokens=50))
    upstream.post(INFERENCE_URL + "/tokenize").respond(200, json={"tokens": list(range(10))})
    upstream.get(INFERENCE_URL + "/metrics").respond(
        200, text="llamacpp:requests_processing 3\nllamacpp:requests_deferred 1\n")
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    app = app_with_redis(redis, keys)
    async with running(app) as client:
        assert (await client.get("/v1/admin/stats")).status_code == 401
        assert (await client.get("/v1/admin/stats", headers=bearer(USER))).status_code == 403
        codes = [(await client.post("/v1/chat", json=BODY, headers=bearer(TRIAL))).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]  # trial: rpm 3
        await client.post("/v1/chat", json=BODY, headers=bearer(USER))
        await app.state.stats.flush()
        resp = await client.get("/v1/admin/stats", headers=bearer(ADMIN))
    assert resp.status_code == 200
    body = resp.json()
    fast = {"slots_busy": 3, "requests_queued": 1, "inference_up": True, "slots_total": 4,
            "in_flight": 0, "admission_limit": 6}
    # Pre-Phase-6 top-level shape (the fast pool) + every pool under "pools".
    assert body["live"] == {**fast, "redis_degraded": False, "pools": {"fast": {**fast, "healthy": True}}}
    assert body["stats_available"] and body["window_min"] == 15 and len(body["minutes"]) == 15
    assert body["totals"]["admitted"] == 4 and body["totals"]["rejected"] == {"rpm": 1}
    assert body["totals"]["output_tokens"] == 12 and body["totals"]["input_tokens"] == 200
    rows = {r["user_id"]: r for r in body["users"]}
    assert rows["tina"]["requests"] == 3 and rows["tina"]["rejected"] == 1 and rows["tina"]["tier"] == "trial"
    assert rows["tina"]["remaining"]["requests"] == 0
    assert rows["alice"]["remaining"]["requests"] == 9
    assert metric_sum(capsys.readouterr().out, "AdminStatsRequests") == 1


async def test_admin_stats_inference_down_and_disabled(upstream, keys):
    import httpx

    upstream.get(INFERENCE_URL + "/metrics").mock(side_effect=httpx.ConnectError("down"))
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    async with running(app_with_redis(redis, keys, ADMIN_STATS_ENABLED="false")) as client:
        body = (await client.get("/v1/admin/stats", headers=bearer(ADMIN))).json()
    assert body["live"]["inference_up"] is False and body["live"]["slots_busy"] is None
    assert body["stats_enabled"] is False and body["stats_available"] is False and body["users"] == []


async def test_admin_stats_memory_backend(gateway, upstream, keys):
    """No Redis (tests, single task): the in-memory recorder still answers."""
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    upstream.get(INFERENCE_URL + "/metrics").respond(200, text="")
    async with gateway(AUTH_MODE="api_key", API_KEYS_FILE=keys) as client:
        await client.post("/v1/chat", json=BODY, headers=bearer(USER))
        body = (await client.get("/v1/admin/stats", headers=bearer(ADMIN))).json()
    assert body["totals"]["admitted"] == 1 and body["users"][0]["user_id"] == "alice"
    assert body["users"][0]["remaining"] is None  # limits off in BASE_ENV
