"""The chat pipeline: everything between "we know who is calling" and the
answer, shared by POST /v1/chat (stateless, client-held history) and
POST /v1/conversations/{id}/messages (server-held history, Phase 3c).

Request path (cheapest checks first; nothing below the admission step runs
without a lease, and every lease is released in a finally):
  2. max_tokens cap         max_output_tokens, policy reject (400) | clamp
  3. input-length cap       min(max_input_tokens, fits one slot), real tokens      400
  4. SafetyFilter.input     (Strategy)                                             400
  5. RateLimiter.check      per-user RPM / ITPM / OTPM buckets + concurrency cap
                            (Redis, one Lua call)                        429 rate_limited
  6. AdmissionCounter       global in-flight limit (Redis leases)        429 overloaded
                            (a rejection here refunds step 5's charge)
  7. Stream from llama-server over the internal ALB (always streamed upstream,
     so time-to-first-token is measured even for non-streaming clients).
     If the client disconnects, the upstream stream is closed so llama-server
     frees the slot (Scenario C), for streaming AND non-streaming clients.
  8. SafetyFilter.output    (StreamGuard: checked as text accumulates; with
                            safety_mode=layered the last safety_holdback_chars
                            normalized characters are held back until the next
                            check passes); OTPM charged every
                            otpm_charge_every_n tokens as they stream
  9. Settle: reconcile ITPM / OTPM with llama-server's real usage, release
     the user's concurrency lease and the admission lease (always, shielded)
 10. Emit metrics (CloudWatch Embedded Metric Format on stdout)

TurnHooks.on_finish runs EXACTLY ONCE per run(), on every path (rejected
before admission, finished, cut, blocked, client gone), shielded from
cancellation. The conversation endpoint saves the assistant turn and releases
its turn lock there.
"""

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field

import anyio
import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.auth import Identity
from app.config import Settings
from app.inference_client import InferenceClient, UpstreamError, new_stats
from app.input_cap import InputCap, estimated_cap
from app.metrics import Metrics, log
from app.pools import FAST, PoolRouter, PoolUnavailable, Route
from app.ratelimit import Decision, Limits, OutputMeter, RateLimiter, seconds_until
from app.reserved_tokens import Hit
from app.safety import Block, SafetyFilter, StreamGuard
from app.stats import NoopStatsRecorder, StatsRecorder
from app.tokens import TokenCount, TokenCounter, estimate_tokens

# Upstream statuses that mean "this pool cannot take the request right now"
# (connection refused/unreachable, ALB with no healthy target, llama-server
# still loading): before the first token the request may move to fast.
POOL_DOWN_STATUSES = (502, 503)

# Status logged when the client went away before the answer was complete
# (nginx convention; never sent, the client is gone).
CLIENT_CLOSED = 499
BLOCKED_TEXT = "I can't share that."

RATE_LIMIT_DETAILS = {
    "rpm": "requests per minute limit reached",
    "itpm": "input tokens per minute limit reached",
    "otpm": "output tokens per minute limit reached (or the balance is in debt from an earlier answer)",
    "concurrency": "too many requests in flight for this user",
}


def public_stats(stats: dict) -> dict:
    return {
        "output_tokens": stats["output_tokens"],
        "thinking_tokens": stats["thinking_tokens"],
        "ttft_ms": round(stats["ttft_ms"], 1) if stats["ttft_ms"] is not None else None,
        "total_ms": stats.get("total_ms"),
        "tokens_per_second": stats.get("tokens_per_second"),
    }


def sse(obj: dict) -> str:
    return "data: {}\n\n".format(json.dumps(obj))


def error(status: int, body: dict, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=headers)


def ratelimit_headers(decision: Decision | None) -> dict[str, str]:
    """x-ratelimit-* headers: the user's limits and what is left after this
    request's up-front charge. None when limits are off or Redis is down."""
    if decision is None or not decision.remaining:
        return {}
    lim, rem = decision.limits, decision.remaining
    return {
        "x-ratelimit-limit-requests": str(lim.rpm),
        "x-ratelimit-remaining-requests": str(rem["requests"]),
        "x-ratelimit-limit-input-tokens": str(lim.itpm),
        "x-ratelimit-remaining-input-tokens": str(rem["input_tokens"]),
        "x-ratelimit-limit-output-tokens": str(lim.otpm),
        "x-ratelimit-remaining-output-tokens": str(rem["output_tokens"]),
        "x-ratelimit-limit-concurrency": str(lim.concurrency),
        "x-ratelimit-remaining-concurrency": str(rem["concurrency"]),
    }


