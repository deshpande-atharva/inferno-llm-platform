"""HTTP routes. create_app() wires the pieces (Factory) from Settings.

POST /v1/chat: 1. Authenticator (auth_mode none: body user_id | api_key: key
record, 401), then the shared ChatPipeline (app/pipeline.py: max_tokens cap,
input cap, input safety, per-user rate limits, global admission, streaming
from llama-server, output safety, settle, metrics).
"""

import asyncio
import math
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.admission import (
    ADMISSION_COUNT_KEY,
    ADMISSION_LEASES_KEY,
    AdmissionCounter,
    FailoverAdmissionCounter,
    InMemoryAdmissionCounter,
    LeaseRenewer,
    RedisIncrAdmissionCounter,
    RedisLeaseAdmissionCounter,
)
from app.auth import Authenticator, AuthError, CachedKeyStore, DynamoKeyStore, InMemoryKeyStore, KeyStore
from app.capacity import PoolCapacity, TargetHealthCapacity, make_elbv2_client
from app.config import Settings
from app.conversation_routes import add_conversation_routes
from app.conversations import (
    ConversationRepository,
    DynamoConversationRepository,
    InMemoryConversationRepository,
)
from app.dynamo import DynamoTable, make_client
from app.grader_url import GraderUrlMiddleware, is_grader
from app.inference_client import InferenceClient, parse_prometheus
from app.input_cap import MEASURE_ERRORS, measure_cap
from app.jwt_auth import JwksCache, JwtVerifier, looks_like_jwt
from app.metrics import Metrics, log
from app.pipeline import ChatPipeline, error
from app.pools import FAST, POOL_NAMES, Pool, PoolHealth, PoolRouter, PoolSpec, pool_specs
from app.ratelimit import (
    FailModeRateLimiter,
    InMemoryRateLimiter,
    NoopRateLimiter,
    RateLimiter,
    RedisRateLimiter,
)
from app.redis_util import REDIS_ERRORS, RedisHealth, make_redis
from app.reserved_tokens import ReservedTokens, discover_loop
from app.safety import make_safety_filter
from app.schemas import ChatRequest
from app.stats import InMemoryStatsRecorder, NoopStatsRecorder, RedisStatsRecorder, StatsRecorder
from app.tokens import TokenCounter


def admission_key(base: str, pool: str) -> str:
    """The fast pool keeps the pre-Phase-6 key (Scenario H scripts read it)."""
    return base if pool == FAST else "{}:{}".format(base, pool)


def make_admission(settings: Settings, redis, renewer: LeaseRenewer | None, health: RedisHealth,
                   metrics: Metrics, spec: PoolSpec) -> AdmissionCounter:
    """One admission counter per pool: limit = the pool's slots x count + buffer."""
    limit = spec.admission_limit
    if settings.admission_counter == "memory":
        return InMemoryAdmissionCounter(limit)
    if settings.admission_counter == "redis_incr":
        primary: AdmissionCounter = RedisIncrAdmissionCounter(
            redis, limit, key=admission_key(ADMISSION_COUNT_KEY, spec.name))
    else:
        assert renewer is not None
        primary = RedisLeaseAdmissionCounter(redis, limit, renewer, metrics,
                                             key=admission_key(ADMISSION_LEASES_KEY, spec.name))
    return FailoverAdmissionCounter(primary, health, settings.gateway_count)


def make_rate_limiter(settings: Settings, redis, renewer: LeaseRenewer | None, health: RedisHealth,
                      clock: Callable[[], float]) -> RateLimiter:
    if not settings.rate_limit_enabled:
        return NoopRateLimiter()
    if settings.rate_limit_backend == "memory":
        return InMemoryRateLimiter(settings.admission_retry_after_s, clock)
    assert renewer is not None
    inner = RedisRateLimiter(redis, renewer, settings.admission_retry_after_s)
    return FailModeRateLimiter(inner, health, settings.ratelimit_fail_mode,
                               max(1, math.ceil(settings.redis_retry_s)))


