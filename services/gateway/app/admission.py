"""Global admission control (Phase 3a, moved to Redis in Phase 3b).

The gateway admits at most `limit` requests at once, where
limit = inference_slots x inference_count + admission_queue_buffer.
Anything over the limit gets an immediate 429 instead of joining an invisible
queue inside llama-server (Break Scenario A: requests did not get slower, they
waited longer to start, until the ALB returned 504 at 60 s).

SPEC admission_counter picks the counter:

  memory       InMemoryAdmissionCounter: one per gateway task. Correct with
               gateway_count=1 only: N tasks would each admit the full limit.
  redis_incr   RedisIncrAdmissionCounter: the NAIVE shared counter (INCR on
               acquire, DECR on release). Correct across tasks, but a task
               that dies mid-request never runs its DECR: the count leaks and
               capacity disappears for good (Break Scenario H "before").
  redis_lease  RedisLeaseAdmissionCounter: a sorted set of leases scored by
               expiry time. Expired leases are removed on every acquire, and
               every live request's lease is renewed every lease_renew_s
               (LeaseRenewer), so a dead task's leases vanish within
               lease_ttl_s while long streams stay admitted (Scenario H "after").

Both Redis counters run inside FailoverAdmissionCounter: when Redis does not
answer, admission falls back to a per-task in-memory counter with
limit = ceil(limit / gateway_count), so N tasks together still admit about
the global limit (they cannot coordinate without Redis).
"""

import itertools
import math
import os
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field

from redis.asyncio import Redis

from app.metrics import Metrics, log
from app.redis_util import KEY_PREFIX, REDIS_ERRORS, RedisHealth

ADMISSION_LEASES_KEY = KEY_PREFIX + "admission:leases"
ADMISSION_COUNT_KEY = KEY_PREFIX + "admission:count"

# KEYS[1] lease zset; ARGV now, limit, expiry, lease_id.
# Returns {admitted 0|1, in_flight, expired_removed}.
ACQUIRE_LEASE_LUA = """
local expired = redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
local n = redis.call('ZCARD', KEYS[1])
if n >= tonumber(ARGV[2]) then
  return {0, n, expired}
end
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
-- The global set never carries a key TTL: if it expired as a whole, the leases
-- of a dead task would vanish uncounted (no AdmissionLeasesExpired; Scenario H
-- rerun). PERSIST also clears a TTL left by an older gateway version.
redis.call('PERSIST', KEYS[1])
return {1, n + 1, expired}
"""

# KEYS[1] counter; ARGV limit. Returns {admitted 0|1, count}.
ACQUIRE_INCR_LUA = """
local n = redis.call('INCR', KEYS[1])
if n > tonumber(ARGV[1]) then
  redis.call('DECR', KEYS[1])
  return {0, n - 1}
end
return {1, n}
"""


def lease_id() -> str:
    """Hostname prefix: in Redis you can see which task holds a lease."""
    return "{}-{}".format(os.environ.get("HOSTNAME", "gw"), uuid.uuid4().hex[:12])


@dataclass
class Lease:
    lease_id: str
    released: bool = field(default=False)
    backend: str = "memory"  # memory | redis_incr | redis_lease | fallback


class AdmissionCounter(ABC):
    """try_acquire() returns a Lease or None (over the limit). release() is
    idempotent, so every exit path can call it from a finally block."""

    limit: int

    @abstractmethod
    async def try_acquire(self) -> Lease | None: ...

    @abstractmethod
    async def release(self, lease: Lease) -> None: ...

    @abstractmethod
    async def in_flight(self) -> int: ...

    def set_limit(self, limit: int) -> None:
        """Phase 6: the limit follows the pool's healthy targets (app/capacity.py).
        0 = admit nothing (no target can serve). Requests already admitted keep
        their leases; a lower limit only stops new admissions."""
        self.limit = max(0, limit)


class InMemoryAdmissionCounter(AdmissionCounter):
    """Single-process counter. One uvicorn worker per task (course convention)
    and a single event loop, so no lock is needed: there is no await between
    the check and the increment."""

    def __init__(self, limit: int, backend: str = "memory"):
        if limit < 1:
            raise ValueError("admission limit must be >= 1, got {}".format(limit))
        self.limit = limit
        self.backend = backend
        self._active: set[str] = set()
        self._ids = itertools.count(1)

    async def try_acquire(self) -> Lease | None:
        if len(self._active) >= self.limit:
            return None
        lease = Lease("local-{}".format(next(self._ids)), backend=self.backend)
        self._active.add(lease.lease_id)
        return lease

    async def release(self, lease: Lease) -> None:
        if lease.released:
            return
        lease.released = True
        self._active.discard(lease.lease_id)

    async def in_flight(self) -> int:
        return len(self._active)


