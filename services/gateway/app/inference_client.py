"""Talks to llama-server (through the internal ALB): streaming chat completions
and the /metrics poller that feeds SlotsBusy / RequestsQueued."""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator

import anyio
import httpx

from app.metrics import Metrics, log
from app.ratelimit import OutputMeter

PROM_LINE = re.compile(r"^(llamacpp:[a-z_]+)(?:\{[^}]*\})?\s+([0-9.eE+-]+)$")


class UpstreamError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

    @property
    def context_exceeded(self) -> bool:
        """llama-server's 400 when prompt + max_tokens do not fit in a slot's
        context (exceed_context_size_error). The gateway reports it as
        input_too_long, like its own input-length cap."""
        text = self.message.lower()
        return self.status == 400 and ("exceed_context_size" in text or "context size" in text)


def parse_prometheus(text: str) -> dict[str, float]:
    out = {}
    for line in text.splitlines():
        m = PROM_LINE.match(line.strip())
        if m:
            out[m.group(1)] = float(m.group(2))
    return out


def new_stats(user_id: str, stream: bool) -> dict:
    return {
        "start": time.time(),
        "ttft_ms": None,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "user_id": user_id,
        "stream": stream,
        # Real counts from llama-server's last chunk (None until it arrives,
        # e.g. when the client disconnects first).
        "prompt_tokens": None,
        "cached_tokens": None,
        "finish_reason": None,  # stop | length (hit max_tokens)
    }


class InferenceClient:
    def __init__(self, base_url: str, read_timeout_s: float, http: httpx.AsyncClient,
                 headers: dict[str, str] | None = None):
        self.base_url = base_url
        self.read_timeout_s = read_timeout_s
        self.http = http
        # Phase 6: X-Model-Pool, so the internal ALB routes to the right pool.
        self.headers = dict(headers or {})

    async def generate(
        self,
        messages: list[dict],
        max_tokens: int,
        enable_thinking: bool,
        stats: dict,
        meter: OutputMeter | None = None,
    ) -> AsyncIterator[tuple[str, str]]:
        """Async generator of ("delta", text) and ("rate_limited", "otpm")
        events; output safety is the caller's job (pipeline StreamGuard).
        `meter` charges output tokens as they are generated (thinking tokens
        too); when it says stop (otpm_exhaustion_policy=cut), generation ends
        and the upstream stream is closed, which frees the slot.

        Fills `stats` with ttft_ms, output_tokens, thinking_tokens as it goes.
        Raises UpstreamError for failures before or during generation."""
        payload = {
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
            # Ask for the final `usage` chunk: real prompt_tokens (INCLUDING the
            # prompt-cache hits) and completion_tokens. Without it llama-server
            # sends only `timings`, whose prompt_n counts just the uncached part
            # (measured: 67-token prompt, second identical request prompt_n=4,
            # cache_n=63). Phase 3b reconciles rate limits against usage.
            "stream_options": {"include_usage": True},
            "temperature": 0.7,
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
        }
        timeout = httpx.Timeout(connect=2.0, read=self.read_timeout_s, write=10.0, pool=5.0)
        start = stats["start"]
        chunk_tokens = 0
        exact_tokens = None

        request = self.http.build_request(
            "POST", self.base_url + "/v1/chat/completions", json=payload, timeout=timeout,
            headers=self.headers,
        )
        resp: httpx.Response | None = None
        try:
            resp = await self.http.send(request, stream=True)
            if resp.status_code != 200:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:500]
                raise UpstreamError(resp.status_code, body)

            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue

                # llama.cpp reports exact counts in usage/timings on the last chunk
                usage = obj.get("usage") or {}
                timings = obj.get("timings") or {}
                if usage.get("completion_tokens") is not None:
                    exact_tokens = int(usage["completion_tokens"])
                elif timings.get("predicted_n") is not None:
                    exact_tokens = int(timings["predicted_n"])
                if usage.get("prompt_tokens") is not None:
                    stats["prompt_tokens"] = int(usage["prompt_tokens"])
                    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                    if cached is not None:
                        stats["cached_tokens"] = int(cached)
                if timings.get("cache_n") is not None:
                    stats["cached_tokens"] = int(timings["cache_n"])
                    if stats.get("prompt_tokens") is None and timings.get("prompt_n") is not None:
                        stats["prompt_tokens"] = int(timings["prompt_n"]) + int(timings["cache_n"])

                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                if choices[0].get("finish_reason"):
                    stats["finish_reason"] = choices[0]["finish_reason"]  # stop | length

                thinking = delta.get("reasoning_content")
                if thinking:
                    # Thinking tokens occupy the slot but are not shown to the user
                    stats["thinking_tokens"] += 1
                    chunk_tokens += 1
                    if stats["ttft_ms"] is None:
                        stats["ttft_ms"] = (time.time() - start) * 1000
                    if meter is not None and not await meter.add(1):
                        yield ("rate_limited", "otpm")
                        return

                piece = delta.get("content")
                if piece:
                    chunk_tokens += 1
                    if stats["ttft_ms"] is None:
                        stats["ttft_ms"] = (time.time() - start) * 1000
                    yield ("delta", piece)
                    if meter is not None and not await meter.add(1):
                        yield ("rate_limited", "otpm")
                        return
        except httpx.ConnectError as exc:
            raise UpstreamError(503, "inference unreachable: {}".format(type(exc).__name__)) from exc
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                # Never connected: nothing was sent, like a refused connection.
                raise UpstreamError(503, "inference unreachable: ConnectTimeout") from exc
            raise UpstreamError(504, "inference timeout: {}".format(type(exc).__name__)) from exc
        finally:
            stats["output_tokens"] = exact_tokens if exact_tokens is not None else chunk_tokens
            if resp is not None:
                # Closing the upstream response closes the connection to
                # llama-server mid-generation, which makes it cancel the task and
                # free the slot (Scenario C). Shielded: this also runs while the
                # request is being cancelled because the client went away.
                with anyio.CancelScope(shield=True):
                    await resp.aclose()

    async def poll_metrics(self, interval_s: float, metrics: Metrics, dims: dict[str, str] | None = None) -> None:
        """Every interval_s seconds, read slot usage from llama-server.

        Metric names can change between llama.cpp builds. If SlotsBusy never
        shows up on the dashboard, curl /debug/metrics and update the names."""
        while True:
            await asyncio.sleep(interval_s)
            values = {}
            try:
                resp = await self.http.get(self.base_url + "/metrics", timeout=3.0, headers=self.headers)
                if resp.status_code == 200:
                    prom = parse_prometheus(resp.text)
                    if "llamacpp:requests_processing" in prom:
                        values["SlotsBusy"] = prom["llamacpp:requests_processing"]
                    if "llamacpp:requests_deferred" in prom:
                        values["RequestsQueued"] = prom["llamacpp:requests_deferred"]
            except httpx.HTTPError as exc:
                log(event="metrics_poll_failed", error=type(exc).__name__)
            metrics.emit_dims(dims or {}, **values)