def make_table(settings: Settings) -> DynamoTable:
    client = make_client(settings.aws_region, settings.dynamodb_endpoint_url, settings.dynamodb_timeout_ms)
    return DynamoTable(client, settings.table_name)


def make_key_store(settings: Settings, table: DynamoTable | None, metrics: Metrics) -> KeyStore:
    if settings.key_store == "file":
        return InMemoryKeyStore(path=settings.api_keys_file)
    assert table is not None
    return CachedKeyStore(DynamoKeyStore(table), settings.key_cache_ttl_s, metrics)


def make_jwt_verifier(settings: Settings, metrics: Metrics) -> JwtVerifier | None:
    if settings.auth_mode != "jwt":
        return None
    jwks = JwksCache(settings.jwt_jwks_url, settings.jwt_jwks_cache_s, metrics)
    return JwtVerifier(jwks, settings.jwt_issuer, settings.jwt_audience, settings.jwt_leeway_s,
                       settings.jwt_groups_claim, settings.jwt_default_tier, tuple(settings.rate_limit_tiers))


def make_stats(settings: Settings, redis, health: RedisHealth, metrics: Metrics) -> StatsRecorder:
    """Redis when the shared state is there (every gateway task sees every
    request), in-memory otherwise (one task: tests, no-Redis runs)."""
    if not settings.admin_stats_enabled:
        return NoopStatsRecorder()
    if redis is not None:
        return RedisStatsRecorder(redis, health, metrics)
    return InMemoryStatsRecorder()


def make_conversation_repo(settings: Settings, table: DynamoTable | None) -> ConversationRepository:
    if settings.conversation_store == "memory":
        return InMemoryConversationRepository(settings.conversation_ttl_days)
    assert table is not None
    return DynamoConversationRepository(table, settings.conversation_ttl_days)


def make_capacities(settings: Settings, pools: PoolRouter, metrics: Metrics, client=None) -> list[PoolCapacity]:
    """Pools with a target group (AWS) follow its healthy targets; the rest keep
    the static count. The elbv2 client is built only when some pool needs it."""
    out = []
    for pool in pools:
        if not pool.spec.target_group_arn:
            continue
        if client is None:
            client = make_elbv2_client(settings.aws_region)
        out.append(PoolCapacity(pool, TargetHealthCapacity(client, pool.spec.target_group_arn),
                                pool.spec.min_count, metrics))
    return out


