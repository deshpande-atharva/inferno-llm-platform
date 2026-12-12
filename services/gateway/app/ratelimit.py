"""Per-user rate limiting (Phase 3b): continuously refilling token buckets.

Course notes "Rate-limiting": like hosted LLM APIs, three buckets per user,
each refilled continuously up to its per-minute capacity (not reset each
minute): RPM (requests), ITPM (input tokens), OTPM (output tokens). Plus a
per-user concurrency cap, the fix for the overdraft gap (output is charged as
it streams, so without a cap one user could start N requests before any
output has been charged).

Charging, per request:
  check     concurrency < cap, RPM >= 1, ITPM >= the input ESTIMATE, OTPM > 0
            (max_tokens plays no part, as in hosted LLM APIs). If all pass:
            RPM -= 1, ITPM -= estimate, and a concurrency lease is taken, in
            ONE atomic step (one Lua script).
  stream    OTPM -= tokens every otpm_charge_every_n tokens as they are
            generated (thinking tokens included: they hold the slot too).
  settle    reconcile with llama-server's real usage: ITPM += estimate -
            prompt_tokens, OTPM += charged - completion_tokens; release the
            lease. Also used as the refund when admission rejects.

Buckets may go negative (debt): otpm_exhaustion_policy=finish lets an answer
finish past zero, and the next request is blocked until the balance is > 0
again. A request whose estimate is bigger than the whole ITPM bucket is
allowed only with a full bucket and leaves it in debt (otherwise it could
never run at all).

Implementations: InMemoryRateLimiter (tests, single task, no Redis) and
RedisRateLimiter (Lua scripts: every check is atomic across gateway tasks).
FailModeRateLimiter wraps the Redis one: Redis down -> ratelimit_fail_mode
open (no per-user limits) | closed (503). NoopRateLimiter: limits off.
"""

import json
import math
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from redis.asyncio import Redis

from app.admission import LeaseRenewer, lease_id
from app.metrics import log
from app.redis_util import KEY_PREFIX, REDIS_ERRORS, RedisHealth

LIMIT_NAMES = ("rpm", "itpm", "otpm", "concurrency")
TIERS = ("free", "pro", "admin", "grader", "trial")
# Tiers a RATE_LIMIT_TIERS JSON must define. Optional tiers (trial, Phase 5)
# fall back to DEFAULT_TIERS, so an older .env.local keeps starting.
REQUIRED_TIERS = ("free", "pro", "admin", "grader")
WINDOW_S = 60.0  # every bucket refills its full capacity in one minute

# SPEC rate_limit_tiers default. The numbers and the LOCAL measurements that
# back them are in docs/REFERENCE_SPEC.md (Phase 3b). Keep in sync with
# cdk/stack.py DEFAULTS["rate_limit_tiers"] (tests/test_ratelimit_spec.py).
DEFAULT_TIERS: dict[str, dict[str, int]] = {
    "free": {"rpm": 10, "itpm": 2000, "otpm": 400, "concurrency": 2},
    "pro": {"rpm": 30, "itpm": 8000, "otpm": 1600, "concurrency": 4},
    "admin": {"rpm": 60, "itpm": 16000, "otpm": 3200, "concurrency": 4},
    "grader": {"rpm": 1200, "itpm": 100000, "otpm": 100000, "concurrency": 256},
    # Phase 5: a sign-up trial (dev issuer user "trial", Cognito group tier-trial).
    # rpm 3 makes the UI's 429 countdown reachable in the end-to-end test.
    "trial": {"rpm": 3, "itpm": 2000, "otpm": 400, "concurrency": 1},
}
DEFAULT_TIERS_JSON = json.dumps(DEFAULT_TIERS, separators=(",", ":"))


@dataclass(frozen=True)
class Limits:
    rpm: int
    itpm: int
    otpm: int
    concurrency: int

    @classmethod
    def from_mapping(cls, values: Mapping[str, object], where: str) -> "Limits":
        missing = [n for n in LIMIT_NAMES if n not in values]
        if missing:
            raise ValueError("{}: missing {}".format(where, missing))
        parsed = {}
        for name in LIMIT_NAMES:
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("{}.{} must be an integer >= 1, got {!r}".format(where, name, value))
            parsed[name] = value
        return cls(**parsed)

    def with_overrides(self, overrides: Mapping[str, int]) -> "Limits":
        if not overrides:
            return self
        values = {n: getattr(self, n) for n in LIMIT_NAMES}
        values.update({k: v for k, v in overrides.items() if k in LIMIT_NAMES})
        return Limits.from_mapping(values, "key limits")


