"""Redis plumbing shared by admission control and the rate limiter (Phase 3b).

- make_redis(): redis.asyncio client with a short socket timeout and NO client
  retries. A hung or missing Redis must cost a request at most
  redis_timeout_ms once, not 3 retries with backoff (redis-py's default).
- RedisHealth: a small circuit breaker. After a Redis error the gateway skips
  Redis for redis_retry_s seconds (degraded mode) instead of paying the
  timeout on every request, then tries again. Degraded mode is logged
  (rate_limiter_degraded) and counted (RateLimiterDegraded metric).

Every Lua script takes `now` from the gateway's clock (injectable in tests).
Gateway tasks are NTP-synced, so skew between tasks is milliseconds, far below
the lease TTL and the 60 s bucket window.
"""

import time
from collections.abc import Callable

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.metrics import Metrics, log

# What counts as "Redis is not answering": redis-py errors (connection,
# timeout, script errors) plus the OS/asyncio errors a dead socket can raise.
REDIS_ERRORS: tuple[type[BaseException], ...] = (RedisError, OSError, TimeoutError)

KEY_PREFIX = "inferno:"


def make_redis(url: str, timeout_ms: int) -> Redis:
    timeout_s = timeout_ms / 1000.0
    return Redis.from_url(
        url,
        socket_timeout=timeout_s,
        socket_connect_timeout=timeout_s,
        retry=Retry(NoBackoff(), 0),
        retry_on_timeout=False,
        decode_responses=True,
        health_check_interval=0,
    )


class RedisHealth:
    def __init__(self, retry_s: float, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.retry_s = retry_s
        self.metrics = metrics
        self.clock = clock
        self._down_until = 0.0
        self._down = False

    @property
    def degraded(self) -> bool:
        return self._down

    def available(self) -> bool:
        """False while inside the retry window after a failure."""
        return self.clock() >= self._down_until

    def failed(self, where: str, exc: BaseException) -> None:
        self._down_until = self.clock() + self.retry_s
        if not self._down:
            log(event="rate_limiter_degraded", where=where, error=type(exc).__name__,
                retry_s=self.retry_s)
        self._down = True

    def note_degraded_request(self, component: str) -> None:
        """One decision was made without Redis. component: admission (the
        per-task fallback counter) | ratelimit (fail mode open/closed). A
        request served while Redis is down usually counts once for each."""
        if self.metrics is not None:
            self.metrics.emit_dims({"Component": component}, RateLimiterDegraded=1)

    def ok(self) -> None:
        if self._down:
            log(event="rate_limiter_recovered")
        self._down = False
