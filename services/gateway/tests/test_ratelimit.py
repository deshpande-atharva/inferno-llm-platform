"""Phase 3b tasks 1-5, 7, 9: token-bucket math, concurrency, debt, leases,
fail open / closed. Every behavior test runs against BOTH implementations
(in-memory and Redis + Lua via fakeredis), so the two cannot drift apart."""

import fakeredis
import pytest

from app.admission import LeaseRenewer
from app.metrics import Metrics
from app.ratelimit import (
    DEFAULT_TIERS,
    FailModeRateLimiter,
    InMemoryRateLimiter,
    Limits,
    OutputMeter,
    RedisRateLimiter,
    parse_tiers,
    user_keys,
)
from app.redis_util import RedisHealth

pytestmark = pytest.mark.anyio

FREE = Limits(rpm=10, itpm=2000, otpm=400, concurrency=2)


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


@pytest.fixture(params=["memory", "redis"])
def lim(request, redis):
    clock = Clock()
    if request.param == "memory":
        return InMemoryRateLimiter(20, clock), clock
    return RedisRateLimiter(redis, LeaseRenewer(redis, 30, clock), 20), clock


async def test_new_user_starts_full(lim):
    rl, _ = lim
    d = await rl.check("u", FREE, 100)
    assert d.allowed and d.lease
    assert d.remaining == {"requests": 9, "input_tokens": 1900, "output_tokens": 400, "concurrency": 1}


async def test_rpm_refills_continuously(lim):
    rl, clock = lim
    for _ in range(10):
        d = await rl.check("u", FREE, 1)
        await rl.settle("u", d, 0, 0)
    d = await rl.check("u", FREE, 1)
    assert not d.allowed and d.limit == "rpm"
    assert d.retry_after_s == 6  # 10 per minute = one every 6 s
    clock.advance(6)
    assert (await rl.check("u", FREE, 1)).allowed


async def test_itpm_estimate_and_retry_after(lim):
    rl, clock = lim
    d = await rl.check("u", FREE, 1500)
    await rl.settle("u", d, 0, 0)
    d = await rl.check("u", FREE, 1500)
    assert d.limit == "itpm"
    assert d.retry_after_s == 30  # needs 1,000 more at 2,000/min
    clock.advance(30)
    assert (await rl.check("u", FREE, 1500)).allowed


async def test_refill_never_exceeds_capacity(lim):
    rl, clock = lim
    d = await rl.check("u", FREE, 100)
    await rl.settle("u", d, 0, 0)
    clock.advance(3600)
    d = await rl.check("u", FREE, 0)
    assert d.remaining["input_tokens"] == 2000
    assert d.remaining["requests"] == 9


async def test_concurrency_cap_and_release(lim):
    """Course design point 1: the cap closes the overdraft gap."""
    rl, _ = lim
    a, b = await rl.check("u", FREE, 1), await rl.check("u", FREE, 1)
    assert a.allowed and b.allowed
    c = await rl.check("u", FREE, 1)
    assert not c.allowed and c.limit == "concurrency" and c.retry_after_s == 20
    await rl.settle("u", a, 0, 0)
    assert (await rl.check("u", FREE, 1)).allowed


async def test_users_are_independent(lim):
    rl, _ = lim
    await rl.check("u", FREE, 1)
    await rl.check("u", FREE, 1)
    assert (await rl.check("v", FREE, 1)).allowed


async def test_otpm_debt_blocks_next_request(lim):
    """Course design point 2, policy finish: the answer ends in debt; the next
    request waits until the balance is positive again."""
    rl, clock = lim
    d = await rl.check("u", FREE, 10)
    assert await rl.charge_output("u", FREE, 512) == pytest.approx(-112)
    await rl.settle("u", d, 0, 88)  # usage said 600 in total
    blocked = await rl.check("u", FREE, 10)
    assert blocked.limit == "otpm"
    assert blocked.retry_after_s == 31  # from -200 to +1 at 400/min = 30.15 s
    clock.advance(31)
    assert (await rl.check("u", FREE, 10)).allowed


