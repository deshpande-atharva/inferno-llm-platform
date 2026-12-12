"""Phase 3b task 6/7: global admission in Redis, leak-proof leases, fallback.

Break Scenario H: a gateway task that dies mid-request never runs its release.
The naive INCR/DECR counter keeps that count forever; leases scored by expiry
disappear after lease_ttl_s because nobody renews them."""

import fakeredis
import httpx
import pytest

from _gw import BASE_ENV, CHAT_URL, emf_lines, log_events, metric_sum, running, text_stream
from app.admission import (
    ADMISSION_LEASES_KEY,
    FailoverAdmissionCounter,
    LeaseRenewer,
    RedisIncrAdmissionCounter,
    RedisLeaseAdmissionCounter,
)
from app.config import Settings
from app.metrics import Metrics
from app.redis_util import RedisHealth

pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def redis(server):
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


def lease_counter(redis, clock, limit=2, ttl=30.0):
    renewer = LeaseRenewer(redis, ttl, clock)
    return RedisLeaseAdmissionCounter(redis, limit, renewer, Metrics("t", True)), renewer


async def test_lease_limit_and_release(redis):
    clock = Clock()
    c, renewer = lease_counter(redis, clock)
    a, b = await c.try_acquire(), await c.try_acquire()
    assert a and b and a.backend == "redis_lease"
    assert await c.try_acquire() is None
    assert await c.in_flight() == 2
    await c.release(a)
    await c.release(a)  # idempotent
    assert await c.in_flight() == 1
    assert renewer.held() == 1
    assert await c.try_acquire() is not None


async def test_two_gateways_share_one_limit(redis):
    """The point of moving the counter to Redis: gateway_count > 1."""
    clock = Clock()
    gw1, _ = lease_counter(redis, clock, limit=3)
    gw2, _ = lease_counter(redis, clock, limit=3)
    got = [await gw1.try_acquire(), await gw2.try_acquire(), await gw1.try_acquire(), await gw2.try_acquire()]
    assert sum(1 for x in got if x) == 3


async def test_dead_task_leases_expire_after_ttl(redis, capsys):
    """Scenario H after: the dead task's leases go away by themselves."""
    clock = Clock()
    dead, _ = lease_counter(redis, clock, limit=2, ttl=30)
    assert await dead.try_acquire() and await dead.try_acquire()
    # The task is killed: no release, no renewals. A new task starts.
    fresh, _ = lease_counter(redis, clock, limit=2, ttl=30)
    clock.advance(29)
    assert await fresh.try_acquire() is None
    clock.advance(2)
    assert await fresh.try_acquire() is not None
    out = capsys.readouterr().out
    assert metric_sum(out, "AdmissionLeasesExpired") == 2
    assert log_events(out, "admission_leases_expired")[0]["expired"] == 2


async def test_renewal_keeps_long_requests_admitted(redis):
    """A 240 s stream (512 tokens at 2.7 tok/s + prefill, LOCAL) outlives a 30 s TTL."""
    clock = Clock()
    c, renewer = lease_counter(redis, clock, limit=1, ttl=30)
    lease = await c.try_acquire()
    other, _ = lease_counter(redis, clock, limit=1, ttl=30)
    for _ in range(24):
        clock.advance(10)
        assert await renewer.renew_once() == 1
        assert await other.try_acquire() is None
    await c.release(lease)
    assert await renewer.renew_once() == 0
    assert await other.try_acquire() is not None


async def test_renewal_does_not_resurrect_an_expired_lease(redis):
    clock = Clock()
    c, renewer = lease_counter(redis, clock, limit=1, ttl=30)
    await c.try_acquire()
    clock.advance(31)
    other, _ = lease_counter(redis, clock, limit=1, ttl=30)
    assert await other.try_acquire() is not None  # removed the expired lease
    await renewer.renew_once()  # ZADD XX: must not add it back
    assert await redis.zcard(ADMISSION_LEASES_KEY) == 1


async def test_naive_incr_counter_leaks_forever(redis):
    """Scenario H before: the count of a dead task never comes back."""
    dead = RedisIncrAdmissionCounter(redis, 2)
    assert await dead.try_acquire() and await dead.try_acquire()
    fresh = RedisIncrAdmissionCounter(redis, 2)
    assert await fresh.try_acquire() is None
    assert await fresh.in_flight() == 2  # stuck, with nothing running


async def test_incr_release_is_idempotent(redis):
    c = RedisIncrAdmissionCounter(redis, 1)
    lease = await c.try_acquire()
    await c.release(lease)
    await c.release(lease)
    assert await c.in_flight() == 0


# --------------------------------------------------------------- fallback
def failover(redis, gateway_count=2, limit=6):
    clock = Clock()
    mono = Clock(0.0)
    renewer = LeaseRenewer(redis, 30, clock)
    health = RedisHealth(5.0, Metrics("t", True), clock=mono)
    primary = RedisLeaseAdmissionCounter(redis, limit, renewer)
    return FailoverAdmissionCounter(primary, health, gateway_count), health, mono


