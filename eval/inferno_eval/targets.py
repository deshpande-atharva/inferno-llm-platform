"""Send one prompt to a model and return the answer with its timings.

GatewayTarget  POST {url}/v1/chat, stream=true, "model": pool. The production path
               (system prompt, safety, temperature 0.7, thinking off). A reply from
               the OTHER pool (gpu_fallback) is an error: it is not this model's answer.
OpenAITarget   POST {url}/v1/chat/completions on a bare llama-server, stream=true.
               Candidates use the entrypoint's sampling (temperature 0.7, thinking
               off); the judge passes temperature 0 and a fixed seed.

Both measure client-side TTFT (request sent -> first text delta) in addition to the
server's own numbers, so a gateway run and a bare-server run are comparable.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

import httpx

# services/inference/entrypoint.sh flags; a bare llama-server must sample like the pools.
CANDIDATE_SAMPLING: dict[str, Any] = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0}


@dataclass
class Answer:
    text: str = ""
    output_tokens: int = 0
    thinking_tokens: int = 0
    ttft_ms: float | None = None  # server-reported
    client_ttft_ms: float | None = None  # measured here
    total_ms: float = 0.0
    tokens_per_second: float | None = None
    served_by: str | None = None  # gateway pool that answered
    finish: str | None = None  # stop | length | truncated reason
    error: str | None = None
    status: int | None = None
    raw_done: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Target(Protocol):
    def ask(self, messages: list[dict[str, str]], max_tokens: int) -> Answer: ...


def sse_events(lines: Iterator[str]) -> Iterator[dict[str, Any] | str]:
    """Yield the JSON payload of each `data:` line ("[DONE]" is yielded as a str)."""
    for line in lines:
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            yield payload
            continue
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            continue


class GatewayTarget:
    def __init__(self, client: httpx.Client, url: str, pool: str, user_id: str = "eval") -> None:
        self.client, self.url, self.pool, self.user_id = client, url.rstrip("/"), pool, user_id

    def ask(self, messages: list[dict[str, str]], max_tokens: int) -> Answer:
        body = {"messages": messages, "max_tokens": max_tokens, "stream": True,
                "user_id": self.user_id, "model": self.pool}
        ans = Answer()
        start = time.monotonic()
        parts: list[str] = []
        try:
            with self.client.stream("POST", self.url + "/v1/chat", json=body) as resp:
                ans.status = resp.status_code
                if resp.status_code != 200:
                    resp.read()
                    ans.error = "http {}: {}".format(resp.status_code, resp.text[:300])
                    retry = resp.headers.get("retry-after")
                    if retry:
                        ans.raw_done = {"retry_after_s": retry}
                    return ans
                for ev in sse_events(resp.iter_lines()):
                    if not isinstance(ev, dict):
                        continue
                    kind = ev.get("type")
                    if kind == "delta":
                        if ans.client_ttft_ms is None:
                            ans.client_ttft_ms = round((time.monotonic() - start) * 1000, 1)
                        parts.append(str(ev.get("text", "")))
                    elif kind == "error":
                        ans.error = "stream error: {}".format(ev.get("error"))
                        ans.raw_done = ev
                    elif kind == "done":
                        ans.raw_done = ev
        except httpx.HTTPError as exc:
            ans.error = "{}: {}".format(type(exc).__name__, exc)
        ans.total_ms = round((time.monotonic() - start) * 1000, 1)
        ans.text = "".join(parts)
        done = ans.raw_done
        if done and ans.error is None:
            ans.output_tokens = int(done.get("output_tokens") or 0)
            ans.thinking_tokens = int(done.get("thinking_tokens") or 0)
            ans.ttft_ms = done.get("ttft_ms")
            ans.tokens_per_second = done.get("tokens_per_second")
            ans.served_by = done.get("model", self.pool)
            ans.finish = "length" if ans.output_tokens >= max_tokens else "stop"
            if done.get("blocked"):
                ans.error = "blocked by the gateway safety filter"
            elif done.get("fallback") or ans.served_by != self.pool:
                ans.error = "fallback: answered by pool {}".format(ans.served_by)
        elif ans.error is None:
            ans.error = "stream ended without a done event"
        return ans


class OpenAITarget:
    def __init__(self, client: httpx.Client, url: str, sampling: Mapping[str, Any] | None = None,
                 seed: int | None = None) -> None:
        self.client, self.url = client, url.rstrip("/")
        self.sampling = dict(CANDIDATE_SAMPLING if sampling is None else sampling)
        self.seed = seed

    def ask(self, messages: list[dict[str, str]], max_tokens: int) -> Answer:
        body: dict[str, Any] = {"messages": messages, "max_tokens": max_tokens, "stream": True,
                                "chat_template_kwargs": {"enable_thinking": False}, **self.sampling}
        if self.seed is not None:
            body["seed"] = self.seed
        ans = Answer(served_by="direct")
        start = time.monotonic()
        parts: list[str] = []
        chunks = 0
        try:
            with self.client.stream("POST", self.url + "/v1/chat/completions", json=body) as resp:
                ans.status = resp.status_code
                if resp.status_code != 200:
                    resp.read()
                    ans.error = "http {}: {}".format(resp.status_code, resp.text[:300])
                    return ans
                for ev in sse_events(resp.iter_lines()):
                    if not isinstance(ev, dict):
                        continue
                    for choice in ev.get("choices") or []:
                        text = (choice.get("delta") or {}).get("content")
                        if text:
                            if ans.client_ttft_ms is None:
                                ans.client_ttft_ms = round((time.monotonic() - start) * 1000, 1)
                            parts.append(text)
                            chunks += 1
                        if choice.get("finish_reason"):
                            ans.finish = choice["finish_reason"]
                    if ev.get("timings"):
                        ans.raw_done = {"timings": ev["timings"], "usage": ev.get("usage")}
        except httpx.HTTPError as exc:
            ans.error = "{}: {}".format(type(exc).__name__, exc)
        ans.total_ms = round((time.monotonic() - start) * 1000, 1)
        ans.text = "".join(parts)
        timings = ans.raw_done.get("timings") or {}
        ans.output_tokens = int(timings.get("predicted_n") or chunks)
        ans.tokens_per_second = timings.get("predicted_per_second")
        if timings.get("prompt_ms") is not None:
            ans.ttft_ms = round(float(timings["prompt_ms"]), 1)
        if ans.error is None and not parts:
            ans.error = "empty answer"
        return ans


def make_target(kind: str, client: httpx.Client, url: str, pool: str | None = None) -> Target:
    if kind == "gateway":
        assert pool is not None
        return GatewayTarget(client, url, pool)
    return OpenAITarget(client, url)