def parse_tiers(text: str) -> dict[str, Limits]:
    """SPEC rate_limit_tiers: JSON {tier: {rpm, itpm, otpm, concurrency}}.
    Empty -> DEFAULT_TIERS. Every tier in REQUIRED_TIERS must be present;
    a missing optional tier (trial) takes its DEFAULT_TIERS limits."""
    doc = json.loads(text) if text and text.strip() else DEFAULT_TIERS
    if not isinstance(doc, dict):
        raise ValueError("RATE_LIMIT_TIERS must be a JSON object")
    doc = {**{t: DEFAULT_TIERS[t] for t in TIERS if t not in REQUIRED_TIERS}, **doc}
    missing = [t for t in REQUIRED_TIERS if t not in doc]
    if missing:
        raise ValueError("RATE_LIMIT_TIERS is missing tiers {}".format(missing))
    return {name: Limits.from_mapping(values, "RATE_LIMIT_TIERS." + name) for name, values in doc.items()}


@dataclass
class Decision:
    allowed: bool
    limits: Limits
    limit: str | None = None  # which limit was hit: rpm | itpm | otpm | concurrency | unavailable
    retry_after_s: int = 0
    remaining: dict[str, int] = field(default_factory=dict)
    lease: str | None = None  # the user's concurrency lease
    degraded: bool = False  # decided without Redis (fail open)


def refill(tokens: float, cap: int, elapsed_s: float) -> float:
    return min(float(cap), tokens + max(0.0, elapsed_s) * cap / WINDOW_S)


def seconds_until(tokens: float, needed: float, cap: int) -> int:
    """Whole seconds until the bucket holds `needed` (>= 1 s)."""
    deficit = needed - tokens
    return max(1, math.ceil(deficit * WINDOW_S / cap))


def first_failure(held: int, buckets: tuple[float, float, float], limits: Limits, need: int) -> str | None:
    """The order matters only for which limit the 429 names; the cheapest
    to explain first."""
    rpm, itpm, otpm = buckets
    if held >= limits.concurrency:
        return "concurrency"
    if rpm < 1:
        return "rpm"
    if itpm < min(need, limits.itpm):
        return "itpm"
    if otpm <= 0:
        return "otpm"
    return None


def make_decision(status: str | None, buckets: tuple[float, float, float], held: int, limits: Limits,
                  need: int, concurrency_retry_s: int, lease: str | None) -> Decision:
    rpm, itpm, otpm = buckets
    remaining = {
        "requests": max(0, math.floor(rpm)),
        "input_tokens": max(0, math.floor(itpm)),
        "output_tokens": max(0, math.floor(otpm)),
        "concurrency": max(0, limits.concurrency - held),
    }
    if status is None:
        return Decision(True, limits, remaining=remaining, lease=lease)
    retry = {
        "concurrency": concurrency_retry_s,
        "rpm": seconds_until(rpm, 1, limits.rpm),
        "itpm": seconds_until(itpm, min(need, limits.itpm), limits.itpm),
        # OTPM must be strictly positive: wait until it reaches about 1 token.
        "otpm": seconds_until(otpm, 1, limits.otpm),
    }[status]
    return Decision(False, limits, limit=status, retry_after_s=retry, remaining=remaining)


class RateLimiter(ABC):
    enabled = True

    @abstractmethod
    async def check(self, user_id: str, limits: Limits, input_tokens: int) -> Decision: ...

    @abstractmethod
    async def charge_output(self, user_id: str, limits: Limits, tokens: int) -> float:
        """Charge streamed output; returns the OTPM balance after the charge."""

    async def peek(self, user_id: str, limits: Limits) -> dict[str, int] | None:
        """What is left right now, charging nothing (GET /v1/me, admin stats).
        None when unknown (limits off, Redis down)."""
        return None

    @abstractmethod
    async def settle(self, user_id: str, decision: Decision, input_delta: int, output_delta: int) -> float:
        """Adjust ITPM/OTPM by the deltas (negative = refund, capped at the
        bucket size) and release the lease. Returns the OTPM balance."""