async def test_settle_reconciles_both_ways_and_caps_refunds(lim):
    rl, _ = lim
    d = await rl.check("u", FREE, 100)
    await rl.settle("u", d, 50, 0)  # real prompt 150: charge 50 more
    d = await rl.check("u", FREE, 0)
    assert d.remaining["input_tokens"] == 1850
    await rl.settle("u", d, -5000, -5000)  # a refund cannot overfill
    d = await rl.check("u", FREE, 0)
    assert d.remaining["input_tokens"] == 2000
    assert d.remaining["output_tokens"] == 400


async def test_digit_heavy_undercount_is_settled(lim):
    """Appendix B: estimate 691, real ~1,560 (2.1x). Without settling, a
    digit-heavy user would get twice their ITPM."""
    rl, _ = lim
    d = await rl.check("u", FREE, 691)
    await rl.settle("u", d, 1560 - 691, 0)
    d = await rl.check("u", FREE, 0)
    assert d.remaining["input_tokens"] == 2000 - 1560


async def test_request_bigger_than_bucket_runs_only_when_full(lim):
    rl, _ = lim
    big = Limits(rpm=10, itpm=1000, otpm=400, concurrency=2)
    d = await rl.check("u", big, 1500)
    assert d.allowed and d.remaining["input_tokens"] == 0  # balance -500
    await rl.settle("u", d, 0, 0)
    assert (await rl.check("u", big, 1500)).limit == "itpm"


async def test_charge_output_returns_balance(lim):
    rl, clock = lim
    await rl.check("u", FREE, 1)
    assert await rl.charge_output("u", FREE, 16) == pytest.approx(384)
    clock.advance(1.5)  # +10 tokens at 400/min
    assert await rl.charge_output("u", FREE, 16) == pytest.approx(378)


# --------------------------------------------------------------- Redis only
def redis_limiter(redis, clock):
    return RedisRateLimiter(redis, LeaseRenewer(redis, 30, clock), 20)


async def test_two_gateways_share_user_limits(redis):
    clock = Clock()
    gw1, gw2 = redis_limiter(redis, clock), redis_limiter(redis, clock)
    assert (await gw1.check("u", FREE, 1)).allowed
    assert (await gw2.check("u", FREE, 1)).allowed
    assert (await gw1.check("u", FREE, 1)).limit == "concurrency"


async def test_user_leases_of_a_dead_task_expire(redis):
    clock = Clock()
    dead = redis_limiter(redis, clock)
    await dead.check("u", FREE, 1)
    await dead.check("u", FREE, 1)
    fresh = redis_limiter(redis, clock)
    assert (await fresh.check("u", FREE, 1)).limit == "concurrency"
    clock.advance(31)
    assert (await fresh.check("u", FREE, 1)).allowed


async def test_idle_and_spoofed_users_cost_no_memory(redis):
    """Scenario G: thousands of fresh user_ids; each key expires once it would be full again."""
    clock = Clock()
    rl = redis_limiter(redis, clock)
    d = await rl.check("spoof-1", FREE, 100)
    bucket, leases = user_keys("spoof-1")
    assert 0 < await redis.ttl(leases) <= 31  # while the request runs
    await rl.settle("spoof-1", d, 0, 0)
    assert await redis.exists(leases) == 0  # an empty set is deleted
    assert 0 < await redis.ttl(bucket) <= 7  # 1 of 10 RPM back in 6 s


async def test_bucket_ttl_covers_debt(redis):
    clock = Clock()
    rl = redis_limiter(redis, clock)
    d = await rl.check("u", FREE, 1)
    await rl.settle("u", d, 0, 1000)  # otpm -600: 1,000 tokens to refill at 400/min
    assert await redis.ttl(user_keys("u")[0]) == 151


# --------------------------------------------------------------- fail modes
def fail_mode(redis, mode):
    clock = Clock()
    health = RedisHealth(5, Metrics("t", True), clock=Clock(0))
    return FailModeRateLimiter(redis_limiter(redis, clock), health, mode, 5), health