def create_app(settings: Settings | None = None, redis_client=None,
               clock: Callable[[], float] = time.time, table: DynamoTable | None = None,
               elbv2_client=None) -> FastAPI:
    """redis_client: injected by tests (fakeredis); otherwise built from
    REDIS_URL when a Redis-backed counter or limiter is configured.
    table: injected by tests (moto); otherwise built from TABLE_NAME /
    DYNAMODB_ENDPOINT_URL when key_store=dynamodb."""
    settings = settings or Settings.from_env()
    metrics = Metrics(settings.metric_namespace, settings.emit_metrics)
    safety = make_safety_filter(settings.safety_mode, settings.safety_secret, settings.safety_holdback_chars,
                                settings.safety_min_partial_chars, settings.classifier_mode,
                                settings.classifier_threshold)
    owns_redis = settings.needs_redis and redis_client is None
    redis = make_redis(settings.redis_url, settings.redis_timeout_ms) if owns_redis else redis_client
    redis_health = RedisHealth(settings.redis_retry_s, metrics)
    renewer = LeaseRenewer(redis, settings.lease_ttl_s, clock) if redis is not None else None
    pools = PoolRouter({name: Pool(spec, make_admission(settings, redis, renewer, redis_health, metrics, spec),
                                   PoolHealth(name, metrics))
                        for name, spec in pool_specs(settings).items()}, settings.gpu_fallback)
    admission = pools[FAST].admission
    capacities = make_capacities(settings, pools, metrics, elbv2_client)
    rate_limiter = make_rate_limiter(settings, redis, renewer, redis_health, clock)
    if table is None and settings.needs_dynamodb:
        table = make_table(settings)
    authenticator = Authenticator(settings.auth_mode, make_key_store(settings, table, metrics),
                                  settings.anonymous_tier, make_jwt_verifier(settings, metrics),
                                  grading_anonymous_tier=settings.grading_anonymous_tier,
                                  grading_expires=settings.grader_url_expires, clock=clock)
    conversations = make_conversation_repo(settings, table)
    state: dict = {}

    def inference() -> InferenceClient:
        return state["inference"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        http = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
        state["http"] = http
        for pool in pools:
            pool.client = InferenceClient(pool.spec.url, settings.inference_read_timeout_s, http,
                                          pool.spec.upstream_headers)
            pool.tokens = TokenCounter(
                mode=settings.token_count_mode,
                limit=pipeline.input_cap(pool.name).tokens,  # hybrid threshold; updated when measured
                threshold_ratio=settings.tokenize_threshold_ratio,
                fallback_multiplier=settings.tokenize_fallback_multiplier,
                tokenize_url=pool.spec.url + "/tokenize",
                http=http,
                timeout_s=settings.tokenize_timeout_s,
                headers=pool.spec.upstream_headers,
            )
        # The fast pool's clients under their pre-Phase-6 names (metrics poller, tests).
        state["inference"] = pools[FAST].client
        state["tokens"] = pools[FAST].tokens
        background = [asyncio.create_task(pool.client.poll_metrics(settings.metrics_poll_s, metrics,
                                                                   {"Pool": pool.name}))
                      for pool in pools if pool.client is not None]
        background += [asyncio.create_task(gauge_loop()), asyncio.create_task(health_loop())]
        # DEF-16: the fallback list protects from the first request; the model's
        # own list replaces it once llama-server answers /props and /tokenize.
        state["reserved"] = ReservedTokens()
        if settings.safety_mode != "off" and settings.reserved_tokens_mode == "model":
            background.append(asyncio.create_task(
                discover_loop(state["reserved"], http, settings.inference_url, log)))
        if renewer is not None:
            background.append(asyncio.create_task(renew_loop()))
        if capacities:
            background.append(asyncio.create_task(capacity_loop()))
        for pool in pools:
            log(event="input_cap", **pipeline.input_cap(pool.name).log_fields())
        if settings.input_cap_mode == "slot":
            background.append(asyncio.create_task(input_cap_loop()))
        log(
            event="startup",
            inference_url=settings.inference_url,
            gpu_fallback=settings.gpu_fallback,
            pools={p.name: {"url": p.spec.url, "slots": p.spec.slots, "count": p.spec.count,
                            "ctx_per_slot": p.spec.ctx_per_slot, "admission_limit": p.spec.admission_limit}
                   for p in pools},
            read_timeout_s=settings.inference_read_timeout_s,
            safety_mode=settings.safety_mode,
            system_prompt_mode=settings.system_prompt_mode,
            safety_holdback_chars=safety.holdback_chars,
            classifier_mode=settings.classifier_mode,
            reserved_tokens_mode=settings.reserved_tokens_mode if settings.safety_mode != "off" else "off",
            enable_thinking=settings.enable_thinking,
            auth_mode=settings.auth_mode,
            jwt_issuer=settings.jwt_issuer if settings.auth_mode == "jwt" else None,
            key_store=settings.key_store,
            conversation_store=settings.conversation_store,
            client_history_policy=settings.client_history_policy,
            ctx_per_slot=settings.ctx_per_slot,
            key_cache_ttl_s=settings.key_cache_ttl_s,
            table_name=settings.table_name if settings.needs_dynamodb else None,
            admission_limit=settings.admission_limit,
            max_output_tokens=settings.max_output_tokens,
            max_tokens_policy=settings.max_tokens_policy,
            max_input_tokens=settings.max_input_tokens,
            input_cap_mode=settings.input_cap_mode,
            token_count_mode=settings.token_count_mode,
            expose_debug=settings.expose_debug,
            # Never the hash itself: only whether the grader URL is on and until when.
            grader_url=bool(settings.grader_url_sha256),
            grader_url_expires=settings.grader_url_expires,
            grading_anonymous_tier=settings.grading_anonymous_tier or None,
            admission_counter=settings.admission_counter,
            lease_ttl_s=settings.lease_ttl_s,
            lease_renew_s=settings.lease_renew_s,
            gateway_count=settings.gateway_count,
            rate_limit_enabled=settings.rate_limit_enabled,
            rate_limit_backend=settings.rate_limit_backend,
            anonymous_tier=settings.anonymous_tier,
            otpm_charge_every_n=settings.otpm_charge_every_n,
            otpm_exhaustion_policy=settings.otpm_exhaustion_policy,
            ratelimit_fail_mode=settings.ratelimit_fail_mode,
        )
        yield
        for task in background:
            task.cancel()
        await http.aclose()
        if owns_redis:
            await redis.aclose()

    async def renew_loop() -> None:
        """Renew every lease this task holds (one pipelined call per period)."""
        assert renewer is not None
        while True:
            await asyncio.sleep(settings.lease_renew_s)
            if not redis_health.available():
                continue
            try:
                await renewer.renew_once()
            except REDIS_ERRORS as exc:
                redis_health.failed("lease_renew", exc)

    async def gauge_loop() -> None:
        """InFlight: what the admission counter believes is running. With the
        naive counter it stays up after a gateway dies (Scenario H)."""
        while True:
            await asyncio.sleep(settings.metrics_poll_s)
            for pool in pools:
                try:
                    metrics.emit_dims({"Pool": pool.name}, InFlight=await pool.admission.in_flight())
                except REDIS_ERRORS as exc:
                    redis_health.failed("in_flight_gauge", exc)

    async def input_cap_loop() -> None:
        """Conformance F4: measure each pool's system prompt and template
        tokens on its own llama-server; retry until it answers (model loading)."""
        pending = [pool for pool in pools]
        while pending:
            for pool in list(pending):
                try:
                    cap = await measure_cap(settings, state["http"], pool.name, pool.spec.url,
                                            pool.spec.upstream_headers, pool.spec.ctx_per_slot)
                except MEASURE_ERRORS as exc:
                    log(event="input_cap_measure_failed", pool=pool.name, error=type(exc).__name__)
                    continue
                state.setdefault("input_caps", {})[pool.name] = cap
                if pool.tokens is not None:
                    pool.tokens.limit = cap.tokens
                metrics.emit_dims({"Pool": pool.name}, InputCapTokens=cap.tokens)
                log(event="input_cap", **cap.log_fields())
                pending.remove(pool)
            if pending:
                await asyncio.sleep(settings.pool_health_poll_s)

    async def capacity_loop() -> None:
        """Admission limits follow each pool's healthy targets (first lookup at once)."""
        while True:
            for cap in capacities:
                await cap.refresh()
            await asyncio.sleep(settings.admission_targets_refresh_s)

    async def health_loop() -> None:
        """Phase 6: GET /health per pool. llama-server says 503 while it loads
        the model; the ALB says 503 when the pool has no healthy target."""
        while True:
            await asyncio.sleep(settings.pool_health_poll_s)
            for pool in pools:
                await check_pool_health(pool)

    async def check_pool_health(pool: Pool) -> None:
        try:
            resp = await state["http"].get(pool.spec.url + "/health", timeout=3.0,
                                           headers=pool.spec.upstream_headers)
            ok = resp.status_code == 200
            reason = "health_{}".format(resp.status_code)
        except httpx.HTTPError as exc:
            ok, reason = False, "health_" + type(exc).__name__
        if ok:
            pool.health.mark_up()
        else:
            pool.health.mark_down(reason)

    app = FastAPI(title="Inferno LLM Gateway", lifespan=lifespan)
    app.state.settings = settings
    app.state.admission = admission  # the fast pool's (pre-Phase-6 name)
    app.state.pools = pools
    app.state.check_pool_health = check_pool_health
    app.state.capacities = capacities
    app.state.renewer = renewer
    app.state.redis_health = redis_health
    app.state.rate_limiter = rate_limiter

    stats = make_stats(settings, redis, redis_health, metrics)
    app.state.stats = stats
    pipeline = ChatPipeline(settings, metrics, safety, rate_limiter, pools, state, stats)
    app.state.pipeline = pipeline
    app.state.conversations = conversations

    def auth_failure(exc: AuthError, path: str) -> JSONResponse:
        metrics.emit(AuthFailures=1)
        log(event="auth_failure", reason=exc.reason, path=path)
        if exc.status == 503:
            # The key store is down and the key is not cached: fail closed.
            return error(503, {"error": "auth_unavailable", "reason": exc.reason,
                               "detail": "the credential store (API keys or JWKS) is unavailable, retry later"},
                         {"Retry-After": "5"})
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        return error(exc.status, {"error": "unauthorized" if exc.status == 401 else "forbidden",
                                  "reason": exc.reason}, headers)

    # ------------------------------------------------------------------- routes
    @app.get("/health")
    async def health():
        """Gateway liveness only. Deliberately does NOT check inference: if it
        did, a slow model load would make the ALB kill healthy gateways too."""
        return {"status": "ok"}

    @app.post("/v1/chat")
    async def chat(req: ChatRequest, request: Request, authorization: str | None = Header(default=None)):
        # 1. Who is calling. In api_key mode the body user_id is ignored.
        #    The grader URL (/g/<token>/v1/chat, app/grader_url.py) is the grader.
        grader = is_grader(request.state)
        try:
            identity = (Authenticator.grader(req.user_id) if grader
                        else await authenticator.identify(authorization, req.user_id))
        except AuthError as exc:
            return auth_failure(exc, "/v1/chat")
        if not grader and identity.authenticated and req.user_id not in ("anonymous", identity.user_id):
            log(event="user_id_ignored", user_id=identity.user_id, user_id_claimed=req.user_id)
        req.user_id = identity.user_id

        # Client-held history (Scenario D extension): an assistant turn the
        # client sends is text the model trusts as its own, and nothing proves
        # it ever said it. reject_assistant_turns closes that channel; the
        # conversation endpoints keep multi-turn chat with server-held history.
        assistant_turns = sum(1 for m in req.messages if m.role == "assistant")
        if assistant_turns and settings.client_history_policy == "reject_assistant_turns":
            metrics.emit(ClientHistoryRejected=1)
            log(event="client_history_rejected", user_id=identity.user_id, assistant_turns=assistant_turns)
            return error(400, {
                "error": "client_history_rejected",
                "detail": "assistant turns are not accepted from clients; use /v1/conversations "
                          "for multi-turn chat (the server keeps the history)",
            })
        messages = [m.model_dump() for m in req.messages]
        return await pipeline.run(identity, messages, req.max_tokens, req.stream, request, model=req.model)

    add_conversation_routes(app, settings=settings, authenticator=authenticator, pipeline=pipeline,
                            repo=conversations, metrics=metrics, auth_failure=auth_failure)

    @app.get("/v1/me")
    async def me(authorization: str | None = Header(default=None)):
        """Phase 5: who the caller is and what they may do, for the UI (role
        for the admin link, tier and limits for the usage meter, caps for the
        max_tokens setting). `remaining` is a read-only peek: nothing charged.
        A credential is required in every auth_mode."""
        try:
            identity = await authenticator.require_key(authorization)
        except AuthError as exc:
            return auth_failure(exc, "/v1/me")
        metrics.emit(MeRequests=1)
        limits = pipeline.limits_for(identity)
        remaining = await rate_limiter.peek(identity.user_id, limits) if rate_limiter.enabled else None
        token = authorization.split(None, 1)[1].strip() if authorization and " " in authorization else ""
        return {
            "user_id": identity.user_id,
            "role": identity.role,
            "tier": identity.tier,
            "auth": "jwt" if settings.auth_mode == "jwt" and looks_like_jwt(token) else "api_key",
            "rate_limits_enabled": rate_limiter.enabled,
            "limits": {"requests": limits.rpm, "input_tokens": limits.itpm, "output_tokens": limits.otpm,
                       "concurrency": limits.concurrency},
            "remaining": remaining,
            "caps": {"max_output_tokens": settings.max_output_tokens,
                     "max_tokens_policy": settings.max_tokens_policy,
                     "max_input_tokens": pipeline.input_cap().tokens,  # the cap in force (fast pool)
                     "title_words": settings.conversation_title_words},
            # Phase 6: the pools the request field `model` picks. available = configured
            # and healthy; with gpu_fallback=cpu an unavailable smart still answers (from fast).
            "models": [model_info(name) for name in POOL_NAMES],
            "gpu_fallback": settings.gpu_fallback,
            # SPEC ui_models: the models the chat UI may offer (first = default).
            "ui_models": list(settings.ui_models),
        }

    def live_slots(pool: Pool) -> int:
        """Slots the pool has NOW: limit = slots x healthy targets + buffer (or 0)."""
        return max(0, pool.admission.limit - pool.spec.queue_buffer)

    def model_info(name: str) -> dict:
        if not pools.configured(name):
            return {"id": name, "available": False, "reason": "not_configured", "slots": 0}
        pool = pools[name]
        return {"id": name, "available": pool.health.up, "reason": pool.health.reason,
                "slots": live_slots(pool)}

    async def inference_live(pool: Pool) -> dict:
        """llama-server's own gauges, read now (one cheap GET per pool per admin poll)."""
        out: dict = {"slots_busy": None, "requests_queued": None, "inference_up": False}
        try:
            resp = await state["http"].get(pool.spec.url + "/metrics", timeout=2.0,
                                           headers=pool.spec.upstream_headers)
            if resp.status_code == 200:
                prom = parse_prometheus(resp.text)
                out["inference_up"] = True
                out["slots_busy"] = prom.get("llamacpp:requests_processing")
                out["requests_queued"] = prom.get("llamacpp:requests_deferred")
        except httpx.HTTPError as exc:
            log(event="admin_stats_inference_failed", pool=pool.name, error=type(exc).__name__)
        return out

    async def pool_live(pool: Pool) -> dict:
        try:
            in_flight = await pool.admission.in_flight()
        except REDIS_ERRORS as exc:
            redis_health.failed("admin_in_flight", exc)
            in_flight = None
        return {**await inference_live(pool), "slots_total": live_slots(pool),
                "in_flight": in_flight, "admission_limit": pool.admission.limit,
                "healthy": pool.health.up}

    @app.get("/v1/admin/stats")
    async def admin_stats(authorization: str | None = Header(default=None)):
        """Phase 5 admin page: live slots/queue/in-flight, 429s by limit and
        per-user usage over the last admin_stats_window_min minutes.
        role=admin in every auth_mode (401 / 403); independent of expose_debug."""
        try:
            await authenticator.require_admin(authorization)
        except AuthError as exc:
            return auth_failure(exc, "/v1/admin/stats")
        metrics.emit(AdminStatsRequests=1)
        live = {pool.name: await pool_live(pool) for pool in pools}
        window = await stats.read(settings.admin_stats_window_min, settings.admin_stats_top_users)
        if window is not None:
            for row in window["users"]:
                tier = row["tier"] if row["tier"] in settings.rate_limit_tiers else "free"
                limits = settings.rate_limit_tiers[tier]
                row["remaining"] = (await rate_limiter.peek(row["user_id"], limits)
                                    if rate_limiter.enabled else None)
        return {
            "now": time.time(),
            # Top-level gauges: the fast pool (the pre-Phase-6 shape); every pool under "pools".
            "live": {
                **{k: v for k, v in live[FAST].items() if k != "healthy"},
                "redis_degraded": redis_health.degraded,
                "pools": live,
            },
            "stats_enabled": stats.enabled,
            "stats_available": window is not None,
            "window_min": settings.admin_stats_window_min,
            **(window or {"minutes": [], "totals": None, "users": [], "users_total": 0}),
        }

    # ------------------------------------------------------------ debug routes
    async def debug_guard(request: Request, authorization: str | None, path: str) -> JSONResponse | None:
        """expose_debug: off -> 404 | admin -> a role=admin credential (any auth_mode) |
        grader -> only on the grader URL (conformance F2: the notebook's slot
        checks run unchanged; the bare host says 404, as if the path did not exist)."""
        mode = settings.expose_debug
        if mode == "grader":
            return None if is_grader(request.state) else error(404, {"detail": "Not Found"})
        if mode != "admin":
            return error(404, {"detail": "Not Found"})
        try:
            await authenticator.require_admin(authorization)
        except AuthError as exc:
            return auth_failure(exc, path)
        return None

    @app.get("/debug/slots")
    async def debug_slots(request: Request, authorization: str | None = Header(default=None)):
        denied = await debug_guard(request, authorization, "/debug/slots")
        if denied is not None:
            return denied
        resp = await state["http"].get(settings.inference_url + "/slots", timeout=5.0)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @app.get("/debug/metrics")
    async def debug_metrics(request: Request, authorization: str | None = Header(default=None)):
        denied = await debug_guard(request, authorization, "/debug/metrics")
        if denied is not None:
            return denied
        resp = await state["http"].get(settings.inference_url + "/metrics", timeout=5.0)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.get("/debug/config")
    async def debug_config(request: Request, authorization: str | None = Header(default=None)):
        denied = await debug_guard(request, authorization, "/debug/config")
        if denied is not None:
            return denied
        return {
            "inference_read_timeout_s": settings.inference_read_timeout_s,
            "safety_mode": settings.safety_mode,
            "system_prompt_mode": settings.system_prompt_mode,
            "safety_holdback_chars": safety.holdback_chars,
            "safety_min_partial_chars": settings.safety_min_partial_chars,
            "classifier_mode": settings.classifier_mode,
            "enable_thinking": settings.enable_thinking,
            "auth_mode": settings.auth_mode,
            "key_store": settings.key_store,
            "conversation_store": settings.conversation_store,
            "client_history_policy": settings.client_history_policy,
            "ctx_per_slot": settings.ctx_per_slot,
            "admission_limit": settings.admission_limit,
            "admission_counter": settings.admission_counter,
            "in_flight": await admission.in_flight(),
            "max_output_tokens": settings.max_output_tokens,
            "max_tokens_policy": settings.max_tokens_policy,
            "max_input_tokens": settings.max_input_tokens,
            "input_cap_mode": settings.input_cap_mode,
            "input_caps": {pool.name: pipeline.input_cap(pool.name).log_fields() for pool in pools},
            "token_count_mode": settings.token_count_mode,
            "rate_limit_enabled": settings.rate_limit_enabled,
            "rate_limit_backend": settings.rate_limit_backend,
            "anonymous_tier": settings.anonymous_tier,
            "otpm_charge_every_n": settings.otpm_charge_every_n,
            "otpm_exhaustion_policy": settings.otpm_exhaustion_policy,
            "ratelimit_fail_mode": settings.ratelimit_fail_mode,
            "redis_degraded": redis_health.degraded,
        }

    # Conformance F1: outermost, so the token is out of the scope before
    # anything (routing, logs, uvicorn's access log) reads the path.
    app.add_middleware(GraderUrlMiddleware, sha256_hex=settings.grader_url_sha256,
                       expires=settings.grader_url_expires, metrics=metrics, clock=clock)
    return app