class NoopRateLimiter(RateLimiter):
    """rate_limit_enabled=false: everything allowed, nothing charged."""

    enabled = False

    async def check(self, user_id: str, limits: Limits, input_tokens: int) -> Decision:
        return Decision(True, limits)

    async def charge_output(self, user_id: str, limits: Limits, tokens: int) -> float:
        return math.inf

    async def settle(self, user_id: str, decision: Decision, input_delta: int, output_delta: int) -> float:
        return math.inf


class InMemoryRateLimiter(RateLimiter):
    """Same math as the Lua scripts, in one process (tests, no-Redis runs)."""

    def __init__(self, concurrency_retry_s: int, clock: Callable[[], float] = time.time):
        self.concurrency_retry_s = concurrency_retry_s
        self.clock = clock
        self._buckets: dict[str, list[float]] = {}  # user -> [rpm, itpm, otpm, ts]
        self._leases: dict[str, set[str]] = {}

    def _refilled(self, user_id: str, limits: Limits) -> list[float]:
        now = self.clock()
        b = self._buckets.get(user_id)
        if b is None:
            b = [float(limits.rpm), float(limits.itpm), float(limits.otpm), now]
        elapsed = now - b[3]
        b = [refill(b[0], limits.rpm, elapsed), refill(b[1], limits.itpm, elapsed),
             refill(b[2], limits.otpm, elapsed), now]
        self._buckets[user_id] = b
        return b

    async def check(self, user_id: str, limits: Limits, input_tokens: int) -> Decision:
        b = self._refilled(user_id, limits)
        leases = self._leases.setdefault(user_id, set())
        status = first_failure(len(leases), (b[0], b[1], b[2]), limits, input_tokens)
        lease = None
        if status is None:
            b[0] -= 1
            b[1] -= input_tokens
            lease = lease_id()
            leases.add(lease)
        return make_decision(status, (b[0], b[1], b[2]), len(leases), limits, input_tokens,
                             self.concurrency_retry_s, lease)

    async def charge_output(self, user_id: str, limits: Limits, tokens: int) -> float:
        b = self._refilled(user_id, limits)
        b[2] -= tokens
        return b[2]

    async def peek(self, user_id: str, limits: Limits) -> dict[str, int] | None:
        b = self._refilled(user_id, limits)
        return make_decision(None, (b[0], b[1], b[2]), len(self._leases.get(user_id, ())), limits, 0,
                             self.concurrency_retry_s, None).remaining

    async def settle(self, user_id: str, decision: Decision, input_delta: int, output_delta: int) -> float:
        limits = decision.limits
        b = self._refilled(user_id, limits)
        b[1] = min(float(limits.itpm), b[1] - input_delta)
        b[2] = min(float(limits.otpm), b[2] - output_delta)
        if decision.lease:
            self._leases.get(user_id, set()).discard(decision.lease)
        return b[2]


# ------------------------------------------------------------------ Redis
# Shared Lua prologue: refill the user's three buckets to `now`.
# KEYS[1] bucket hash {rpm, itpm, otpm, ts}; ARGV[1] now, ARGV[2..4] capacities.
_REFILL_LUA = """
local now = tonumber(ARGV[1])
local caps = {tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])}
local v = redis.call('HMGET', KEYS[1], 'rpm', 'itpm', 'otpm', 'ts')
local el = now - (tonumber(v[4]) or now)
if el < 0 then el = 0 end
local b = {}
for i = 1, 3 do
  local t = tonumber(v[i])
  if t == nil then t = caps[i] end
  t = t + el * caps[i] / 60
  if t > caps[i] then t = caps[i] end
  b[i] = t
end
"""

