"""Admin usage counters (Phase 5, GET /v1/admin/stats).

EMF metrics go to CloudWatch, which the gateway cannot query cheaply, and each
gateway task only sees its own requests. So the admin page reads small
per-minute counters kept in Redis, shared by every gateway task:

  inferno:stats:<minute>        HASH  admitted, 429:<limit>, input_tokens, output_tokens
  inferno:stats:<minute>:users  HASH  <user_id>|<counter>  (same counters per user)
  inferno:stats:tiers           HASH  <user_id> -> tier (for the remaining-usage peek)

<minute> = epoch // 60. Every key expires after KEEP_S, so memory is bounded
by the window, not by traffic history.

Recording is FIRE-AND-FORGET: record() schedules one pipelined Redis call and
returns at once, so the admin feature never adds latency to a request or
fails one. While the shared Redis circuit breaker is open, nothing is
recorded (the admin page says so). Pending writes are capped (MAX_PENDING);
beyond that, samples are dropped and counted in StatsDropped.
"""

import asyncio
import time
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from collections.abc import Callable

from app.metrics import Metrics, log
from app.redis_util import KEY_PREFIX, REDIS_ERRORS, RedisHealth

KEEP_S = 2 * 3600
MAX_PENDING = 1000
PREFIX = KEY_PREFIX + "stats:"


def minute_of(ts: float) -> int:
    return int(ts // 60)


def summarize(minutes: list[int], per_minute: list[dict[str, int]], users_per_minute: list[dict[str, int]],
              tiers: dict[str, str], top_n: int) -> dict:
    """Raw hashes -> the admin payload (oldest minute first, zero-filled)."""
    series = []
    totals: Counter = Counter()
    for m, raw in zip(minutes, per_minute, strict=True):
        c = Counter({k: int(v) for k, v in raw.items()})
        totals.update(c)
        series.append({
            "t": m * 60,
            "admitted": c.get("admitted", 0),
            "rejected": {k[4:]: v for k, v in c.items() if k.startswith("429:")},
            "input_tokens": c.get("input_tokens", 0),
            "output_tokens": c.get("output_tokens", 0),
        })
    users: dict[str, Counter] = defaultdict(Counter)
    for raw in users_per_minute:
        for field, value in raw.items():
            user, _, counter = field.rpartition("|")
            if user:
                users[user][counter] += int(value)
    rows = [{
        "user_id": u,
        "tier": tiers.get(u),
        "requests": c.get("admitted", 0),
        "rejected": sum(v for k, v in c.items() if k.startswith("429:")),
        "input_tokens": c.get("input_tokens", 0),
        "output_tokens": c.get("output_tokens", 0),
    } for u, c in users.items()]
    rows.sort(key=lambda r: (r["requests"] + r["rejected"], r["output_tokens"]), reverse=True)
    return {
        "minutes": series,
        "totals": {
            "admitted": totals.get("admitted", 0),
            "rejected": {k[4:]: v for k, v in totals.items() if k.startswith("429:")},
            "input_tokens": totals.get("input_tokens", 0),
            "output_tokens": totals.get("output_tokens", 0),
        },
        "users": rows[:top_n],
        "users_total": len(rows),
    }


class StatsRecorder(ABC):
    enabled = True

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock

    @abstractmethod
    def record(self, user_id: str, tier: str, **counters: int) -> None:
        """Add to this minute's counters. Never raises, never blocks."""

    @abstractmethod
    async def read(self, window_min: int, top_n: int) -> dict | None:
        """The last window_min minutes (summarize()); None when unavailable."""

    def window(self, window_min: int) -> list[int]:
        now = minute_of(self.clock())
        return list(range(now - window_min + 1, now + 1))


class NoopStatsRecorder(StatsRecorder):
    enabled = False

    def record(self, user_id: str, tier: str, **counters: int) -> None:
        return None

    async def read(self, window_min: int, top_n: int) -> dict | None:
        return None


class InMemoryStatsRecorder(StatsRecorder):
    """One process only (tests, no-Redis runs)."""

    def __init__(self, clock: Callable[[], float] = time.time):
        super().__init__(clock)
        self._global: dict[int, Counter] = defaultdict(Counter)
        self._users: dict[int, Counter] = defaultdict(Counter)
        self._tiers: dict[str, str] = {}

    def record(self, user_id: str, tier: str, **counters: int) -> None:
        m = minute_of(self.clock())
        for name, value in counters.items():
            if value:
                self._global[m][name] += value
                self._users[m][user_id + "|" + name] += value
        self._tiers[user_id] = tier
        for old in [k for k in self._global if k < m - KEEP_S // 60]:
            self._global.pop(old, None)
            self._users.pop(old, None)

    async def read(self, window_min: int, top_n: int) -> dict | None:
        minutes = self.window(window_min)
        return summarize(minutes, [dict(self._global.get(m, {})) for m in minutes],
                         [dict(self._users.get(m, {})) for m in minutes], dict(self._tiers), top_n)


class RedisStatsRecorder(StatsRecorder):
    def __init__(self, redis, health: RedisHealth, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time):
        super().__init__(clock)
        self.redis = redis
        self.health = health
        self.metrics = metrics
        self._pending: set[asyncio.Task] = set()

    def record(self, user_id: str, tier: str, **counters: int) -> None:
        counters = {k: v for k, v in counters.items() if v}
        if not counters or not self.health.available():
            return
        if len(self._pending) >= MAX_PENDING:
            if self.metrics is not None:
                self.metrics.emit(StatsDropped=1)
            return
        try:
            # The minute of the EVENT, not of the (later) write.
            task = asyncio.get_running_loop().create_task(
                self._write(minute_of(self.clock()), user_id, tier, counters))
        except RuntimeError:
            return
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _write(self, m: int, user_id: str, tier: str, counters: dict[str, int]) -> None:
        key, users_key, tiers_key = PREFIX + str(m), PREFIX + str(m) + ":users", PREFIX + "tiers"
        try:
            pipe = self.redis.pipeline(transaction=False)
            for name, value in counters.items():
                pipe.hincrby(key, name, value)
                pipe.hincrby(users_key, user_id + "|" + name, value)
            pipe.hset(tiers_key, user_id, tier)
            pipe.expire(key, KEEP_S)
            pipe.expire(users_key, KEEP_S)
            pipe.expire(tiers_key, KEEP_S)
            await pipe.execute()
        except REDIS_ERRORS as exc:
            self.health.failed("stats_record", exc)

    async def flush(self) -> None:
        """Tests and shutdown: wait for the pending writes."""
        if self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)

    async def read(self, window_min: int, top_n: int) -> dict | None:
        if not self.health.available():
            return None
        minutes = self.window(window_min)
        try:
            pipe = self.redis.pipeline(transaction=False)
            for m in minutes:
                pipe.hgetall(PREFIX + str(m))
            for m in minutes:
                pipe.hgetall(PREFIX + str(m) + ":users")
            pipe.hgetall(PREFIX + "tiers")
            out = await pipe.execute()
        except REDIS_ERRORS as exc:
            self.health.failed("stats_read", exc)
            log(event="admin_stats_unavailable", error=type(exc).__name__)
            return None
        n = len(minutes)
        return summarize(minutes, out[:n], out[n:2 * n], out[2 * n] or {}, top_n)
