"""Task 11: input-length cap (Break Scenario B), counted in REAL tokens.

Baseline evidence: Scenario B's ~2,920-token prompts took 134-139 s to prefill
on the laptop CPU, starved every short request and none was delivered. Our B
prompt is 5,401 chars: chars/4 says 1,350 tokens, llama-server's tokenizer says
~2,890. Digit-heavy text is where chars/4 lies, so hybrid mode asks /tokenize.
"""

import httpx
import pytest

from _gw import CHAT_URL, INFERENCE_URL, log_events, metric_sum, text_stream

pytestmark = pytest.mark.anyio

TOKENIZE_URL = INFERENCE_URL + "/tokenize"


def log_prompt(lines: int) -> str:
    """Same shape as break_scenarios.py's Scenario B prompt: mostly digits."""
    filler = "The following is a log excerpt. Each line records a request id, a latency and a status. "
    rows = ["req-{:05d} latency={}ms status=200".format(i, 40 + (i * 7) % 300) for i in range(lines)]
    return filler + "\n".join(rows) + "\nSummarize the latency distribution in two sentences."


def body(content, **extra):
    return {"messages": [{"role": "user", "content": content}], "max_tokens": 64, **extra}


def tokenize_returns(n: int) -> httpx.Response:
    return httpx.Response(200, json={"tokens": list(range(n))})


async def test_digit_heavy_prompt_undercounted_by_estimate_is_rejected(gateway, upstream, capsys):
    """~2,900 chars of log lines: the estimate (~730) is UNDER the 1,024 cap,
    the real count (~1,560, Qwen splits digits) is over it. Only tokenize catches it."""
    prompt = log_prompt(75)
    estimate = -(-len(prompt) // 4) + 4
    assert estimate < 1024
    tok = upstream.post(TOKENIZE_URL).mock(return_value=tokenize_returns(1560))
    chat = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(MAX_INPUT_TOKENS="1024") as client:
        resp = await client.post("/v1/chat", json=body(prompt))
    assert resp.status_code == 400
    data = resp.json()
    assert data["error"] == "input_too_long"
    assert data["limit"] == 1024
    assert data["method"] == "tokenize"
    assert data["estimated_tokens"] == estimate
    assert data["counted_tokens"] == 1564  # 1,560 + per-message template overhead
    assert tok.called and not chat.called
    out = capsys.readouterr().out
    assert metric_sum(out, "InputTooLong") == 1
    ev = log_events(out, "input_too_long")[0]
    assert ev["estimated_tokens"] == estimate and ev["counted_tokens"] == 1564


async def test_same_prompt_passes_in_estimate_mode(gateway, upstream):
    """Why estimate alone is not enough: the undercount lets it through."""
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(MAX_INPUT_TOKENS="1024", TOKEN_COUNT_MODE="estimate") as client:
        resp = await client.post("/v1/chat", json=body(log_prompt(75)))
    assert resp.status_code == 200


async def test_scenario_b_prompt_rejected(gateway, upstream):
    prompt = log_prompt(150)  # the professor's fixed B prompt size
    upstream.post(TOKENIZE_URL).mock(return_value=tokenize_returns(2890))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body(prompt))
    assert resp.status_code == 400
    assert resp.json()["counted_tokens"] > 1024


async def test_short_prompt_skips_tokenize(gateway, upstream, capsys):
    tok = upstream.post(TOKENIZE_URL).mock(return_value=tokenize_returns(5))
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body("What is the capital of France?"))
    assert resp.status_code == 200
    assert not tok.called
    done = log_events(capsys.readouterr().out, "request_complete")[0]
    assert done["count_method"] == "estimate"
    assert done["counted_tokens"] is None


async def test_under_limit_after_tokenize_is_allowed_and_logged(gateway, upstream, capsys):
    prompt = "word " * 400  # 2,000 chars -> estimate 504 >= 0.4 x 1,024
    upstream.post(TOKENIZE_URL).mock(return_value=tokenize_returns(401))
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body(prompt))
    assert resp.status_code == 200
    done = log_events(capsys.readouterr().out, "request_complete")[0]
    assert done["count_method"] == "tokenize"
    assert done["estimated_tokens"] == 504
    assert done["counted_tokens"] == 405


async def test_tokenize_mode_always_asks(gateway, upstream):
    tok = upstream.post(TOKENIZE_URL).mock(return_value=tokenize_returns(3))
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(TOKEN_COUNT_MODE="tokenize") as client:
        await client.post("/v1/chat", json=body("hi"))
    assert tok.called


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), httpx.Response(500), httpx.Response(200, json={})])
async def test_tokenize_failure_falls_back_to_estimate_x_2_5(gateway, upstream, capsys, failure):
    prompt = "a" * 1800  # estimate 454 -> fallback ceil(454 x 2.5) = 1135 > 1024
    if isinstance(failure, Exception):
        upstream.post(TOKENIZE_URL).mock(side_effect=failure)
    else:
        upstream.post(TOKENIZE_URL).mock(return_value=failure)
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body(prompt))
    assert resp.status_code == 400
    data = resp.json()
    assert data["method"] == "estimate_fallback"
    assert data["counted_tokens"] is None
    out = capsys.readouterr().out
    assert metric_sum(out, "TokenizeFallbacks") == 1
    assert log_events(out, "tokenize_failed")[0]["fallback_tokens"] == 1135


async def test_llama_context_error_reported_as_input_too_long(gateway, upstream, capsys):
    """If a prompt slips past the gateway count, llama-server's own context
    error becomes the same 400 instead of an opaque upstream error."""
    err = (
        '{"error":{"code":400,"message":"the request exceeds the available context size",'
        '"type":"exceed_context_size_error"}}'
    )
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(400, text=err))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body("hi"))
        stream = await client.post("/v1/chat", json=body("hi", stream=True))
    assert resp.status_code == 400
    assert resp.json()["error"] == "input_too_long"
    assert '"error": "input_too_long"' in stream.text
    assert metric_sum(capsys.readouterr().out, "InputTooLong") == 2


async def test_counts_all_client_messages(gateway, upstream):
    tok = upstream.post(TOKENIZE_URL).mock(return_value=tokenize_returns(10))
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    msgs = [
        {"role": "user", "content": "x" * 1000},
        {"role": "assistant", "content": "y" * 1000},
        {"role": "user", "content": "z"},
    ]
    async with gateway() as client:
        await client.post("/v1/chat", json={"messages": msgs, "max_tokens": 10})
    sent = tok.calls.last.request.content.decode()
    assert "xxx" in sent and "yyy" in sent
