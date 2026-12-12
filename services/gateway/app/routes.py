"""HTTP routes. create_app() wires the pieces (Factory) from Settings.

Request path for POST /v1/chat:
  1. RateLimiter.check     (hook; Redis token buckets in Phase 3b)
  2. SafetyFilter.input    (Strategy)
  3. Stream from llama-server over the internal ALB (always streamed upstream,
     so time-to-first-token is measured even for non-streaming clients)
  4. SafetyFilter.output   (checked as text accumulates)
  5. Emit metrics (CloudWatch Embedded Metric Format on stdout)
"""

import asyncio
import json
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from app.config import Settings
from app.inference_client import InferenceClient, UpstreamError, new_stats
from app.metrics import Metrics, log
from app.ratelimit import NoopRateLimiter, RateLimiter
from app.safety import make_safety_filter
from app.schemas import ChatRequest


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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    metrics = Metrics(settings.metric_namespace, settings.emit_metrics)
    safety = make_safety_filter(settings.safety_mode, settings.safety_secret)
    rate_limiter: RateLimiter = NoopRateLimiter()
    state: dict = {}

    def inference() -> InferenceClient:
        return state["inference"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        http = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
        state["http"] = http
        state["inference"] = InferenceClient(settings.inference_url, settings.inference_read_timeout_s, http)
        poller = asyncio.create_task(state["inference"].poll_metrics(settings.metrics_poll_s, metrics))
        log(
            event="startup",
            inference_url=settings.inference_url,
            read_timeout_s=settings.inference_read_timeout_s,
            safety_mode=settings.safety_mode,
            enable_thinking=settings.enable_thinking,
        )
        yield
        poller.cancel()
        await http.aclose()

    app = FastAPI(title="Inferno LLM Gateway", lifespan=lifespan)
    app.state.settings = settings

    def upstream_messages(req: ChatRequest) -> list[dict]:
        return [{"role": "system", "content": settings.system_prompt}] + [m.model_dump() for m in req.messages]

    def generate(req: ChatRequest, stats: dict):
        return inference().generate(
            upstream_messages(req), req.max_tokens, settings.enable_thinking, safety, stats
        )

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
        metrics.emit(**values)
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
        )

    @app.get("/health")
    async def health():
        """Gateway liveness only. Deliberately does NOT check inference: if it
        did, a slow model load would make the ALB kill healthy gateways too."""
        return {"status": "ok"}

    @app.post("/v1/chat")
    async def chat(req: ChatRequest):
        rejection = await rate_limiter.check(req)
        if rejection is not None:
            return rejection

        reason = safety.check_input([m.model_dump() for m in req.messages])
        if reason:
            metrics.emit(SafetyBlocks=1)
            log(event="safety_block", stage="input", user_id=req.user_id, reason=reason)
            return JSONResponse({"error": "blocked", "reason": reason}, status_code=400)

        stats = new_stats(req.user_id, req.stream)

        if req.stream:
            return StreamingResponse(stream_events(req, stats), media_type="text/event-stream")

        # Non-streaming: NO bytes reach the client (or the ALB) until generation
        # finishes. See Break Scenario C.
        status = 200
        parts = []
        blocked = None
        try:
            async for kind, value in generate(req, stats):
                if kind == "delta":
                    parts.append(value)
                elif kind == "blocked":
                    blocked = value
        except UpstreamError as exc:
            status = exc.status
            finish_metrics(stats, status)
            return JSONResponse({"error": "upstream", "detail": exc.message}, status_code=status)

        if blocked:
            metrics.emit(SafetyBlocks=1)
            log(event="safety_block", stage="output", user_id=req.user_id, reason=blocked)
            finish_metrics(stats, 200)
            return {"text": "I can't share that.", "blocked": True, **public_stats(stats)}

        finish_metrics(stats, status)
        return {"text": "".join(parts), "blocked": False, **public_stats(stats)}

    async def stream_events(req: ChatRequest, stats: dict):
        status = 200
        try:
            async for kind, value in generate(req, stats):
                if kind == "delta":
                    yield sse({"type": "delta", "text": value})
                elif kind == "blocked":
                    # The tokens before this point were ALREADY sent to the client.
                    metrics.emit(SafetyBlocks=1)
                    log(event="safety_block", stage="output_stream", user_id=req.user_id, reason=value)
                    yield sse({"type": "error", "error": "blocked", "reason": value})
                    return
        except UpstreamError as exc:
            status = exc.status
            yield sse({"type": "error", "error": "upstream", "status": exc.status, "detail": exc.message})
        finally:
            finish_metrics(stats, status)
        yield sse({"type": "done", **public_stats(stats)})

    @app.get("/debug/slots")
    async def debug_slots():
        if not settings.expose_debug:
            raise HTTPException(status_code=404)
        resp = await state["http"].get(settings.inference_url + "/slots", timeout=5.0)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @app.get("/debug/metrics")
    async def debug_metrics():
        if not settings.expose_debug:
            raise HTTPException(status_code=404)
        resp = await state["http"].get(settings.inference_url + "/metrics", timeout=5.0)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.get("/debug/config")
    async def debug_config():
        if not settings.expose_debug:
            raise HTTPException(status_code=404)
        return {
            "inference_read_timeout_s": settings.inference_read_timeout_s,
            "safety_mode": settings.safety_mode,
            "enable_thinking": settings.enable_thinking,
        }

    return app