# Save the buckets; the key expires when every bucket would be full again
# (an absent key reads as full), so idle users and spoofed IDs cost no memory.
_SAVE_LUA = """
redis.call('HSET', KEYS[1], 'rpm', tostring(b[1]), 'itpm', tostring(b[2]), 'otpm', tostring(b[3]),
           'ts', tostring(now))
local full = 0
for i = 1, 3 do
  local s = (caps[i] - b[i]) * 60 / caps[i]
  if s > full then full = s end
end
redis.call('EXPIRE', KEYS[1], math.ceil(full) + 1)
"""

# KEYS[2] the user's lease zset. ARGV[5] concurrency cap, ARGV[6] input
# estimate, ARGV[7] lease id, ARGV[8] lease expiry, ARGV[9] zset ttl.
# Returns {status, rpm, itpm, otpm, held}.
CHECK_LUA = _REFILL_LUA + """
local conc = tonumber(ARGV[5])
local need = tonumber(ARGV[6])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
local held = redis.call('ZCARD', KEYS[2])
local status = 'ok'
if held >= conc then status = 'concurrency'
elseif b[1] < 1 then status = 'rpm'
elseif b[2] < math.min(need, caps[2]) then status = 'itpm'
elseif b[3] <= 0 then status = 'otpm'
end
if status == 'ok' then
  b[1] = b[1] - 1
  b[2] = b[2] - need
  redis.call('ZADD', KEYS[2], ARGV[8], ARGV[7])
  redis.call('EXPIRE', KEYS[2], ARGV[9])
  held = held + 1
end
""" + _SAVE_LUA + """
return {status, tostring(b[1]), tostring(b[2]), tostring(b[3]), held}
"""

# ARGV[5] input delta, ARGV[6] output delta (negative = refund, capped at the
# bucket size), ARGV[7] lease to release ('' = none). Returns the OTPM balance.
SETTLE_LUA = _REFILL_LUA + """
b[2] = math.min(caps[2], b[2] - tonumber(ARGV[5]))
b[3] = math.min(caps[3], b[3] - tonumber(ARGV[6]))
if ARGV[7] ~= '' then redis.call('ZREM', KEYS[2], ARGV[7]) end
""" + _SAVE_LUA + """
return tostring(b[3])
"""


# Read-only: refill to now and count live leases; nothing is written.
# ARGV[5] now (lease scores are expiry times). Returns {rpm, itpm, otpm, held}.
PEEK_LUA = _REFILL_LUA + """
local held = redis.call('ZCOUNT', KEYS[2], '(' .. ARGV[5], '+inf')
return {tostring(b[1]), tostring(b[2]), tostring(b[3]), held}
"""


def user_keys(user_id: str) -> list[str]:
    # The {hash tag} keeps both keys in one slot (multi-key Lua on a cluster).
    return [KEY_PREFIX + "user:{" + user_id + "}:bucket", KEY_PREFIX + "user:{" + user_id + "}:leases"]


class RedisRateLimiter(RateLimiter):
    def __init__(self, redis: Redis, renewer: LeaseRenewer, concurrency_retry_s: int):
        self.redis = redis
        self.renewer = renewer
        self.concurrency_retry_s = concurrency_retry_s
        self._check = redis.register_script(CHECK_LUA)
        self._settle = redis.register_script(SETTLE_LUA)
        self._peek = redis.register_script(PEEK_LUA)

    def _caps(self, limits: Limits) -> list:
        return [self.renewer.clock(), limits.rpm, limits.itpm, limits.otpm]

    async def check(self, user_id: str, limits: Limits, input_tokens: int) -> Decision:
        keys = user_keys(user_id)
        member = lease_id()
        ttl = self.renewer.key_ttl()
        status, rpm, itpm, otpm, held = await self._check(
            keys=keys,
            args=self._caps(limits) + [limits.concurrency, input_tokens, member, self.renewer.expiry(), ttl],
        )
        failed = None if status == "ok" else str(status)
        if failed is None:
            self.renewer.add(keys[1], member, key_ttl=True)
        return make_decision(failed, (float(rpm), float(itpm), float(otpm)), int(held), limits,
                             input_tokens, self.concurrency_retry_s, member if failed is None else None)

    async def charge_output(self, user_id: str, limits: Limits, tokens: int) -> float:
        out = await self._settle(keys=user_keys(user_id), args=self._caps(limits) + [0, tokens, ""])
        return float(out)

    async def peek(self, user_id: str, limits: Limits) -> dict[str, int] | None:
        now = self.renewer.clock()
        rpm, itpm, otpm, held = await self._peek(keys=user_keys(user_id), args=self._caps(limits) + [now])
        return make_decision(None, (float(rpm), float(itpm), float(otpm)), int(held), limits, 0,
                             self.concurrency_retry_s, None).remaining

    async def settle(self, user_id: str, decision: Decision, input_delta: int, output_delta: int) -> float:
        keys = user_keys(user_id)
        if decision.lease:
            self.renewer.discard(keys[1], decision.lease)
        out = await self._settle(
            keys=keys, args=self._caps(decision.limits) + [input_delta, output_delta, decision.lease or ""])
        return float(out)


