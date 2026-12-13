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
serve it).
"""

from dataclasses import dataclass

from app.admission import AdmissionCounter
from app.config import Settings
from app.inference_client import InferenceClient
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
                            settings.inference_ctx, settings.admission_queue_buffer)}
    if settings.inference_url_smart:
        specs[SMART] = PoolSpec(SMART, settings.inference_url_smart, settings.inference_slots_smart,
                                settings.inference_count_smart, settings.inference_ctx_smart,
                                settings.admission_queue_buffer)
    return specs


@dataclass
class Pool:
    spec: PoolSpec
    admission: AdmissionCounter
    # HTTP clients: created in the app lifespan (they need the shared httpx client).
    client: InferenceClient | None = None
    tokens: TokenCounter | None = None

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
    def __init__(self, pools: dict[str, Pool]):
        if FAST not in pools:
            raise ValueError("the fast pool is required")
        self.pools = pools

    def __getitem__(self, name: str) -> Pool:
        return self.pools[name]

    def __iter__(self):
        return iter(self.pools.values())

    def configured(self, name: str) -> bool:
        return name in self.pools

    def route(self, requested: str) -> Route:
        pool = self.pools.get(requested)
        if pool is None:
            raise PoolUnavailable(requested, "not_configured")
        return Route(pool, requested)
