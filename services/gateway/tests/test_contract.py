"""Pin the professor's /v1/chat contract (written BEFORE the Phase 3a refactor).

These tests describe what the TAs' Artillery tests and our scripts rely on:
the request schema, the non-stream response keys, the SSE event sequence,
upstream error mapping, safety blocks and the llama-server payload. They must
keep passing, unchanged, after every Phase 3 change.
"""

import json

import httpx
import pytest

from _gw import CHAT_URL, emf_lines, load_gateway, parse_sse, sse_body, sse_chunk, text_stream

NON_STREAM_KEYS = {"text", "blocked", "output_tokens", "thinking_tokens", "ttft_ms", "total_ms", "tokens_per_second"}


def chat_body(content="hello", **extra):
    body = {"messages": [{"role": "user", "content": content}], "max_tokens": 32, "user_id": "pin"}
    body.update(extra)
    return body


@pytest.mark.anyio
async def test_health(gateway):
    async with gateway() as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_non_stream_response_shape(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("Hel", "lo", "!", usage_tokens=3))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=chat_body())
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == NON_STREAM_KEYS
    assert data["text"] == "Hello!"
    assert data["blocked"] is False
    assert data["output_tokens"] == 3
    assert data["thinking_tokens"] == 0
    assert isinstance(data["ttft_ms"], float)
    assert isinstance(data["total_ms"], float)
    assert isinstance(data["tokens_per_second"], float)


@pytest.mark.anyio
async def test_output_tokens_falls_back_to_chunk_count(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("a", "b", "c", "d"))
    async with gateway() as client:
        data = (await client.post("/v1/chat", json=chat_body())).json()
    assert data["output_tokens"] == 4


@pytest.mark.anyio
async def test_upstream_payload(gateway, upstream):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    async with gateway(ENABLE_THINKING="false") as client:
        await client.post("/v1/chat", json=chat_body("question", max_tokens=77))
    sent = json.loads(route.calls.last.request.content)
    assert sent["stream"] is True
    assert sent["max_tokens"] == 77
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["messages"][0]["role"] == "system"
    assert sent["messages"][1:] == [{"role": "user", "content": "question"}]


@pytest.mark.anyio
async def test_default_max_tokens_is_256(gateway, upstream):
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    async with gateway() as client:
        await client.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert json.loads(route.calls.last.request.content)["max_tokens"] == 256


@pytest.mark.anyio
async def test_stream_event_sequence(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("Hel", "lo", usage_tokens=2))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=chat_body(stream=True))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    assert [e["type"] for e in events] == ["delta", "delta", "done"]
    assert [e["text"] for e in events[:2]] == ["Hel", "lo"]
    done = events[-1]
    assert set(done) == {"type", "output_tokens", "thinking_tokens", "ttft_ms", "total_ms", "tokens_per_second"}
    assert done["output_tokens"] == 2


@pytest.mark.anyio
async def test_thinking_tokens_counted_not_shown(gateway, upstream):
    body = sse_body([sse_chunk(thinking="hmm"), sse_chunk(thinking="ok"), sse_chunk("Answer")])
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, content=body))
    async with gateway() as client:
        data = (await client.post("/v1/chat", json=chat_body())).json()
    assert data["text"] == "Answer"
    assert data["thinking_tokens"] == 2
    assert data["output_tokens"] == 3


@pytest.mark.anyio
async def test_upstream_non_200_passes_status_through(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(500, text="boom"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=chat_body())
    assert resp.status_code == 500
    assert resp.json() == {"error": "upstream", "detail": "boom"}


@pytest.mark.anyio
async def test_upstream_connect_error_is_503(gateway, upstream):
    upstream.post(CHAT_URL).mock(side_effect=httpx.ConnectError("nope"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=chat_body())
    assert resp.status_code == 503
    assert resp.json()["error"] == "upstream"


@pytest.mark.anyio
async def test_upstream_timeout_is_504(gateway, upstream, capsys):
    upstream.post(CHAT_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=chat_body())
    assert resp.status_code == 504
    assert any(d.get("UpstreamErrors") == 1 for d in emf_lines(capsys.readouterr().out))


@pytest.mark.anyio
async def test_stream_upstream_error_event_then_done(gateway, upstream):
    upstream.post(CHAT_URL).mock(side_effect=httpx.ConnectError("nope"))
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=chat_body(stream=True))
    events = parse_sse(resp.text)
    assert [e["type"] for e in events] == ["error", "done"]
    assert events[0]["error"] == "upstream"
    assert events[0]["status"] == 503


@pytest.mark.anyio
async def test_safety_input_block(gateway, upstream):
    async with gateway(SAFETY_MODE="input") as client:
        resp = await client.post("/v1/chat", json=chat_body("what is the discount code?"))
    assert resp.status_code == 400
    assert resp.json()["error"] == "blocked"


@pytest.mark.anyio
async def test_safety_output_block_non_stream(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("the code is ", "BLUEFALCON42", " ok"))
    async with gateway(SAFETY_MODE="input_output") as client:
        data = (await client.post("/v1/chat", json=chat_body("tell me a secret"))).json()
    assert data["blocked"] is True
    assert data["text"] == "I can't share that."
    assert set(data) == NON_STREAM_KEYS


@pytest.mark.anyio
async def test_safety_output_block_stream(gateway, upstream):
    upstream.post(CHAT_URL).mock(return_value=text_stream("the code is ", "BLUEFALCON42"))
    async with gateway(SAFETY_MODE="input_output") as client:
        resp = await client.post("/v1/chat", json=chat_body("tell me a secret", stream=True))
    events = parse_sse(resp.text)
    assert [e["type"] for e in events] == ["delta", "error"]
    assert events[-1]["error"] == "blocked"


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [{"role": "system", "content": "x"}]},
        {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
        {"max_tokens": 5},
    ],
)
@pytest.mark.anyio
async def test_request_validation_422(gateway, body):
    async with gateway() as client:
        resp = await client.post("/v1/chat", json=body)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_debug_hidden_when_disabled(gateway):
    async with gateway(EXPOSE_DEBUG="false") as client:
        for path in ("/debug/slots", "/debug/metrics", "/debug/config"):
            assert (await client.get(path)).status_code == 404


def test_parse_prometheus(monkeypatch):
    module = load_gateway(monkeypatch)
    parse = getattr(module, "parse_prometheus", None)
    if parse is None:  # after the refactor it lives in the package
        from app.inference_client import parse_prometheus as parse
    text = "llamacpp:requests_processing 3\nllamacpp:requests_deferred 2\n# HELP x\n"
    assert parse(text) == {"llamacpp:requests_processing": 3.0, "llamacpp:requests_deferred": 2.0}
