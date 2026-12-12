"""HTTP routes. create_app() wires the pieces (Factory) from Settings.

Request path for POST /v1/chat (cheapest checks first; nothing below the
admission step runs without a lease, and every lease is released in a finally):
  1. Authenticator          auth_mode none (body user_id) | api_key (key record)   401
  2. max_tokens cap         max_output_tokens, policy reject (400) | clamp
  3. input-length cap       max_input_tokens in real tokens (estimate/tokenize)    400
  4. SafetyFilter.input     (Strategy)                                             400
  5. RateLimiter.check      (hook; Redis token buckets in Phase 3b)
  6. AdmissionCounter       global in-flight limit -> 429 + Retry-After
  7. Stream from llama-server over the internal ALB (always streamed upstream,
     so time-to-first-token is measured even for non-streaming clients).
     If the client disconnects, the upstream stream is closed so llama-server
     frees the slot (Scenario C), for streaming AND non-streaming clients.
  8. SafetyFilter.output    (checked as text accumulates)
  9. Emit metrics (CloudWatch Embedded Metric Format on stdout)
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager

import anyio
import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.admission import (
    AdmissionCounter,
    FailoverAdmissionCounter,
    InMemoryAdmissionCounter,
    LeaseRenewer,
    RedisIncrAdmissionCounter,
    RedisLeaseAdmissionCounter,
)
from app.auth import Authenticator, AuthError, Identity, InMemoryKeyStore
from app.config import Settings
from app.inference_client import InferenceClient, UpstreamError, new_stats
from app.metrics import Metrics, log
from app.ratelimit import NoopRateLimiter, RateLimiter
from app.redis_util import REDIS_ERRORS, RedisHealth, make_redis
from app.safety import make_safety_filter
from app.schemas import ChatRequest
from app.tokens import TokenCount, TokenCounter

# Status logged when the client went away before the answer was complete
# (nginx convention; never sent, the client is gone).
CLIENT_CLOSED = 499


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


def make_admission(settings: Settings, redis, renewer: LeaseRenewer | None, health: RedisHealth,
                   metrics: Metrics) -> AdmissionCounter:
    if settings.admission_counter == "memory":
        return InMemoryAdmissionCounter(settings.admission_limit)
    if settings.admission_counter == "redis_incr":
        primary: AdmissionCounter = RedisIncrAdmissionCounter(redis, settings.admission_limit)
    else:
        assert renewer is not None
        primary = RedisLeaseAdmissionCounter(redis, settings.admission_limit, renewer, metrics)
    return FailoverAdmissionCounter(primary, health, settings.gateway_count)


def create_app(settings: Settings | None = None, redis_client=None,
               clock: Callable[[], float] = time.time) -> FastAPI:
    """redis_client: injected by tests (fakeredis); otherwise built from
    REDIS_URL when a Redis-backed counter or limiter is configured."""
    settings = settings or Settings.from_env()
    metrics = Metrics(settings.metric_namespace, settings.emit_metrics)
    safety = make_safety_filter(settings.safety_mode, settings.safety_secret)
    rate_limiter: RateLimiter = NoopRateLimiter()
    needs_redis = settings.admission_counter != "memory"
    owns_redis = needs_redis and redis_client is None
    redis = make_redis(settings.redis_url, settings.redis_timeout_ms) if owns_redis else redis_client
    health = RedisHealth(settings.redis_retry_s, metrics)
    renewer = LeaseRenewer(redis, settings.lease_ttl_s, clock) if redis is not None else None
    admission = make_admission(settings, redis, renewer, health, metrics)
    authenticator = Authenticator(settings.auth_mode, InMemoryKeyStore(path=settings.api_keys_file))
    state: dict = {}

    def inference() -> InferenceClient:
        return state["inference"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        http = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
        state["http"] = http
        state["inference"] = InferenceClient(settings.inference_url, settings.inference_read_timeout_s, http)
        state["tokens"] = TokenCounter(
            mode=settings.token_count_mode,
            limit=settings.max_input_tokens,
            threshold_ratio=settings.tokenize_threshold_ratio,
            fallback_multiplier=settings.tokenize_fallback_multiplier,
            tokenize_url=settings.inference_url + "/tokenize",
            http=http,
            timeout_s=settings.tokenize_timeout_s,
        )
        poller = asyncio.create_task(state["inference"].poll_metrics(settings.metrics_poll_s, metrics))
        background = [poller, asyncio.create_task(gauge_loop())]
        if renewer is not None:
            background.append(asyncio.create_task(renew_loop()))
        log(
            event="startup",
            inference_url=settings.inference_url,
            read_timeout_s=settings.inference_read_timeout_s,
            safety_mode=settings.safety_mode,
            enable_thinking=settings.enable_thinking,
            auth_mode=settings.auth_mode,
            admission_limit=settings.admission_limit,
            max_output_tokens=settings.max_output_tokens,
            max_tokens_policy=settings.max_tokens_policy,
            max_input_tokens=settings.max_input_tokens,
            token_count_mode=settings.token_count_mode,
            expose_debug=settings.expose_debug,
            admission_counter=settings.admission_counter,
            lease_ttl_s=settings.lease_ttl_s,
            lease_renew_s=settings.lease_renew_s,
            gateway_count=settings.gateway_count,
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
            if not health.available():
                continue
            try:
                await renewer.renew_once()
            except REDIS_ERRORS as exc:
                health.failed("lease_renew", exc)

    async def gauge_loop() -> None:
        """InFlight: what the admission counter believes is running. With the
        naive counter it stays up after a gateway dies (Scenario H)."""
        while True:
            await asyncio.sleep(settings.metrics_poll_s)
            try:
                metrics.emit(InFlight=await admission.in_flight())
            except REDIS_ERRORS as exc:
                health.failed("in_flight_gauge", exc)

    app = FastAPI(title="Inferno LLM Gateway", lifespan=lifespan)
    app.state.settings = settings
    app.state.admission = admission
    app.state.renewer = renewer
    app.state.redis_health = health

    # ------------------------------------------------------------------ helpers
    def upstream_messages(req: ChatRequest) -> list[dict]:
        return [{"role": "system", "content": settings.system_prompt}] + [m.model_dump() for m in req.messages]

    def generate(req: ChatRequest, max_tokens: int, stats: dict):
        return inference().generate(upstream_messages(req), max_tokens, settings.enable_thinking, safety, stats)

    def error(status: int, body: dict, headers: dict | None = None) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers=headers)

    def auth_failure(exc: AuthError, path: str) -> JSONResponse:
        metrics.emit(AuthFailures=1)
        log(event="auth_failure", reason=exc.reason, path=path)
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        return error(exc.status, {"error": "unauthorized" if exc.status == 401 else "forbidden",
                                  "reason": exc.reason}, headers)

    def input_too_long(identity: Identity, count: TokenCount | None, source: str) -> JSONResponse:
        metrics.emit(InputTooLong=1)
        fields = {
            "estimated_tokens": count.estimated_tokens if count else None,
            "counted_tokens": count.counted_tokens if count else None,
            "method": count.method if count else None,
        }
        log(event="input_too_long", user_id=identity.user_id, source=source,
            limit=settings.max_input_tokens, **fields)
        return error(400, {
            "error": "input_too_long",
            "detail": "the messages are longer than this deployment accepts ({} tokens)".format(
                settings.max_input_tokens),
            "limit": settings.max_input_tokens,
            **fields,
        })

    def finish_metrics(stats: dict, status: int) -> None:
        total_ms = (time.time() - stats["start"]) * 1000
        stats["total_ms"] = round(total_ms, 1)
        gen_s = max((total_ms - (stats["ttft_ms"] or 0)) / 1000, 0.001)
        tps = stats["output_tokens"] / gen_s if stats["output_tokens"] else 0.0
        stats["tokens_per_second"] = round(tps, 2)
        values = {"TotalMs": total_ms, "OutputTokens": stats["output_tokens"]}
        if stats["ttft_ms"] is not None:
            values["TTFTms"] = stats["ttft_ms"]
            values["OutputTokensPerSecond"] = tps
        if status >= 500:
            values["UpstreamErrors"] = 1
        if status == CLIENT_CLOSED:
            values["ClientDisconnects"] = 1
        metrics.emit(**values)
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
        )
        if status == CLIENT_CLOSED:
            log(event="client_disconnect", user_id=stats["user_id"], stream=stats["stream"],
                output_tokens=stats["output_tokens"], total_ms=stats["total_ms"])

    # ------------------------------------------------------------------- routes
    @app.get("/health")
    async def health():
        """Gateway liveness only. Deliberately does NOT check inference: if it
        did, a slow model load would make the ALB kill healthy gateways too."""
        return {"status": "ok"}

    @app.post("/v1/chat")
    async def chat(req: ChatRequest, request: Request, authorization: str | None = Header(default=None)):
        # 1. Who is calling. In api_key mode the body user_id is ignored.
        try:
            identity = await authenticator.identify(authorization, req.user_id)
        except AuthError as exc:
            return auth_failure(exc, "/v1/chat")
        if identity.authenticated and req.user_id not in ("anonymous", identity.user_id):
            log(event="user_id_ignored", user_id=identity.user_id, user_id_claimed=req.user_id)
        req.user_id = identity.user_id

        # 2. Output budget.
        max_tokens = req.max_tokens
        if max_tokens > settings.max_output_tokens:
            if settings.max_tokens_policy == "reject":
                metrics.emit(MaxTokensRejected=1)
                log(event="max_tokens_rejected", user_id=identity.user_id, requested=max_tokens,
                    limit=settings.max_output_tokens)
                return error(400, {
                    "error": "max_tokens_too_large",
                    "detail": "max_tokens must be <= {}".format(settings.max_output_tokens),
                    "limit": settings.max_output_tokens,
                    "requested": max_tokens,
                })
            log(event="max_tokens_clamped", user_id=identity.user_id, requested=max_tokens,
                limit=settings.max_output_tokens)
            max_tokens = settings.max_output_tokens

        # 3. Input length (Scenario B), in real tokens.
        messages = [m.model_dump() for m in req.messages]
        count = await state["tokens"].count(messages)
        if count.method == "estimate_fallback":
            metrics.emit(TokenizeFallbacks=1)
            log(event="tokenize_failed", user_id=identity.user_id, estimated_tokens=count.estimated_tokens,
                fallback_tokens=count.tokens)
        if count.tokens > settings.max_input_tokens:
            return input_too_long(identity, count, "gateway")

        # 4. Input safety.
        reason = safety.check_input(messages)
        if reason:
            metrics.emit(SafetyBlocks=1)
            log(event="safety_block", stage="input", user_id=identity.user_id, reason=reason)
            return error(400, {"error": "blocked", "reason": reason})

        # 5. Per-user rate limit (hook).
        rejection = await rate_limiter.check(req)
        if rejection is not None:
            return rejection

        # 6. Global admission.
        lease = await admission.try_acquire()
        if lease is None:
            metrics.emit(AdmissionRejected=1)
            log(event="admission_rejected", user_id=identity.user_id, limit=admission.limit,
                in_flight=await admission.in_flight())
            return error(
                429,
                {"error": "overloaded", "detail": "the service is at capacity, retry later",
                 "retry_after_s": settings.admission_retry_after_s},
                {"Retry-After": str(settings.admission_retry_after_s)},
            )

        stats = new_stats(identity.user_id, req.stream)
        stats["input_count"] = count

        if req.stream:
            async def release() -> None:
                await admission.release(lease)

            return ManagedStreamingResponse(
                stream_events(req, max_tokens, stats, identity), on_close=release, media_type="text/event-stream"
            )

        try:
            return await non_stream(req, max_tokens, stats, identity, request)
        finally:
            with anyio.CancelScope(shield=True):
                await admission.release(lease)

    async def non_stream(req: ChatRequest, max_tokens: int, stats: dict, identity: Identity,
                         request: Request) -> Response | dict:
        """NO bytes reach the client (or the ALB) until generation finishes
        (Scenario C). A watcher polls for a client disconnect meanwhile and
        cancels generation, which closes the upstream stream and frees the slot."""
        parts: list[str] = []
        outcome: dict = {"blocked": None, "error": None, "disconnected": False}

        async def collect() -> None:
            try:
                async with aclosing(generate(req, max_tokens, stats)) as events:
                    async for kind, value in events:
                        if kind == "delta":
                            parts.append(value)
                        elif kind == "blocked":
                            outcome["blocked"] = value
            except UpstreamError as exc:
                outcome["error"] = exc

        async with anyio.create_task_group() as tg:

            async def watch_disconnect() -> None:
                while True:
                    await anyio.sleep(settings.disconnect_poll_s)
                    if await request.is_disconnected():
                        outcome["disconnected"] = True
                        tg.cancel_scope.cancel()
                        return

            tg.start_soon(watch_disconnect)
            await collect()
            tg.cancel_scope.cancel()

        if outcome["disconnected"]:
            finish_metrics(stats, CLIENT_CLOSED)
            return Response(status_code=CLIENT_CLOSED)

        exc = outcome["error"]
        if exc is not None:
            finish_metrics(stats, exc.status)
            if exc.context_exceeded:
                return input_too_long(identity, stats.get("input_count"), "inference")
            return error(exc.status, {"error": "upstream", "detail": exc.message})

        if outcome["blocked"]:
            metrics.emit(SafetyBlocks=1)
            log(event="safety_block", stage="output", user_id=identity.user_id, reason=outcome["blocked"])
            finish_metrics(stats, 200)
            return {"text": "I can't share that.", "blocked": True, **public_stats(stats)}

        finish_metrics(stats, 200)
        return {"text": "".join(parts), "blocked": False, **public_stats(stats)}

    async def stream_events(req: ChatRequest, max_tokens: int, stats: dict, identity: Identity):
        """finish_metrics runs exactly once per request, before the final event."""
        try:
            async with aclosing(generate(req, max_tokens, stats)) as events:
                async for kind, value in events:
                    if kind == "delta":
                        yield sse({"type": "delta", "text": value})
                    elif kind == "blocked":
                        # The tokens before this point were ALREADY sent to the client.
                        metrics.emit(SafetyBlocks=1)
                        log(event="safety_block", stage="output_stream", user_id=identity.user_id, reason=value)
                        finish_metrics(stats, 200)
                        yield sse({"type": "error", "error": "blocked", "reason": value})
                        return
        except (GeneratorExit, asyncio.CancelledError):
            # The client went away (Starlette cancelled the send loop, or the
            # response closed this generator). Leaving the `aclosing` block has
            # already closed the upstream stream, so llama-server frees the slot.
            finish_metrics(stats, CLIENT_CLOSED)
            raise
        except UpstreamError as exc:
            finish_metrics(stats, exc.status)
            if exc.context_exceeded:
                metrics.emit(InputTooLong=1)
                log(event="input_too_long", user_id=identity.user_id, source="inference",
                    limit=settings.max_input_tokens)
                yield sse({"type": "error", "error": "input_too_long", "status": 400,
                           "limit": settings.max_input_tokens})
            else:
                yield sse({"type": "error", "error": "upstream", "status": exc.status, "detail": exc.message})
        else:
            finish_metrics(stats, 200)
        yield sse({"type": "done", **public_stats(stats)})

    # ------------------------------------------------------------ debug routes
    async def debug_guard(authorization: str | None, path: str) -> JSONResponse | None:
        """404 unless expose_debug; then an admin key is required (any auth_mode)."""
        if not settings.expose_debug:
            return error(404, {"detail": "Not Found"})
        try:
            await authenticator.require_admin(authorization)
        except AuthError as exc:
            return auth_failure(exc, path)
        return None

    @app.get("/debug/slots")
    async def debug_slots(authorization: str | None = Header(default=None)):
        denied = await debug_guard(authorization, "/debug/slots")
        if denied is not None:
            return denied
        resp = await state["http"].get(settings.inference_url + "/slots", timeout=5.0)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @app.get("/debug/metrics")
    async def debug_metrics(authorization: str | None = Header(default=None)):
        denied = await debug_guard(authorization, "/debug/metrics")
        if denied is not None:
            return denied
        resp = await state["http"].get(settings.inference_url + "/metrics", timeout=5.0)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.get("/debug/config")
    async def debug_config(authorization: str | None = Header(default=None)):
        denied = await debug_guard(authorization, "/debug/config")
        if denied is not None:
            return denied
        return {
            "inference_read_timeout_s": settings.inference_read_timeout_s,
            "safety_mode": settings.safety_mode,
            "enable_thinking": settings.enable_thinking,
            "auth_mode": settings.auth_mode,
            "admission_limit": settings.admission_limit,
            "admission_counter": settings.admission_counter,
            "in_flight": await admission.in_flight(),
            "max_output_tokens": settings.max_output_tokens,
            "max_tokens_policy": settings.max_tokens_policy,
            "max_input_tokens": settings.max_input_tokens,
            "token_count_mode": settings.token_count_mode,
        }

    return app
