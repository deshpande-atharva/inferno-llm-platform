"""Phase 3b task 2 prerequisite: real token counts from llama-server.

Measured on the local stack (llama.cpp b12973): without
stream_options.include_usage the last chunk has only `timings`, and on a
prompt-cache hit timings.prompt_n counts just the uncached part (67-token
prompt sent twice: prompt_n=67 then prompt_n=4 with cache_n=63). usage.prompt_tokens
is the full 67 both times, so that is what rate limiting reconciles against."""

import json

import httpx
import pytest

from _gw import CHAT_URL, log_events, sse_body, sse_chunk, text_stream

pytestmark = pytest.mark.anyio

BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}


async def test_payload_asks_for_usage(gateway, upstream):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    async with gateway() as client:
        await client.post("/v1/chat", json=BODY)
    sent = json.loads(route.calls.last.request.content)
    assert sent["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("stream", [False, True])
async def test_prompt_and_cached_tokens_logged(gateway, upstream, capsys, stream):
    upstream.post(CHAT_URL).mock(
        return_value=text_stream("a", "b", usage_tokens=2, prompt_tokens=67, cached_tokens=63))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=dict(BODY, stream=stream))
    assert resp.status_code == 200
    done = log_events(capsys.readouterr().out, "request_complete")[0]
    assert done["prompt_tokens"] == 67
    assert done["cached_tokens"] == 63
    assert done["output_tokens"] == 2


async def test_timings_only_counts_cache_plus_prompt_n(gateway, upstream, capsys):
    """Older builds / no usage chunk: prompt = prompt_n + cache_n, never prompt_n alone."""
    chunks = [sse_chunk("a"), sse_chunk(timings={"cache_n": 63, "prompt_n": 4, "predicted_n": 1})]
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, content=sse_body(chunks)))
    async with gateway() as client:
        await client.post("/v1/chat", json=BODY)
    done = log_events(capsys.readouterr().out, "request_complete")[0]
    assert done["prompt_tokens"] == 67
    assert done["cached_tokens"] == 63