async def test_fallback_limit_is_split_across_tasks(server, redis, capsys):
    c, health, _ = failover(redis, gateway_count=2, limit=6)
    server.connected = False
    leases = [await c.try_acquire() for _ in range(4)]
    assert [bool(x) for x in leases] == [True, True, True, False]  # ceil(6 / 2) = 3
    assert all(x.backend == "fallback" for x in leases[:3])
    assert health.degraded
    out = capsys.readouterr().out
    assert metric_sum(out, "RateLimiterDegraded") == 4
    assert len(log_events(out, "rate_limiter_degraded")) == 1


async def test_fallback_then_recovery(server, redis):
    c, health, mono = failover(redis, gateway_count=1, limit=2)
    server.connected = False
    fb = await c.try_acquire()
    assert fb.backend == "fallback"
    server.connected = True
    # still inside the 5 s retry window: Redis is not tried yet
    assert (await c.try_acquire()).backend == "fallback"
    mono.advance(5)
    lease = await c.try_acquire()
    assert lease.backend == "redis_lease"
    assert not health.degraded
    await c.release(fb)  # released where it was issued
    assert await c.fallback.in_flight() == 1
    await c.release(lease)
    assert await redis.zcard(ADMISSION_LEASES_KEY) == 0


async def test_release_failure_is_only_logged(server, redis, capsys):
    c, _, _ = failover(redis, gateway_count=1, limit=2)
    lease = await c.try_acquire()
    server.connected = False
    await c.release(lease)  # must not raise: the lease expires by itself
    assert log_events(capsys.readouterr().out, "admission_release_failed")


# ----------------------------------------------------------- through the app
def app_with_redis(monkeypatch, redis, **env):
    from app.routes import create_app

    full = {**BASE_ENV, "ADMISSION_COUNTER": "redis_lease", "INFERENCE_SLOTS": "1",
            "ADMISSION_QUEUE_BUFFER": "0", **env}
    return create_app(Settings.from_env(full), redis_client=redis)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "mock",
    [{"return_value": text_stream("ok")}, {"side_effect": httpx.ConnectError("down")}],
    ids=["ok", "connect-error"],
)
async def test_app_releases_redis_lease(monkeypatch, redis, upstream, stream, mock):
    upstream.post(CHAT_URL).mock(**mock)
    app = app_with_redis(monkeypatch, redis)
    async with running(app) as client:
        for _ in range(3):
            resp = await client.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}],
                                                       "max_tokens": 4, "stream": stream})
            assert resp.status_code != 429
    assert await redis.zcard(ADMISSION_LEASES_KEY) == 0
    assert app.state.renewer.held() == 0


async def test_app_redis_down_still_serves(monkeypatch, server, redis, upstream, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    server.connected = False
    app = app_with_redis(monkeypatch, redis)
    async with running(app) as client:
        resp = await client.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}],
                                                   "max_tokens": 4})
    assert resp.status_code == 200
    assert any("RateLimiterDegraded" in d for d in emf_lines(capsys.readouterr().out))


async def test_global_set_has_no_key_ttl_so_dead_leases_are_counted(redis, capsys):
    """Scenario H rerun regression: the renewer used to put a 31 s key TTL on
    the global set; with the only gateway dead, Redis dropped the whole key
    and AdmissionLeasesExpired stayed 0. Now the set never expires as a key,
    and the next acquire removes, counts and logs all 4 dead leases."""
    clock = Clock()
    dead, renewer = lease_counter(redis, clock, limit=4, ttl=30)
    for _ in range(4):
        assert await dead.try_acquire()
    clock.advance(10)
    assert await renewer.renew_once() == 4
    assert await redis.ttl(ADMISSION_LEASES_KEY) == -1  # no key TTL
    # the task dies; the next gateway starts and probes until the leases expire
    fresh, _ = lease_counter(redis, clock, limit=4, ttl=30)
    clock.advance(29)
    assert await fresh.try_acquire() is None
    clock.advance(2)
    assert await fresh.try_acquire() is not None
    out = capsys.readouterr().out
    assert metric_sum(out, "AdmissionLeasesExpired") == 4
    assert log_events(out, "admission_leases_expired")[0]["expired"] == 4


async def test_acquire_clears_a_ttl_left_by_an_older_gateway(redis):
    clock = Clock()
    c, _ = lease_counter(redis, clock, limit=4)
    await c.try_acquire()
    await redis.expire(ADMISSION_LEASES_KEY, 31)  # what the old renewer did
    await c.try_acquire()
    assert await redis.ttl(ADMISSION_LEASES_KEY) == -1


async def test_renewer_refreshes_key_ttl_only_for_user_sets(redis):
    clock = Clock()
    renewer = LeaseRenewer(redis, 30, clock)
    await redis.zadd("inferno:user:{u}:leases", {"m1": clock() + 30})
    await redis.zadd(ADMISSION_LEASES_KEY, {"m2": clock() + 30})
    renewer.add("inferno:user:{u}:leases", "m1", key_ttl=True)
    renewer.add(ADMISSION_LEASES_KEY, "m2")
    await renewer.renew_once()
    assert 0 < await redis.ttl("inferno:user:{u}:leases") <= 31
    assert await redis.ttl(ADMISSION_LEASES_KEY) == -1
