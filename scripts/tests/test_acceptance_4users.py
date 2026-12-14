"""4-user acceptance test: outcome classification and pass rules (httpx MockTransport)."""

import asyncio
import json

import httpx
from _load import load

acc = load("acceptance_4users")


def sse(*events):
    return "".join("data: {}\n\n".format(json.dumps(e)) for e in events)


def call(handler, timeout_s=5.0):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await acc.one_request(client, "http://x/g/secret", "u-1", 1,
                                         [{"role": "user", "content": "hi"}], 50, None, timeout_s)
    return asyncio.run(go())


def test_stream_ok_measures_ttft_and_keeps_the_answer():
    body = sse({"type": "delta", "text": "Hel"}, {"type": "delta", "text": "lo"},
               {"type": "done", "output_tokens": 2, "ttft_ms": 5})
    out, text = call(lambda req: httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}))
    assert out.kind == "ok" and text == "Hello" and out.output_tokens == 2 and out.ttft_ms is not None


def test_429_error_event_and_missing_done_are_failures():
    assert call(lambda req: httpx.Response(429, json={"detail": "slow down"}))[0].kind == "rate_limited"
    assert call(lambda req: httpx.Response(200, text=sse({"type": "error", "detail": "x"})))[0].kind == "stream_error"
    assert call(lambda req: httpx.Response(200, text=sse({"type": "delta", "text": "a"})))[0].kind == "stream_error"
    assert call(lambda req: httpx.Response(503, text="no"))[0].kind == "http_error"


def test_the_request_is_the_professor_contract_with_stream_on():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, text=sse({"type": "done", "output_tokens": 0}))

    call(handler)
    assert seen == {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 50, "stream": True,
                    "user_id": "u-1"}


def o(kind, ttft=100.0, user="u-1"):
    return acc.Outcome(user, 1, 0.0, 200, ttft, 500.0, 10, kind)


def test_pass_rules():
    good = [o("ok", t, "u-{}".format(i % 4)) for i, t in enumerate([100, 200, 300, 400] * 5)]
    s = acc.summarize(good, 1000)
    assert s["pass"] and s["ttft_ms"]["p95"] == 400
    assert not acc.summarize(good + [o("rate_limited")], 1000)["rules"]["0 per-user 429s"]
    assert not acc.summarize(good + [o("timeout")], 1000)["rules"]["0 timeouts"]
    assert not acc.summarize(good + [o("ok", 5000)] * 3, 1000)["rules"]["TTFT p95 < 1000 ms"]


def test_token_is_redacted():
    assert acc.redact("http://h/g/abc_DEF-1/v1/chat") == "http://h/g/<token>/v1/chat"


def test_ttft_can_be_recorded_without_grading():
    slow = [o("ok", 5000, "u-{}".format(i)) for i in range(4)]
    assert not acc.summarize(slow, 1000)["pass"]
    s = acc.summarize(slow, 1000, ttft_graded=False)
    assert s["pass"] and s["ttft_ms"]["p95"] == 5000 and not any("TTFT" in r for r in s["rules"])