class ManagedStreamingResponse(StreamingResponse):
    """StreamingResponse that ALWAYS closes its body generator and runs
    `on_close`, however the response ends: finished, client disconnected
    (Starlette cancels the send loop), or never started. Plain
    StreamingResponse leaves an abandoned generator to the garbage collector,
    which would hold the upstream stream (a llama-server slot) and the
    admission lease until then."""

    def __init__(self, content: AsyncIterator[str], on_close: Callable[[], Awaitable[None]], **kwargs):
        super().__init__(content, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()  # type: ignore[union-attr]
                await self._on_close()


@dataclass
class TurnResult:
    """What happened to one run(), for TurnHooks.on_finish.

    admitted: False when rejected before generation (400 / 429 / 401...).
    text: what the CLIENT saw (the placeholder when blocked).
    truncated_reason: None for a complete answer, else length |
      client_disconnect | otpm_cut | upstream_error | blocked."""

    admitted: bool
    status: int
    text: str = ""
    output_tokens: int = 0
    blocked: bool = False
    blocked_layer: str | None = None
    truncated_reason: str | None = None
    model: str | None = None  # Phase 6: the pool that answered
    fallback_reason: str | None = None  # Phase 6: why fast answered a smart request

    @property
    def truncated(self) -> bool:
        return self.truncated_reason is not None


@dataclass
class TurnHooks:
    on_admitted: Callable[[], Awaitable[None]] | None = None
    on_finish: Callable[[TurnResult], Awaitable[None]] | None = None
    # Added to the non-stream body and to the stream's "done" event.
    extra: dict = field(default_factory=dict)
    # Conversation endpoint: report "truncated" / "truncated_reason" to the client.
    report_truncation: bool = False


class ChatPipeline:
    def __init__(self, settings: Settings, metrics: Metrics, safety: SafetyFilter, rate_limiter: RateLimiter,
                 pools: PoolRouter, state: dict, stats: StatsRecorder | None = None):
        self.settings = settings
        self.stats = stats or NoopStatsRecorder()  # Phase 5 admin counters (fire-and-forget)
        self.metrics = metrics
        self.safety = safety
        self.rate_limiter = rate_limiter
        self.pools = pools  # Phase 6: one admission counter + clients per model pool
        self.state = state  # "inference", "tokens", "system_tokens" (filled by the app lifespan)

    # ------------------------------------------------------------------ helpers
    def inference(self) -> InferenceClient:
        return self.state["inference"]

    def tokens(self, pool: str = FAST) -> TokenCounter:
        counter = self.pools[pool].tokens
        return counter if counter is not None else self.state["tokens"]

    def client(self, pool: str = FAST) -> InferenceClient:
        client = self.pools[pool].client
        return client if client is not None else self.inference()

    def upstream_messages(self, messages: list[dict]) -> list[dict]:
        return [{"role": "system", "content": self.settings.system_prompt}] + messages

    async def system_prompt_tokens(self, pool: str = FAST) -> int:
        """Our system prompt is part of every prompt llama-server processes,
        so the ITPM estimate includes it. Counted once per pool with /tokenize
        (41 tokens LOCAL incl. the 4-token template allowance; each pool's own
        tokenizer, in case model_key_smart is another family); chars/4 until that works."""
        key = "system_tokens" if pool == FAST else "system_tokens:" + pool
        if key in self.state:
            return self.state[key]
        msgs = [{"role": "system", "content": self.settings.system_prompt}]
        try:
            self.state[key] = await self.tokens(pool).tokenize(msgs)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return estimate_tokens(msgs)
        log(event="system_prompt_tokens", pool=pool, tokens=self.state[key])
        return self.state[key]

    def input_cap(self, pool: str = FAST) -> InputCap:
        """The cap in force for one pool (app/input_cap.py): measured once the
        pool's llama-server answered, a conservative estimate until then."""
        caps = self.state.setdefault("input_caps", {})
        if pool not in caps:
            caps[pool] = estimated_cap(self.settings, pool, self.pools[pool].spec.ctx_per_slot)
        return caps[pool]

    def input_limit(self, route: Route) -> int:
        """gpu_fallback=cpu may move the request to fast after the check: then
        the input must fit both pools."""
        limit = self.input_cap(route.served).tokens
        if self.pools.can_fall_back(route):
            limit = min(limit, self.input_cap(FAST).tokens)
        return limit

    def limits_for(self, identity: Identity) -> Limits:
        base = self.settings.rate_limit_tiers.get(identity.tier)
        if base is None:
            log(event="unknown_tier", user_id=identity.user_id, tier=identity.tier)
            base = self.settings.rate_limit_tiers["free"]
        return base.with_overrides(dict(identity.limits))

    def rate_limited(self, identity: Identity, decision: Decision) -> JSONResponse:
        self.metrics.emit_dims({"LimitType": decision.limit or "unknown"}, RateLimited429=1)
        if decision.limit and decision.limit != "unavailable":
            self.stats.record(identity.user_id, identity.tier, **{"429:" + decision.limit: 1})
        log(event="rate_limited", user_id=identity.user_id, tier=identity.tier, limit=decision.limit,
            retry_after_s=decision.retry_after_s, remaining=decision.remaining)
        headers = {"Retry-After": str(decision.retry_after_s), **ratelimit_headers(decision)}
        if decision.limit == "unavailable":
            return error(503, {"error": "rate_limiter_unavailable", "limit": "unavailable",
                               "detail": "rate limiter unavailable (ratelimit_fail_mode=closed)",
                               "retry_after_s": decision.retry_after_s}, headers)
        return error(429, {"error": "rate_limited", "limit": decision.limit,
                           "detail": RATE_LIMIT_DETAILS.get(decision.limit or "", ""),
                           "tier": identity.tier, "retry_after_s": decision.retry_after_s}, headers)

    def log_redis_timing(self, identity: Identity, timing: dict[str, float], meter: OutputMeter | None) -> None:
        """What the shared state costs one request (Redis round trips when the
        backends are redis). before_first_token = check + admission: added to
        TTFT. stream: charges inline with the tokens. settle + release run
        after the answer (non-stream: before the response is sent)."""
        ms = {k: round(v * 1000, 3) for k, v in timing.items()}
        stream_ms = round(meter.seconds * 1000, 3) if meter is not None else 0.0
        log(event="redis_timing", user_id=identity.user_id,
            backend=self.settings.rate_limit_backend if self.rate_limiter.enabled else "off",
            admission_counter=self.settings.admission_counter,
            check_ms=ms.get("check"), admission_ms=ms.get("admission"),
            stream_ms=stream_ms, stream_calls=meter.calls if meter is not None else 0,
            settle_ms=ms.get("settle"), release_ms=ms.get("release"),
            before_first_token_ms=round(ms.get("check", 0) + ms.get("admission", 0), 3),
            total_ms=round(sum(ms.values()) + stream_ms, 3))

    async def settle_usage(self, identity: Identity, decision: Decision, meter: OutputMeter | None,
                           input_charge: int, stats: dict) -> None:
        """Reconcile the up-front estimate and the streamed charges with
        llama-server's real usage (prompt_tokens INCLUDES prompt-cache hits:
        we charge the full prompt; cached tokens are logged separately), and
        release the user's concurrency lease."""
        if not self.rate_limiter.enabled or decision.degraded:
            return
        real_input = stats["prompt_tokens"] if stats.get("prompt_tokens") is not None else input_charge
        output = stats["output_tokens"]
        streamed = meter.charged if meter is not None else 0
        input_delta, output_delta = real_input - input_charge, output - streamed
        balance = await self.rate_limiter.settle(identity.user_id, decision, input_delta, output_delta)
        self.metrics.emit_dims({"Direction": "output"}, TokensCharged=output)
        self.metrics.emit_dims({"Direction": "input"}, TokensReconciled=input_delta)
        if stats.get("cached_tokens") is not None:
            self.metrics.emit(CachedPromptTokens=stats["cached_tokens"])
        log(event="rate_limit_settled", user_id=identity.user_id, tier=identity.tier,
            input_estimate=input_charge, prompt_tokens=stats.get("prompt_tokens"),
            cached_tokens=stats.get("cached_tokens"), input_delta=input_delta, output_tokens=output,
            output_streamed=streamed, otpm_balance=round(balance, 1) if balance != math.inf else None,
            in_debt=balance < 0)

    def input_too_long(self, identity: Identity, count: TokenCount | None, source: str,
                       limit: int | None = None) -> JSONResponse:
        limit = self.input_cap().tokens if limit is None else limit
        self.metrics.emit(InputTooLong=1)
        fields = {
            "estimated_tokens": count.estimated_tokens if count else None,
            "counted_tokens": count.counted_tokens if count else None,
            "method": count.method if count else None,
        }
        log(event="input_too_long", user_id=identity.user_id, source=source, limit=limit, **fields)
        return error(400, {
            "error": "input_too_long",
            "detail": "the messages are longer than this deployment accepts ({} tokens)".format(limit),
            "limit": limit,
            **fields,
        })

    def reserved_token_rejected(self, identity: Identity, hit: Hit, where: str) -> JSONResponse:
        self.metrics.emit(ReservedTokenRejected=1)
        log(event="reserved_token_rejected", user_id=identity.user_id, token=hit.token, message_index=hit.index,
            role=hit.role, normalized=hit.normalized, where=where, source=self.state["reserved"].source)
        return error(400, {
            "error": "reserved_token_in_content",
            "detail": "message content contains the model's control token {} (or a spaced / look-alike form "
                      "of it); remove it or write it differently".format(hit.token),
            "token": hit.token,
            "message_index": hit.index,
            "where": where,
        })

    def finish_metrics(self, stats: dict, status: int) -> None:
        total_ms = (time.time() - stats["start"]) * 1000
        stats["total_ms"] = round(total_ms, 1)
        gen_s = max((total_ms - (stats["ttft_ms"] or 0)) / 1000, 0.001)
        tps = stats["output_tokens"] / gen_s if stats["output_tokens"] else 0.0
        stats["tokens_per_second"] = round(tps, 2)
        values: dict[str, float] = {"TotalMs": total_ms, "OutputTokens": stats["output_tokens"]}
        if stats["ttft_ms"] is not None:
            values["TTFTms"] = stats["ttft_ms"]
            values["OutputTokensPerSecond"] = tps
        if status >= 500:
            values["UpstreamErrors"] = 1
        if status == CLIENT_CLOSED:
            values["ClientDisconnects"] = 1
        self.metrics.emit_dims({"Pool": stats.get("model_served") or FAST}, **values)
        count: TokenCount | None = stats.get("input_count")
        log(
            event="request_complete",
            status=status,
            user_id=stats["user_id"],
            stream=stats["stream"],
            output_tokens=stats["output_tokens"],
            thinking_tokens=stats["thinking_tokens"],
            ttft_ms=round(stats["ttft_ms"], 1) if stats["ttft_ms"] is not None else None,
            total_ms=stats["total_ms"],
            tokens_per_second=stats["tokens_per_second"],
            estimated_tokens=count.estimated_tokens if count else None,
            counted_tokens=count.counted_tokens if count else None,
            count_method=count.method if count else None,
            prompt_tokens=stats.get("prompt_tokens"),
            cached_tokens=stats.get("cached_tokens"),
            finish_reason=stats.get("finish_reason"),
            model_requested=stats.get("model_requested"),
            model_served=stats.get("model_served"),
            fallback_reason=stats.get("fallback_reason"),
            client_ttft_ms=round(stats["client_ttft_ms"], 1) if stats.get("client_ttft_ms") is not None else None,
            holdback_chars=self.safety.holdback_chars,
        )
        if status == CLIENT_CLOSED:
            log(event="client_disconnect", user_id=stats["user_id"], stream=stats["stream"],
                output_tokens=stats["output_tokens"], total_ms=stats["total_ms"])

    def safety_blocked(self, identity: Identity, stage: str, block: Block) -> None:
        self.metrics.emit(SafetyBlocks=1)
        self.metrics.emit_dims({"Layer": block.layer}, SafetyLayerBlocks=1)
        log(event="safety_block", stage=stage, user_id=identity.user_id, reason=block.reason, layer=block.layer)

    @staticmethod
    def complete_reason(stats: dict) -> str | None:
        """A finished answer is still truncated when it hit max_tokens."""
        return "length" if stats.get("finish_reason") == "length" else None

    def route(self, model: str) -> Route:
        """Which pool serves `model`. Raises PoolUnavailable."""
        return self.pools.route(model)

    def note_fallback(self, identity: Identity, route: Route, status: int | None = None) -> None:
        self.metrics.emit_dims({"Pool": route.requested, "Reason": route.fallback_reason or "unknown"},
                               PoolFallbacks=1)
        log(event="pool_fallback", user_id=identity.user_id, model=route.requested, served=route.served,
            reason=route.fallback_reason, upstream_status=status)

    def pool_unavailable(self, identity: Identity, exc: PoolUnavailable) -> JSONResponse:
        self.metrics.emit_dims({"Pool": exc.requested}, PoolUnavailable=1)
        log(event="pool_unavailable", user_id=identity.user_id, model=exc.requested, reason=exc.reason)
        retry = self.settings.admission_retry_after_s
        return error(503, {"error": "pool_unavailable", "model": exc.requested, "reason": exc.reason,
                           "detail": "the {} model is not available right now".format(exc.requested),
                           "retry_after_s": retry},
                     {"Retry-After": str(retry)})

    async def rejected_unavailable(self, identity: Identity, exc: PoolUnavailable, hooks: TurnHooks) -> Response:
        resp = self.pool_unavailable(identity, exc)
        if hooks.on_finish is not None:
            with anyio.CancelScope(shield=True):
                await hooks.on_finish(TurnResult(admitted=False, status=resp.status_code))
        return resp

    # -------------------------------------------------------------------- run
    async def run(self, identity: Identity, messages: list[dict], max_tokens: int, stream: bool,
                  request: Request, hooks: TurnHooks | None = None,
                  safety_messages: list[dict] | None = None, model: str | None = None,
                  route: Route | None = None) -> Response:
        """messages: what llama-server gets after the system prompt.
        safety_messages: what the input filter checks (default: messages; the
        conversation endpoint checks only the NEW user message, history was
        checked when it was new).
        model: the request's pool (Phase 6). None = fast, and the /v1/chat body
        keeps exactly the professor's keys (the pool is in x-model-pool only);
        when a client names a pool, "model" (served) and "fallback" are added.
        route: already chosen by the caller (the conversation endpoint routes
        first: its history budget depends on the pool)."""
        hooks = hooks or TurnHooks()
        settings, metrics = self.settings, self.metrics

        # 1b. Model pool (Phase 6).
        if route is None:
            try:
                route = self.route(model or FAST)
            except PoolUnavailable as exc:
                return await self.rejected_unavailable(identity, exc, hooks)
        pool_name = route.served  # the pool that counts tokens (same tokenizer family across pools)
        pool_headers = {"x-model-pool": route.served}

        async def rejected(resp: Response) -> Response:
            resp.headers.update(pool_headers)
            if hooks.on_finish is not None:
                with anyio.CancelScope(shield=True):
                    await hooks.on_finish(TurnResult(admitted=False, status=resp.status_code))
            return resp

        # 2. Output budget.
        if max_tokens > settings.max_output_tokens:
            if settings.max_tokens_policy == "reject":
                metrics.emit(MaxTokensRejected=1)
                log(event="max_tokens_rejected", user_id=identity.user_id, requested=max_tokens,
                    limit=settings.max_output_tokens)
                return await rejected(error(400, {
                    "error": "max_tokens_too_large",
                    "detail": "max_tokens must be <= {}".format(settings.max_output_tokens),
                    "limit": settings.max_output_tokens,
                    "requested": max_tokens,
                }))
            log(event="max_tokens_clamped", user_id=identity.user_id, requested=max_tokens,
                limit=settings.max_output_tokens)
            max_tokens = settings.max_output_tokens

        # 2b. Reserved tokens (DEF-16): the model's special-token text in any
        #     message (history included) would be parsed as a real role marker.
        #     Before counting, so marker-laden content costs no /tokenize call.
        reserved = self.state.get("reserved")
        if reserved is not None and settings.safety_mode != "off":
            hit = reserved.find(messages)
            if hit is not None:
                history_len = len(messages) - len(safety_messages) if safety_messages is not None else 0
                where = "history" if hit.index < history_len else "request"
                return await rejected(self.reserved_token_rejected(identity, hit, where))

        # 3. Input length (Scenario B), in real tokens.
        count = await self.tokens(pool_name).count(messages)
        if count.method == "estimate_fallback":
            metrics.emit(TokenizeFallbacks=1)
            log(event="tokenize_failed", user_id=identity.user_id, estimated_tokens=count.estimated_tokens,
                fallback_tokens=count.tokens)
        input_limit = self.input_limit(route)
        if count.tokens > input_limit:
            return await rejected(self.input_too_long(identity, count, "gateway", input_limit))

        # 4. Input safety.
        block = self.safety.check_input(safety_messages if safety_messages is not None else messages)
        if block:
            self.safety_blocked(identity, "input", block)
            return await rejected(error(400, {"error": "blocked", "reason": block.reason, "layer": block.layer},
                                        {"x-safety-layer": block.layer}))

        # 5. Per-user rate limits. The input charge is the 3a count of the
        #    messages plus our system prompt; settled at the end.
        limits = self.limits_for(identity)
        rate_limiter = self.rate_limiter
        input_charge = count.tokens + await self.system_prompt_tokens(pool_name) if rate_limiter.enabled else 0
        timing: dict[str, float] = {}
        t0 = time.perf_counter()
        decision = await rate_limiter.check(identity.user_id, limits, input_charge)
        timing["check"] = time.perf_counter() - t0
        if not decision.allowed:
            return await rejected(self.rate_limited(identity, decision))
        if rate_limiter.enabled and not decision.degraded:
            metrics.emit_dims({"Direction": "input"}, TokensCharged=input_charge)

        # 6. Admission to the pool (per-pool in-flight limit).
        admission = route.pool.admission
        t0 = time.perf_counter()
        lease = await admission.try_acquire()
        if lease is None and self.pools.can_fall_back(route):
            # gpu_fallback=cpu: the smart pool is full, the fast pool may have room.
            fast = self.pools[FAST]
            lease = await fast.admission.try_acquire()
            if lease is not None:
                route, admission = Route(fast, route.requested, "full"), fast.admission
        timing["admission"] = time.perf_counter() - t0
        if lease is None:
            # Not the user's fault: refund the input charge, free the user's lease.
            with anyio.CancelScope(shield=True):
                if rate_limiter.enabled and not decision.degraded:
                    await rate_limiter.settle(identity.user_id, decision, -input_charge, 0)
            metrics.emit_dims({"Pool": route.requested}, AdmissionRejected=1)
            metrics.emit_dims({"LimitType": "overloaded"}, RateLimited429=1)
            self.stats.record(identity.user_id, identity.tier, **{"429:overloaded": 1})
            log(event="admission_rejected", user_id=identity.user_id, pool=pool_name, limit=admission.limit,
                in_flight=await admission.in_flight())
            return await rejected(error(
                429,
                {"error": "overloaded", "limit": "overloaded",
                 "detail": "the service is at capacity, retry later",
                 "retry_after_s": settings.admission_retry_after_s},
                {"Retry-After": str(settings.admission_retry_after_s)},
            ))

        self.stats.record(identity.user_id, identity.tier, admitted=1)
        stats = new_stats(identity.user_id, stream)
        stats["input_count"] = count
        stats["input_limit"] = input_limit
        held = {"admission": admission, "lease": lease}
        result = TurnResult(admitted=True, status=200)

        def apply_route(r: Route) -> None:
            """Where the answer comes from: stats, result, the pool fields and header."""
            stats["model_requested"], stats["model_served"] = r.requested, r.served
            stats["fallback_reason"] = r.fallback_reason
            stats["client"] = self.client(r.served)
            result.model, result.fallback_reason = r.served, r.fallback_reason
            pool_headers["x-model-pool"] = r.served
            if model is not None:
                hooks.extra.update({"model": r.served, "fallback": r.fallback})
                if hooks.report_truncation:  # the conversation endpoint (the UI badge) also gets why
                    hooks.extra["fallback_reason"] = r.fallback_reason

        apply_route(route)
        if route.fallback:
            self.note_fallback(identity, route)

        async def on_pool_error(exc: UpstreamError) -> InferenceClient | None:
            """The pool failed before the first token (502/503: unreachable,
            no healthy target, loading). Mark it down; with gpu_fallback=cpu move
            a smart request to fast ONCE, if fast has room."""
            nonlocal route
            route.pool.health.mark_down("upstream_{}".format(exc.status))
            if not self.pools.can_fall_back(route):
                return None
            fast = self.pools[FAST]
            new_lease = await fast.admission.try_acquire()
            if new_lease is None:
                return None
            old_admission, old_lease = held["admission"], held["lease"]
            held.update(admission=fast.admission, lease=new_lease)
            with anyio.CancelScope(shield=True):
                await old_admission.release(old_lease)
            route = Route(fast, route.requested, "upstream_error")
            apply_route(route)
            self.note_fallback(identity, route, exc.status)
            return fast.client

        stats["on_pool_error"] = on_pool_error
        meter = None
        if rate_limiter.enabled and not decision.degraded:
            meter = OutputMeter(rate_limiter, identity.user_id, limits, settings.otpm_charge_every_n,
                                settings.otpm_exhaustion_policy)
        headers = {**ratelimit_headers(decision), **pool_headers}

        finished = False

        async def finish_request() -> None:
            """Every exit path, exactly once, shielded by the callers. The stream
            path calls it BEFORE its final event (so "done" means the turn is
            settled and saved) and again from on_close (a no-op then; the real
            call when the client left mid-stream)."""
            nonlocal finished
            if finished:
                return
            finished = True
            t0 = time.perf_counter()
            try:
                await self.settle_usage(identity, decision, meter, input_charge, stats)
            finally:
                t1 = time.perf_counter()
                try:
                    await held["admission"].release(held["lease"])
                finally:
                    timing["settle"], timing["release"] = t1 - t0, time.perf_counter() - t1
                    self.log_redis_timing(identity, timing, meter)
                    result.output_tokens = stats["output_tokens"]
                    prompt = stats.get("prompt_tokens")
                    self.stats.record(identity.user_id, identity.tier,
                                      input_tokens=prompt if prompt is not None else count.tokens,
                                      output_tokens=stats["output_tokens"] or 0)
                    if hooks.on_finish is not None:
                        await hooks.on_finish(result)

        try:
            if hooks.on_admitted is not None:
                await hooks.on_admitted()
        except BaseException:
            result.admitted = False
            with anyio.CancelScope(shield=True):
                await finish_request()
            raise

        upstream = self.upstream_messages(messages)
        if stream:
            return ManagedStreamingResponse(
                self.stream_events(upstream, max_tokens, stats, identity, meter, result, hooks,
                                   before_final=finish_request),
                on_close=finish_request, media_type="text/event-stream", headers=headers,
            )

        try:
            resp = await self.non_stream(upstream, max_tokens, stats, identity, request, meter, result, hooks)
        finally:
            with anyio.CancelScope(shield=True):
                await finish_request()
        if isinstance(resp, dict):
            resp = JSONResponse(resp)
        resp.headers.update(headers)
        return resp

    def generate(self, upstream: list[dict], max_tokens: int, stats: dict, meter: OutputMeter | None,
                 guard: StreamGuard):
        """llama-server's events through the StreamGuard: ("delta", text the
        client may see now), ("blocked", Block), ("rate_limited", "otpm").
        Held-back text is released when generation ends: at the natural end,
        before an OTPM cut and before an upstream error (every prefix was
        already checked and nothing more follows); NOT when the client left."""
        return self._guarded(upstream, max_tokens, stats, meter, guard)

    async def _guarded(self, upstream, max_tokens, stats, meter, guard: StreamGuard):
        def released(text: str) -> str:
            if text and stats.get("client_ttft_ms") is None:
                stats["client_ttft_ms"] = (time.time() - stats["start"]) * 1000
            return text

        client: InferenceClient = stats.get("client") or self.inference()
        while True:
            retry_client: InferenceClient | None = None
            events = client.generate(upstream, max_tokens, self.settings.enable_thinking, stats, meter)
            async with aclosing(events):
                try:
                    async for kind, value in events:
                        if kind == "delta":
                            out, block = guard.feed(value)
                            if block:
                                yield ("blocked", block)
                                return
                            if out:
                                yield ("delta", released(out))
                        elif kind == "rate_limited":
                            rest = guard.finish()
                            if rest:
                                yield ("delta", released(rest))
                            yield (kind, value)
                            return
                except UpstreamError as exc:
                    # Phase 6: nothing generated yet and the pool looks down ->
                    # the pipeline may move the request to fast (once).
                    on_error = stats.get("on_pool_error")
                    if on_error is not None and stats["ttft_ms"] is None and exc.status in POOL_DOWN_STATUSES:
                        stats["on_pool_error"] = None
                        retry_client = await on_error(exc)
                    if retry_client is None:
                        rest = guard.finish()
                        if rest:
                            yield ("delta", released(rest))
                        raise
            if retry_client is None:
                break
            client = retry_client
        rest = guard.finish()
        if rest:
            yield ("delta", released(rest))

    def truncation_fields(self, result: TurnResult, hooks: TurnHooks) -> dict:
        if not hooks.report_truncation:
            return {}
        return {"truncated": result.truncated, "truncated_reason": result.truncated_reason}

    async def non_stream(self, upstream: list[dict], max_tokens: int, stats: dict, identity: Identity,
                         request: Request, meter: OutputMeter | None, result: TurnResult,
                         hooks: TurnHooks) -> Response | dict:
        """NO bytes reach the client (or the ALB) until generation finishes
        (Scenario C). A watcher polls for a client disconnect meanwhile and
        cancels generation, which closes the upstream stream and frees the slot."""
        parts: list[str] = []
        outcome: dict = {"blocked": None, "error": None, "disconnected": False, "rate_limited": False}
        guard = StreamGuard(self.safety)

        async def collect() -> None:
            try:
                async with aclosing(self.generate(upstream, max_tokens, stats, meter, guard)) as events:
                    async for kind, value in events:
                        if kind == "delta":
                            parts.append(value)
                        elif kind == "blocked":
                            outcome["blocked"] = value
                        elif kind == "rate_limited":
                            outcome["rate_limited"] = True
                            break
            except UpstreamError as exc:
                outcome["error"] = exc

        async with anyio.create_task_group() as tg:

            async def watch_disconnect() -> None:
                while True:
                    await anyio.sleep(self.settings.disconnect_poll_s)
                    if await request.is_disconnected():
                        outcome["disconnected"] = True
                        tg.cancel_scope.cancel()
                        return

            tg.start_soon(watch_disconnect)
            await collect()
            tg.cancel_scope.cancel()

        # The client never sees partial text on the non-stream path; the
        # conversation store still keeps what was generated (marked truncated).
        result.text = "".join(parts)
        if outcome["disconnected"]:
            result.status, result.truncated_reason = CLIENT_CLOSED, "client_disconnect"
            self.finish_metrics(stats, CLIENT_CLOSED)
            return Response(status_code=CLIENT_CLOSED)

        exc = outcome["error"]
        if exc is not None:
            result.status, result.truncated_reason = exc.status, "upstream_error"
            self.finish_metrics(stats, exc.status)
            if exc.context_exceeded:
                return self.input_too_long(identity, stats.get("input_count"), "inference",
                                           stats.get("input_limit"))
            return error(exc.status, {"error": "upstream", "detail": exc.message})

        if outcome["rate_limited"]:
            # otpm_exhaustion_policy=cut: a non-stream client gets no partial answer.
            assert meter is not None
            result.status, result.truncated_reason = 429, "otpm_cut"
            self.finish_metrics(stats, 429)
            log(event="otpm_cut", user_id=identity.user_id, output_tokens=stats["output_tokens"], stream=False)
            return self.rate_limited(identity, Decision(
                False, meter.limits, limit="otpm",
                retry_after_s=seconds_until(meter.balance, 1, meter.limits.otpm)))

        if outcome["blocked"]:
            block: Block = outcome["blocked"]
            self.safety_blocked(identity, "output", block)
            result.text, result.blocked, result.truncated_reason = BLOCKED_TEXT, True, "blocked"
            result.blocked_layer = block.layer
            self.finish_metrics(stats, 200)
            # The layer goes in a header: the /v1/chat body keys are the contract.
            return JSONResponse({"text": BLOCKED_TEXT, "blocked": True, **public_stats(stats),
                                 **self.truncation_fields(result, hooks), **hooks.extra},
                                headers={"x-safety-layer": block.layer})

        result.truncated_reason = self.complete_reason(stats)
        self.finish_metrics(stats, 200)
        return {"text": result.text, "blocked": False, **public_stats(stats),
                **self.truncation_fields(result, hooks), **hooks.extra}

    async def stream_events(self, upstream: list[dict], max_tokens: int, stats: dict, identity: Identity,
                            meter: OutputMeter | None, result: TurnResult, hooks: TurnHooks,
                            before_final: Callable[[], Awaitable[None]] | None = None):
        """finish_metrics runs exactly once per request, before the final event.
        before_final (settle usage, release admission, on_finish: the saved
        conversation turn) also runs before the final event, so a client that
        reloads on "done" or on the blocked error sees the saved turn."""

        async def settle() -> None:
            if before_final is not None:
                with anyio.CancelScope(shield=True):
                    await before_final()

        cut = False
        sent: list[str] = []
        guard = StreamGuard(self.safety)
        try:
            async with aclosing(self.generate(upstream, max_tokens, stats, meter, guard)) as events:
                async for kind, value in events:
                    if kind == "delta":
                        sent.append(value)
                        result.text = "".join(sent)
                        yield sse({"type": "delta", "text": value})
                    elif kind == "rate_limited":
                        cut = True
                        break
                    elif kind == "blocked":
                        # The text before this point was ALREADY sent to the client
                        # (with holdback 0 that can include the start of the secret).
                        self.safety_blocked(identity, "output_stream", value)
                        result.text, result.blocked, result.truncated_reason = BLOCKED_TEXT, True, "blocked"
                        result.blocked_layer = value.layer
                        self.finish_metrics(stats, 200)
                        await settle()
                        yield sse({"type": "error", "error": "blocked", "reason": value.reason, "layer": value.layer})
                        return
        except (GeneratorExit, asyncio.CancelledError):
            # The client went away (Starlette cancelled the send loop, or the
            # response closed this generator). Leaving the `aclosing` block has
            # already closed the upstream stream, so llama-server frees the slot.
            result.status, result.truncated_reason = CLIENT_CLOSED, "client_disconnect"
            self.finish_metrics(stats, CLIENT_CLOSED)
            raise
        except UpstreamError as exc:
            result.status, result.truncated_reason = exc.status, "upstream_error"
            self.finish_metrics(stats, exc.status)
            if exc.context_exceeded:
                self.metrics.emit(InputTooLong=1)
                limit = stats.get("input_limit", self.settings.max_input_tokens)
                log(event="input_too_long", user_id=identity.user_id, source="inference", limit=limit)
                yield sse({"type": "error", "error": "input_too_long", "status": 400, "limit": limit})
            else:
                yield sse({"type": "error", "error": "upstream", "status": exc.status, "detail": exc.message})
        else:
            if cut:
                # otpm_exhaustion_policy=cut: the upstream stream is closed (slot freed).
                assert meter is not None
                result.status, result.truncated_reason = 429, "otpm_cut"
                self.finish_metrics(stats, 429)
                self.metrics.emit_dims({"LimitType": "otpm"}, RateLimited429=1)
                log(event="otpm_cut", user_id=identity.user_id, output_tokens=stats["output_tokens"], stream=True)
                yield sse({"type": "error", "error": "rate_limited", "limit": "otpm", "status": 429,
                           "retry_after_s": seconds_until(meter.balance, 1, meter.limits.otpm)})
            else:
                result.truncated_reason = self.complete_reason(stats)
                self.finish_metrics(stats, 200)
        await settle()
        yield sse({"type": "done", **public_stats(stats), **self.truncation_fields(result, hooks), **hooks.extra})
