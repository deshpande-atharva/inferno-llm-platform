"""Phase 6: admission follows each pool's HEALTHY targets (elbv2
DescribeTargetHealth), not the static task count; a failed lookup falls back
to the MIN task count (under-admit is safe)."""

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from _gw import BASE_ENV, log_events, running, text_stream

pytestmark = pytest.mark.anyio

FAST_ARN = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/fast/abc"
SMART_ARN = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/smart/def"
SMART_URL = "http://inference-smart.test"


async def direct(fn, *args):
    return fn(*args)


class FakeElbv2:
    """describe_target_health with scripted target states (or an error)."""

    def __init__(self, states: dict[str, list[str]]):
        self.states = states
        self.error: Exception | None = None
        self.calls: list[str] = []

    def describe_target_health(self, TargetGroupArn: str):  # noqa: N803 (boto3 casing)
        self.calls.append(TargetGroupArn)
        if self.error is not None:
            raise self.error
        return {"TargetHealthDescriptions": [
            {"Target": {"Id": "10.0.0.{}".format(i), "Port": 8080}, "TargetHealth": {"State": st}}
            for i, st in enumerate(self.states[TargetGroupArn])]}


def make_pool(slots=4, count=3, min_count=1, buffer=2):
    from app.admission import InMemoryAdmissionCounter
    from app.pools import Pool, PoolSpec

    spec = PoolSpec("fast", "http://x", slots, count, 8192, buffer, FAST_ARN, min_count)
    return Pool(spec, InMemoryAdmissionCounter(spec.admission_limit))


def capacity(pool, client, min_count=1):
    from app.capacity import PoolCapacity, TargetHealthCapacity

    return PoolCapacity(pool, TargetHealthCapacity(client, FAST_ARN, to_thread=direct), min_count)


def test_limit_for():
    from app.capacity import limit_for

    assert limit_for(4, 3, 2) == 14
    assert limit_for(4, 0, 2) == 0  # nothing can serve: no queue either


async def test_counts_only_healthy_targets(capsys):
    """Scenario E: a task loading the model is RUNNING but its target is
    initial/unhealthy; it must not add slots."""
    client = FakeElbv2({FAST_ARN: ["healthy", "initial", "healthy", "unhealthy", "draining"]})
    pool = make_pool(slots=4, count=5)
    cap = capacity(pool, client)
    assert pool.admission.limit == 4 * 1 + 2  # startup: the min count until the first lookup
    assert await cap.refresh() == 4 * 2 + 2
    assert cap.targets == 2
    events = log_events(capsys.readouterr().out, "pool_capacity")
    assert events[-1]["targets"] == 2 and events[-1]["source"] == "target_health"


async def test_zero_healthy_targets_admits_nothing():
    pool = make_pool()
    cap = capacity(pool, FakeElbv2({FAST_ARN: ["initial"]}))
    assert await cap.refresh() == 0
    assert await pool.admission.try_acquire() is None


@pytest.mark.parametrize("error", [
    ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DescribeTargetHealth"),
    ClientError({"Error": {"Code": "Throttling", "Message": "slow down"}}, "DescribeTargetHealth"),
    EndpointConnectionError(endpoint_url="https://elasticloadbalancing.us-east-1.amazonaws.com"),
])
async def test_lookup_failure_falls_back_to_min_count(error, capsys):
    client = FakeElbv2({FAST_ARN: ["healthy"] * 5})
    pool = make_pool(slots=4, count=5)
    cap = capacity(pool, client, min_count=2)
    assert await cap.refresh() == 4 * 5 + 2
    client.error = error
    assert await cap.refresh() == 4 * 2 + 2  # min count, NOT the max / last known
    assert cap.targets is None
    out = capsys.readouterr().out
    assert log_events(out, "pool_capacity_failed")[0]["fallback_targets"] == 2


async def test_lower_limit_keeps_admitted_requests():
    client = FakeElbv2({FAST_ARN: ["healthy", "healthy"]})
    pool = make_pool(slots=1, buffer=0)
    cap = capacity(pool, client)
    await cap.refresh()
    leases = [await pool.admission.try_acquire() for _ in range(2)]
    assert all(leases)
    client.states[FAST_ARN] = ["healthy"]
    await cap.refresh()
    assert await pool.admission.in_flight() == 2  # nobody is cut off
    assert await pool.admission.try_acquire() is None
    await pool.admission.release(leases[0])
    await pool.admission.release(leases[1])
    assert await pool.admission.try_acquire() is not None


async def test_redis_counters_follow_the_limit():
    import fakeredis

    from app.admission import FailoverAdmissionCounter, LeaseRenewer, RedisLeaseAdmissionCounter
    from app.metrics import Metrics
    from app.redis_util import RedisHealth

    redis = fakeredis.FakeAsyncRedis()
    primary = RedisLeaseAdmissionCounter(redis, 6, LeaseRenewer(redis, 30))
    counter = FailoverAdmissionCounter(primary, RedisHealth(5, Metrics("t", enabled=False)), gateway_count=2)
    counter.set_limit(1)
    assert (counter.limit, primary.limit, counter.fallback_limit, counter.fallback.limit) == (1, 1, 1, 1)
    assert await counter.try_acquire() is not None and await counter.try_acquire() is None
    counter.set_limit(0)
    assert counter.fallback.limit == 0


async def test_app_polls_target_health_per_pool(upstream, capsys):
    """End to end: create_app with target group ARNs; the first lookup runs at
    startup; the smart pool with no healthy target is full -> fast answers."""
    from app.config import Settings
    from app.routes import create_app

    client = FakeElbv2({FAST_ARN: ["healthy", "healthy"], SMART_ARN: ["initial"]})
    env = {**BASE_ENV, "INFERENCE_URL_SMART": SMART_URL, "TARGET_GROUP_ARN_FAST": FAST_ARN,
           "TARGET_GROUP_ARN_SMART": SMART_ARN, "INFERENCE_COUNT": "1", "INFERENCE_MIN_COUNT": "1"}
    app = create_app(Settings.from_env(env), elbv2_client=client)
    for cap in app.state.capacities:
        cap.source._to_thread = direct
    upstream.post("http://inference.test/v1/chat/completions").mock(return_value=text_stream("ok", usage_tokens=1))
    async with running(app) as http:
        for cap in app.state.capacities:
            await cap.refresh()
        pools = app.state.pools
        assert pools["fast"].admission.limit == 4 * 2 + 2  # 2 healthy tasks, not INFERENCE_COUNT=1
        assert pools["smart"].admission.limit == 0
        resp = await http.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}],
                                                 "max_tokens": 8, "model": "smart"})
    assert resp.json()["model"] == "fast" and resp.json()["fallback"] is True
    assert set(client.calls) == {FAST_ARN, SMART_ARN}
    out = capsys.readouterr().out
    assert log_events(out, "pool_fallback")[0]["reason"] == "full"


def test_no_arn_means_no_polling():
    from app.config import Settings
    from app.routes import create_app

    app = create_app(Settings.from_env(dict(BASE_ENV)))
    assert app.state.capacities == []
    assert app.state.pools["fast"].admission.limit == 4 + 2