class LeaseRenewer:
    """Keeps this task's live leases from expiring: every lease_renew_s ONE
    pipelined round trip pushes every held lease's expiry to now + ttl
    (ZADD XX: a lease that already expired and was removed is NOT re-added).
    A task that dies stops renewing, so its leases expire within ttl."""

    def __init__(self, redis: Redis, ttl_s: float, clock: Callable[[], float] = time.time):
        self.redis = redis
        self.ttl_s = ttl_s
        self.clock = clock
        # (key, member) -> whether the key carries a TTL that renewals refresh
        self._held: dict[tuple[str, str], bool] = {}

    def add(self, key: str, member: str, key_ttl: bool = False) -> None:
        """key_ttl: refresh the KEY's TTL on renewal too. Only per-user lease
        sets use it (spoofed user_ids must not pile up in memory). The global
        admission set must not: when its only holders die, the expired leases
        have to be removed (and counted) by the next acquire, not dropped
        silently with the whole key."""
        self._held[(key, member)] = key_ttl

    def discard(self, key: str, member: str) -> None:
        self._held.pop((key, member), None)

    def held(self) -> int:
        return len(self._held)

    def expiry(self) -> float:
        return self.clock() + self.ttl_s

    def key_ttl(self) -> int:
        return math.ceil(self.ttl_s) + 1

    async def renew_once(self) -> int:
        if not self._held:
            return 0
        score = self.expiry()
        pipe = self.redis.pipeline(transaction=False)
        ttl_keys = set()
        for (key, member), key_ttl in list(self._held.items()):
            pipe.zadd(key, {member: score}, xx=True)
            if key_ttl:
                ttl_keys.add(key)
        # Per-user lease sets: keep the key TTL ahead of the leases it holds.
        for key in ttl_keys:
            pipe.expire(key, self.key_ttl())
        await pipe.execute()
        return len(self._held)


class RedisLeaseAdmissionCounter(AdmissionCounter):
    def __init__(self, redis: Redis, limit: int, renewer: LeaseRenewer,
                 metrics: Metrics | None = None, key: str = ADMISSION_LEASES_KEY):
        self.redis = redis
        self.limit = limit
        self.renewer = renewer
        self.metrics = metrics
        self.key = key
        self._acquire = redis.register_script(ACQUIRE_LEASE_LUA)

    async def try_acquire(self) -> Lease | None:
        member = lease_id()
        now = self.renewer.clock()
        admitted, in_flight, expired = await self._acquire(
            keys=[self.key], args=[now, self.limit, self.renewer.expiry(), member])
        if int(expired):
            # Leases nobody renewed: a gateway task died mid-request (Scenario H).
            log(event="admission_leases_expired", expired=int(expired), in_flight=int(in_flight))
            if self.metrics is not None:
                self.metrics.emit(AdmissionLeasesExpired=int(expired))
        if not int(admitted):
            return None
        self.renewer.add(self.key, member)
        return Lease(member, backend="redis_lease")

    async def release(self, lease: Lease) -> None:
        if lease.released:
            return
        lease.released = True
        self.renewer.discard(self.key, lease.lease_id)
        await self.redis.zrem(self.key, lease.lease_id)

    async def in_flight(self) -> int:
        """Live leases only (score > now), without modifying the set."""
        return int(await self.redis.zcount(self.key, "({}".format(self.renewer.clock()), "+inf"))


class RedisIncrAdmissionCounter(AdmissionCounter):
    """The naive shared counter, kept ONLY as Break Scenario H's "before".
    Never use it in production: a lost DECR is lost forever."""

    def __init__(self, redis: Redis, limit: int, key: str = ADMISSION_COUNT_KEY):
        self.redis = redis
        self.limit = limit
        self.key = key
        self._acquire = redis.register_script(ACQUIRE_INCR_LUA)

    async def try_acquire(self) -> Lease | None:
        admitted, _ = await self._acquire(keys=[self.key], args=[self.limit])
        if not int(admitted):
            return None
        return Lease(lease_id(), backend="redis_incr")

    async def release(self, lease: Lease) -> None:
        if lease.released:
            return
        lease.released = True
        await self.redis.decr(self.key)

    async def in_flight(self) -> int:
        return int(await self.redis.get(self.key) or 0)


class FailoverAdmissionCounter(AdmissionCounter):
    """A Redis counter with a per-task in-memory fallback while Redis is down.

    A lease remembers which counter issued it, so a request admitted by the
    fallback is released there even if Redis has come back meanwhile. A failed
    release to Redis is only logged: a lease expires by itself (that is the
    point of leases); an INCR count would leak (Scenario H)."""

    def __init__(self, primary: AdmissionCounter, health: RedisHealth, gateway_count: int):
        self.primary = primary
        self.health = health
        self.gateway_count = gateway_count
        self.limit = primary.limit
        self.fallback_limit = max(1, math.ceil(primary.limit / max(1, gateway_count)))
        self.fallback = InMemoryAdmissionCounter(self.fallback_limit, backend="fallback")

    async def try_acquire(self) -> Lease | None:
        if self.health.available():
            try:
                lease = await self.primary.try_acquire()
                self.health.ok()
                return lease
            except REDIS_ERRORS as exc:
                self.health.failed("admission_acquire", exc)
        self.health.note_degraded_request("admission")
        return await self.fallback.try_acquire()

    async def release(self, lease: Lease) -> None:
        if lease.backend == "fallback":
            await self.fallback.release(lease)
            return
        try:
            await self.primary.release(lease)
        except REDIS_ERRORS as exc:
            self.health.failed("admission_release", exc)
            log(event="admission_release_failed", backend=lease.backend, error=type(exc).__name__)

    def set_limit(self, limit: int) -> None:
        self.limit = max(0, limit)
        self.primary.set_limit(self.limit)
        self.fallback_limit = math.ceil(self.limit / max(1, self.gateway_count))
        self.fallback.set_limit(self.fallback_limit)

    async def in_flight(self) -> int:
        fallback = await self.fallback.in_flight()
        if not self.health.available():
            return fallback
        try:
            return await self.primary.in_flight() + fallback
        except REDIS_ERRORS as exc:
            self.health.failed("admission_in_flight", exc)
            return fallback