class FailModeRateLimiter(RateLimiter):
    """Redis down: ratelimit_fail_mode open -> allow without per-user limits
    (global admission still protects llama-server) | closed -> refuse (503).
    Shares the circuit breaker with admission control."""

    def __init__(self, inner: RateLimiter, health: RedisHealth, fail_mode: str, retry_s: int):
        self.inner = inner
        self.health = health
        self.fail_mode = fail_mode
        self.retry_s = retry_s

    def _degraded(self, limits: Limits) -> Decision:
        self.health.note_degraded_request("ratelimit")
        if self.fail_mode == "open":
            return Decision(True, limits, degraded=True)
        return Decision(False, limits, limit="unavailable", retry_after_s=self.retry_s, degraded=True)

    async def check(self, user_id: str, limits: Limits, input_tokens: int) -> Decision:
        if not self.health.available():
            return self._degraded(limits)
        try:
            decision = await self.inner.check(user_id, limits, input_tokens)
        except REDIS_ERRORS as exc:
            self.health.failed("ratelimit_check", exc)
            return self._degraded(limits)
        self.health.ok()
        return decision

    async def peek(self, user_id: str, limits: Limits) -> dict[str, int] | None:
        if not self.health.available():
            return None
        try:
            return await self.inner.peek(user_id, limits)
        except REDIS_ERRORS as exc:
            self.health.failed("ratelimit_peek", exc)
            return None

    async def charge_output(self, user_id: str, limits: Limits, tokens: int) -> float:
        if not self.health.available():
            return math.inf
        try:
            return await self.inner.charge_output(user_id, limits, tokens)
        except REDIS_ERRORS as exc:
            self.health.failed("ratelimit_charge", exc)
            return math.inf

    async def settle(self, user_id: str, decision: Decision, input_delta: int, output_delta: int) -> float:
        if decision.degraded:
            return math.inf
        try:
            return await self.inner.settle(user_id, decision, input_delta, output_delta)
        except REDIS_ERRORS as exc:
            # The lease expires by itself; this request's reconciliation is lost.
            self.health.failed("ratelimit_settle", exc)
            log(event="ratelimit_settle_failed", user_id=user_id, error=type(exc).__name__)
            return math.inf


class OutputMeter:
    """Charges streamed output every `every_n` tokens (one Redis round trip
    per batch, not per token). Returns False from add() when the stream must
    be cut (otpm_exhaustion_policy=cut and the OTPM bucket is empty)."""

    def __init__(self, limiter: RateLimiter, user_id: str, limits: Limits, every_n: int, policy: str):
        self.limiter = limiter
        self.user_id = user_id
        self.limits = limits
        self.every_n = every_n
        self.policy = policy
        self.charged = 0
        self.pending = 0
        self.exhausted = False
        self.balance = math.inf
        self.calls = 0
        self.seconds = 0.0  # time spent charging (the Redis round trips)

    async def add(self, tokens: int = 1) -> bool:
        self.pending += tokens
        if self.pending < self.every_n:
            return True
        batch, self.pending = self.pending, 0
        start = time.perf_counter()
        self.balance = await self.limiter.charge_output(self.user_id, self.limits, batch)
        self.seconds += time.perf_counter() - start
        self.calls += 1
        self.charged += batch
        if self.balance <= 0:
            self.exhausted = True
            return self.policy != "cut"
        return True
