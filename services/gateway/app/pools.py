"""Model pools (Phase 6): the request field `model` picks one.

  fast   the professor's inference tier (Qwen3.5-2B on CPU). Always present.
  smart  a bigger model: Qwen3.5-4B on CPU locally, a GPU service on AWS
         (cdk -c gpu_enabled=true). Present only when INFERENCE_URL_SMART is set.

Each pool has its own llama-server URL, slot layout (slots x count, ctx split
across slots), admission counter and HTTP clients. On AWS both pool URLs are
the internal ALB and the gateway sends X-Model-Pool: <pool>, which a listener
rule maps to the pool's target group; locally the internal-alb nginx does the
same, or INFERENCE_URL_SMART points straight at another machine (a Mac).

PoolRouter.route() turns the requested name into a Route (the pool that will
serve it). SPEC gpu_fallback decides what a smart request gets when the smart
pool cannot take it:

                      gpu_fallback=cpu            gpu_fallback=none
  not configured      fast answers (fallback)     503 pool_unavailable
  down (health)       fast answers (fallback)     503 pool_unavailable
  full (no lease)     fast answers if fast has    429 overloaded
                      room, else 429 overloaded
  502/503 before the  retried once on fast        upstream error
  first token
  error after the     upstream error (the client already has part of the
  first token         answer: no retry anywhere)

"down" comes from PoolHealth: a GET /health per pool every pool_health_poll_s
(llama-server answers 503 while it loads the model; an ALB with no healthy
target answers 503 too, e.g. the GPU service scaled to zero) and from a 502/503
or connection error on a real request. The next good poll marks it up. The
fast pool is never refused for being down: it is the last resort, and its
errors are reported as before Phase 6.
"""

from dataclasses import dataclass, field

from app.admission import AdmissionCounter
from app.config import Settings
from app.inference_client import InferenceClient
from app.metrics import Metrics, log
from app.tokens import TokenCounter

FAST, SMART = "fast", "smart"
POOL_NAMES = (FAST, SMART)
POOL_HEADER = "X-Model-Pool"


@dataclass(frozen=True)
class PoolSpec:
    name: str
    url: str
    slots: int  # llama-server --parallel per task
    count: int  # inference tasks behind the URL
    ctx: int  # llama-server --ctx-size (total, split across slots)
    queue_buffer: int
    # AWS: the pool's target group; admission follows its healthy targets (app/capacity.py).
    target_group_arn: str = ""
    min_count: int = 1

    @property
    def admission_limit(self) -> int:
        """Every slot of the pool + a small queue (Phase 3a rule, per pool)."""
        return self.slots * self.count + self.queue_buffer

    @property
    def ctx_per_slot(self) -> int:
        return self.ctx // max(1, self.slots)

    @property
    def upstream_headers(self) -> dict[str, str]:
        return {POOL_HEADER: self.name}


def pool_specs(settings: Settings) -> dict[str, PoolSpec]:
    specs = {FAST: PoolSpec(FAST, settings.inference_url, settings.inference_slots, settings.inference_count,
                            settings.inference_ctx, settings.admission_queue_buffer,
                            settings.target_group_arn_fast, settings.inference_min_count)}
    if settings.inference_url_smart:
        specs[SMART] = PoolSpec(SMART, settings.inference_url_smart, settings.inference_slots_smart,
                                settings.inference_count_smart, settings.inference_ctx_smart,
                                settings.admission_queue_buffer, settings.target_group_arn_smart,
                                settings.inference_min_count_smart)
    return specs


class PoolHealth:
    """Up until proven down (a pool that never answered is tried, not refused)."""

    def __init__(self, pool: str, metrics: Metrics | None = None):
        self.pool = pool
        self.metrics = metrics
        self.up = True
        self.reason: str | None = None

    def mark_down(self, reason: str) -> None:
        if self.up:
            log(event="pool_down", pool=self.pool, reason=reason)
        self.up, self.reason = False, reason
        self.emit()

    def mark_up(self) -> None:
        if not self.up:
            log(event="pool_up", pool=self.pool, was=self.reason)
        self.up, self.reason = True, None
        self.emit()

    def emit(self) -> None:
        if self.metrics is not None:
            self.metrics.emit_dims({"Pool": self.pool}, PoolHealthy=1 if self.up else 0)


@dataclass
class Pool:
    spec: PoolSpec
    admission: AdmissionCounter
    health: PoolHealth = field(default=None)  # type: ignore[assignment]
    # HTTP clients: created in the app lifespan (they need the shared httpx client).
    client: InferenceClient | None = None
    tokens: TokenCounter | None = None

    def __post_init__(self) -> None:
        if self.health is None:
            self.health = PoolHealth(self.spec.name)

    @property
    def name(self) -> str:
        return self.spec.name


@dataclass(frozen=True)
class Route:
    pool: Pool
    requested: str
    fallback_reason: str | None = None  # Phase 6 gpu_fallback: why fast answers a smart request

    @property
    def served(self) -> str:
        return self.pool.name

    @property
    def fallback(self) -> bool:
        return self.fallback_reason is not None


class PoolUnavailable(Exception):
    def __init__(self, requested: str, reason: str):
        super().__init__("{} pool unavailable: {}".format(requested, reason))
        self.requested = requested
        self.reason = reason


class PoolRouter:
    def __init__(self, pools: dict[str, Pool], gpu_fallback: str = "cpu"):
        if FAST not in pools:
            raise ValueError("the fast pool is required")
        self.pools = pools
        self.gpu_fallback = gpu_fallback

    @property
    def fallback_enabled(self) -> bool:
        return self.gpu_fallback == "cpu"

    def can_fall_back(self, route: "Route") -> bool:
        """A smart request on the smart pool may move to fast (once)."""
        return self.fallback_enabled and route.served != FAST and not route.fallback

    def available(self, name: str) -> bool:
        pool = self.pools.get(name)
        return pool is not None and pool.health.up

    def __getitem__(self, name: str) -> Pool:
        return self.pools[name]

    def __iter__(self):
        return iter(self.pools.values())

    def configured(self, name: str) -> bool:
        return name in self.pools

    def route(self, requested: str) -> Route:
        pool = self.pools.get(requested)
        if pool is not None and (pool.health.up or requested == FAST):
            return Route(pool, requested)
        reason = "not_configured" if pool is None else "down"
        if self.fallback_enabled:
            return Route(self.pools[FAST], requested, reason)
        raise PoolUnavailable(requested, reason)
