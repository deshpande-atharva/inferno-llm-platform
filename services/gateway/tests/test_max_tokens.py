"""Task 3: max_output_tokens cap with policy reject (default) | clamp.

Baseline evidence: Scenario F spent 761-777 of 800 tokens thinking (98-107 s of
slot time, empty answers); any client could ask for any max_tokens."""

import json

import pytest

from _gw import CHAT_URL, log_events, metric_sum, text_stream

pytestmark = pytest.mark.anyio


def body(max_tokens, **extra):
    return {"messages": [{"role": "user", "content": "hi"}], "max_tokens": max_tokens, **extra}


async def test_reject_over_limit(gateway, upstream, capsys):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(MAX_OUTPUT_TOKENS="512") as client:
        resp = await client.post("/v1/chat", json=body(513))
    assert resp.status_code == 400
    assert resp.json()["error"] == "max_tokens_too_large"
    assert resp.json()["limit"] == 512
    assert not route.called
    out = capsys.readouterr().out
    assert metric_sum(out, "MaxTokensRejected") == 1
    assert log_events(out, "max_tokens_rejected")[0]["requested"] == 513


async def test_at_limit_is_allowed(gateway, upstream):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(MAX_OUTPUT_TOKENS="512") as client:
        resp = await client.post("/v1/chat", json=body(512))
    assert resp.status_code == 200
    assert json.loads(route.calls.last.request.content)["max_tokens"] == 512


async def test_clamp_policy(gateway, upstream, capsys):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(MAX_OUTPUT_TOKENS="100", MAX_TOKENS_POLICY="clamp") as client:
        resp = await client.post("/v1/chat", json=body(800, stream=True))
    assert resp.status_code == 200
    assert json.loads(route.calls.last.request.content)["max_tokens"] == 100
    out = capsys.readouterr().out
    assert metric_sum(out, "MaxTokensRejected") == 0
    assert log_events(out, "max_tokens_clamped")


async def test_artillery_request_is_under_default_cap(gateway, upstream):
    """load-test*.yml send max_tokens 200: must pass with the defaults."""
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body(200, stream=False, user_id="artillery"))
    assert resp.status_code == 200