@pytest.mark.parametrize("mode,allowed", [("open", True), ("closed", False)])
async def test_redis_down(server, redis, mode, allowed, capsys):
    rl, health = fail_mode(redis, mode)
    server.connected = False
    d = await rl.check("u", FREE, 1)
    assert d.allowed is allowed and d.degraded
    if not allowed:
        assert d.limit == "unavailable" and d.retry_after_s == 5
    assert health.degraded
    assert await rl.charge_output("u", FREE, 16) == float("inf")  # never cut while degraded
    assert "RateLimiterDegraded" in capsys.readouterr().out


async def test_settle_failure_does_not_raise(server, redis):
    rl, _ = fail_mode(redis, "open")
    d = await rl.check("u", FREE, 1)
    server.connected = False
    assert await rl.settle("u", d, 0, 0) == float("inf")


# --------------------------------------------------------------- meter
async def test_meter_batches_round_trips():
    clock = Clock()
    rl = InMemoryRateLimiter(20, clock)
    await rl.check("u", FREE, 1)
    calls = []
    real = rl.charge_output

    async def counting(*a):
        calls.append(a)
        return await real(*a)

    rl.charge_output = counting
    meter = OutputMeter(rl, "u", FREE, every_n=16, policy="finish")
    for _ in range(40):
        assert await meter.add(1)
    assert len(calls) == 2 and meter.charged == 32 and meter.pending == 8


@pytest.mark.parametrize("policy,keeps_going", [("finish", True), ("cut", False)])
async def test_meter_policy_at_zero(policy, keeps_going):
    rl = InMemoryRateLimiter(20, Clock())
    small = Limits(rpm=10, itpm=2000, otpm=20, concurrency=2)
    await rl.check("u", small, 1)
    meter = OutputMeter(rl, "u", small, every_n=10, policy=policy)
    results = [await meter.add(1) for _ in range(20)]
    assert results[-1] is keeps_going
    assert meter.exhausted


# --------------------------------------------------------------- tiers SPEC
def test_default_tiers_parse():
    tiers = parse_tiers("")
    assert set(tiers) == set(DEFAULT_TIERS)
    assert tiers["free"] == FREE


@pytest.mark.parametrize("text", [
    '{"free": {"rpm": 1, "itpm": 1, "otpm": 1, "concurrency": 1}}',  # tiers missing
    '{"free": {"rpm": 0, "itpm": 1, "otpm": 1, "concurrency": 1}, "pro": {}, "admin": {}, "grader": {}}',
    "[1, 2]",
])
def test_bad_tiers_fail_at_startup(text):
    with pytest.raises(ValueError):
        parse_tiers(text)


def test_key_overrides():
    assert FREE.with_overrides({"otpm": 800}).otpm == 800
    with pytest.raises(ValueError):
        FREE.with_overrides({"otpm": 0})


async def test_peek_charges_nothing(lim):
    """Phase 5 (GET /v1/me): what is left, read-only; same numbers in memory and Redis."""
    rl, clock = lim
    assert await rl.peek("u", FREE) == {"requests": 10, "input_tokens": 2000, "output_tokens": 400,
                                        "concurrency": 2}
    d = await rl.check("u", FREE, 100)
    for _ in range(3):
        assert await rl.peek("u", FREE) == {"requests": 9, "input_tokens": 1900, "output_tokens": 400,
                                            "concurrency": 1}
    await rl.settle("u", d, 0, 50)
    clock.advance(6)  # one request refilled (10 / min), 40 output tokens refilled
    assert await rl.peek("u", FREE) == {"requests": 10, "input_tokens": 2000, "output_tokens": 390,
                                        "concurrency": 2}


def test_trial_tier_optional_in_old_json():
    """An older RATE_LIMIT_TIERS without "trial" still starts; trial takes its default."""
    import json

    from app.ratelimit import DEFAULT_TIERS, parse_tiers

    old = {k: v for k, v in DEFAULT_TIERS.items() if k != "trial"}
    tiers = parse_tiers(json.dumps(old))
    t = tiers["trial"]  # fields, not ==: the gateway tests re-import app.* per test
    assert (t.rpm, t.itpm, t.otpm, t.concurrency) == (3, 2000, 400, 1)
    with pytest.raises(ValueError, match="free"):
        parse_tiers(json.dumps({k: v for k, v in old.items() if k != "free"}))
