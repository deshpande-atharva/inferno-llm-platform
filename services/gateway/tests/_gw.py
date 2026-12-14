"""Helpers shared by the gateway tests (mock llama-server SSE, log parsing)."""

import importlib
import json
import sys
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest

GATEWAY_DIR = Path(__file__).resolve().parent.parent

INFERENCE_URL = "http://inference.test"
CHAT_URL = INFERENCE_URL + "/v1/chat/completions"

BASE_ENV = {
    "INFERENCE_URL": INFERENCE_URL,
    "EMIT_METRICS": "true",
    "METRICS_POLL_S": "3600",
    "POOL_HEALTH_POLL_S": "3600",  # Phase 6 health poller: tests mark pools down themselves
    # No Redis in unit tests: in-memory counters. Redis behavior is tested with
    # fakeredis by passing a client to create_app (tests/test_redis_*.py).
    # Per-user limits are off unless a test turns them on (tests/test_ratelimit*.py).
    "ADMISSION_COUNTER": "memory",
    "RATE_LIMIT_ENABLED": "false",
    "RATE_LIMIT_BACKEND": "memory",
    # The Phase 3a cap rule (a fixed 1024) unless a test is about conformance F4:
    # input_cap_mode=slot measures the system prompt and template on llama-server
    # (tests/test_input_cap_slot.py mocks /tokenize and /apply-template for that).
    "INPUT_CAP_MODE": "fixed",
    "MAX_INPUT_TOKENS": "1024",
}


def sse_chunk(content: str | None = None, thinking: str | None = None, **extra) -> dict:
    delta = {}
    if content is not None:
        delta["content"] = content
    if thinking is not None:
        delta["reasoning_content"] = thinking
    obj = {"choices": [{"index": 0, "delta": delta}]}
    obj.update(extra)
    return obj


def sse_body(chunks: Iterable[dict], usage_tokens: int | None = None, done: bool = True,
             prompt_tokens: int | None = None, cached_tokens: int | None = None) -> bytes:
    """llama-server style SSE: one `data: {json}` line per chunk, then the
    usage chunk (stream_options.include_usage) when given, then [DONE]."""
    lines = ["data: " + json.dumps(c) for c in chunks]
    if usage_tokens is not None or prompt_tokens is not None:
        usage: dict = {}
        if usage_tokens is not None:
            usage["completion_tokens"] = usage_tokens
        if prompt_tokens is not None:
            usage["prompt_tokens"] = prompt_tokens
            if cached_tokens is not None:
                usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
        lines.append("data: " + json.dumps({"choices": [], "usage": usage}))
    if done:
        lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


def text_stream(*pieces: str, usage_tokens: int | None = None, prompt_tokens: int | None = None,
                cached_tokens: int | None = None) -> httpx.Response:
    return httpx.Response(200, content=sse_body([sse_chunk(p) for p in pieces], usage_tokens,
                                                prompt_tokens=prompt_tokens, cached_tokens=cached_tokens))


class SlowUpstream(httpx.AsyncByteStream):
    """An upstream SSE stream that sends `first` chunks, then waits forever.
    Records whether the gateway closed it (that is what frees the llama-server slot)."""

    def __init__(self, first: int = 1, gap_s: float = 0.0):
        self.first = first
        self.gap_s = gap_s
        self.closed = False
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for i in range(self.first):
            self.sent += 1
            yield sse_body([sse_chunk("tok{} ".format(i))], done=False)
            if self.gap_s:
                await anyio.sleep(self.gap_s)
        await anyio.sleep_forever()
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


def load_gateway(monkeypatch: pytest.MonkeyPatch, **env: str):
    """Import a fresh copy of the gateway with BASE_ENV + env, return the module."""
    for key, value in {**BASE_ENV, **env}.items():
        monkeypatch.setenv(key, str(value))
    for name in list(sys.modules):
        if name == "main" or name == "app" or name.startswith("app."):
            del sys.modules[name]
    return importlib.import_module("main")


@asynccontextmanager
async def running(module) -> AsyncIterator[httpx.AsyncClient]:
    """Run the app lifespan and yield an httpx client wired to it in-process.
    `module`: the imported main module, or a FastAPI app (create_app(...))."""
    from fastapi import FastAPI

    app = module if isinstance(module, FastAPI) else module.app
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
            yield client


def parse_sse(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


def emf_lines(output: str) -> list[dict]:
    """EMF metric documents printed to stdout."""
    docs = []
    for line in output.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and "_aws" in doc:
            docs.append(doc)
    return docs


def log_events(output: str, event: str) -> list[dict]:
    out = []
    for line in output.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("event") == event:
            out.append(doc)
    return out


def metric_sum(output: str, name: str) -> float:
    return sum(float(d[name]) for d in emf_lines(output) if name in d)


async def call_asgi(app, body: dict, disconnect: anyio.Event, headers: dict | None = None, on_send=None,
                    path: str = "/v1/chat") -> list[dict]:
    """POST `path` (default /v1/chat) straight into the ASGI app, the way uvicorn does (ASGI spec
    2.3), with a client that disconnects when `disconnect` is set. httpx's
    ASGITransport cannot simulate a client going away mid-response.
    Returns the ASGI messages the app sent."""
    raw = json.dumps(body).encode()
    hdrs = [(b"content-type", b"application/json")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode(), v.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": hdrs,
        "client": ("127.0.0.1", 50000),
        "server": ("gateway.test", 80),
        "state": {},
    }
    body_sent = False
    sent: list[dict] = []

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        # Like uvicorn: once the client is gone, answer without awaiting (Starlette's
        # is_disconnected() polls receive() inside an already-cancelled scope).
        if not disconnect.is_set():
            await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if on_send is not None:
            on_send(message)

    await app(scope, receive, send)
    return sent
