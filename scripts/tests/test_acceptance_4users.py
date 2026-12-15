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


ME_SMART = {"models": [{"id": "fast", "available": True}, {"id": "smart", "available": True, "reason": None}],
            "caps": {"max_output_tokens": 200}}
ME_NO_SMART = {"models": [{"id": "fast", "available": True},
                          {"id": "smart", "available": False, "reason": "not_configured"}], "caps": {}}


def test_ui_model_is_the_uis_effective_model():
    assert acc.ui_model("smart", ME_SMART) == "smart"
    assert acc.ui_model("smart", ME_NO_SMART) == "fast"  # the UI's fallback
    assert acc.ui_model("smart", {"models": [{"id": "smart", "available": False, "reason": "health_503"}]}) == "smart"
    assert acc.ui_model("fast", ME_SMART) == "fast"
    assert acc.ui_max_tokens(256, ME_SMART) == 200 and acc.ui_max_tokens(256, ME_NO_SMART) == 256


def test_ui_api_sends_exactly_the_uis_message_body():
    seen = {}

    def handler(req):
        seen["path"], seen["body"] = req.url.path, json.loads(req.content)
        return httpx.Response(200, text=sse({"type": "delta", "text": "a"},
                                            {"type": "done", "output_tokens": 1, "model": "fast", "fallback": True,
                                             "fallback_reason": "full"}))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await acc.one_request(client, "http://x", "u-1", 1, [{"role": "user", "content": "q1"},
                                         {"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"}],
                                         200, "smart", 5.0, "/v1/conversations/c1/messages")

    out, _ = asyncio.run(go())
    # frontend/src/lib/stream.ts: {content, max_tokens, stream: true, model}; history stays on the server
    assert seen == {"path": "/v1/conversations/c1/messages",
                    "body": {"content": "q2", "max_tokens": 200, "stream": True, "model": "smart"}}
    assert out.model_sent == "smart" and out.model_answered == "fast" and out.fallback == "full"


def test_ui_user_loop_me_then_conversation_then_messages(tmp_path):
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, req.headers.get("authorization")))
        if req.url.path == "/v1/me":
            return httpx.Response(200, json=ME_SMART)
        if req.url.path == "/v1/conversations":
            return httpx.Response(201, json={"id": "c1"})
        return httpx.Response(200, text=sse({"type": "delta", "text": "a"},
                                            {"type": "done", "output_tokens": 1, "model": "smart"}))

    tokens = tmp_path / "t"
    tokens.write_text("tok-a\ntok-b\n")
    args = acc.argparse.Namespace(user_prefix="u", think_min_s=0, think_max_s=0, max_turns=3, api="ui",
                                  model=None, max_tokens=256, timeout_s=5, api_keys="", token_file=str(tokens))
    real = acc.httpx.AsyncClient
    acc.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    try:
        results = []
        asyncio.run(acc.user_loop(2, "http://x", args, acc.time.monotonic() + 0.05,
                                  acc.random.Random(1), results, lambda o: None))
    finally:
        acc.httpx.AsyncClient = real
    # Page load: /v1/me, the sidebar list; first message: create, stream; then the UI's tail.
    assert calls[0] == ("GET", "/v1/me", "Bearer tok-b")
    assert calls[1][:2] == ("GET", "/v1/conversations")  # list (?limit=50)
    assert calls[2][:2] == ("POST", "/v1/conversations")
    assert calls[3][:2] == ("POST", "/v1/conversations/c1/messages")
    assert calls[4][:2] == ("GET", "/v1/conversations/c1") and calls[5][:2] == ("GET", "/v1/me")
    # Exactly one model request (the message POST) per turn: no title, retry or warm-up calls.
    turns = [c for c in calls if c[1].endswith("/messages")]
    assert len(turns) == len(results) and all(c[0] == "POST" for c in turns)
    assert results and all(r.model_sent == "smart" and r.kind == "ok" and r.side is None for r in results)


def test_failed_ui_side_request_fails_the_run_but_is_not_a_turn():
    async def go():
        def handler(req):
            return httpx.Response(503, json={"error": "conversation_store_unavailable"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await acc.ui_side_request(client, "http://x", "u-1", 2, "/v1/conversations/c1")

    side = asyncio.run(go())
    assert side.side == "GET /v1/conversations/c1" and side.kind == "http_error" and side.status == 503
    ok = acc.Outcome("u-1", 1, 0.0, 200, 300.0, 1000.0, 5, "ok")
    s = acc.summarize([ok, side], 1000)
    assert s["requests"] == 1 and s["per_user"]["u-1"]["requests"] == 1 and s["errors"] == 0
    assert s["side_failures"][0]["request"] == "GET /v1/conversations/c1"
    assert not s["rules"]["0 failed UI side requests (list, create, reload, /v1/me)"] and not s["pass"]
    assert acc.summarize([ok], 1000)["pass"]


def ok_row(user="u-1", model_answered="smart", fallback=None):
    return acc.Outcome(user, 1, 0.0, 200, 300.0, 1000.0, 5, "ok", model_sent="smart",
                       model_answered=model_answered, fallback=fallback)


def test_429_kinds_are_split_by_the_gateway_body():
    assert acc.kind_for(429, '{"error": "overloaded", "limit": "overloaded"}') == "overloaded"
    assert acc.kind_for(429, '{"error": "rate_limited", "limit": "otpm"}') == "rate_limited"
    assert acc.kind_for(429, "not json") == "rate_limited" and acc.kind_for(503, "{}") == "http_error"
    busy = acc.Outcome("u-1", 1, 0.0, 429, None, 5.0, None, "overloaded")
    s = acc.summarize([ok_row(), busy], 1000)
    assert not s["rules"]["0 admission 429s (overloaded)"] and s["rules"]["0 per-user 429s"]
    assert s["per_user"]["u-1"]["overloaded"] == 1


def test_overflow_rules_need_a_full_fallback_and_nothing_else():
    rows = [ok_row("u-{}".format(i)) for i in range(1, 5)] + [ok_row("u-5", "fast", "full"),
                                                             ok_row("u-6", "fast", "full")]
    s = acc.summarize(rows, 1000, ttft_graded=False, overflow=True)
    assert s["pass"] and s["fallbacks"] == {"full": 2}
    assert not any(k.startswith("TTFT") for k in s["rules"])
    no_overflow = acc.summarize(rows[:4], 1000, ttft_graded=False, overflow=True)
    assert not no_overflow["rules"]["overflow happened (>= 1 smart request answered by fast, reason full)"]
    down = acc.summarize(rows + [ok_row("u-6", "fast", "down")], 1000, ttft_graded=False, overflow=True)
    assert not down["rules"]["no fallback for any reason but full"] and not down["pass"]


def test_one_credential_per_user_is_required(tmp_path, capsys):
    tokens = tmp_path / "t"
    tokens.write_text("a\nb\nc\nd\n")
    assert acc.main(["--api", "ui", "--users", "6", "--token-file", str(tokens), "--out", str(tmp_path)]) == 2
    assert "need one credential per user" in capsys.readouterr().err


def test_failed_conversation_create_is_recorded_not_a_crash(tmp_path):
    def handler(req):
        if req.url.path == "/v1/me":
            return httpx.Response(200, json=ME_SMART)
        if req.method == "POST" and req.url.path == "/v1/conversations":
            return httpx.Response(401, json={"error": "unauthorized"})  # e.g. the access token expired
        return httpx.Response(200, json={"conversations": []})

    tokens = tmp_path / "t"
    tokens.write_text("tok\n")
    args = acc.argparse.Namespace(user_prefix="u", think_min_s=0, think_max_s=0, max_turns=3, api="ui",
                                  model=None, max_tokens=256, timeout_s=5, api_keys="", token_file=str(tokens))
    real = acc.httpx.AsyncClient
    acc.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    try:
        results = []
        asyncio.run(acc.user_loop(1, "http://x", args, acc.time.monotonic() + 0.05,
                                  acc.random.Random(1), results, lambda o: None))
    finally:
        acc.httpx.AsyncClient = real
    assert results and all(r.side == "POST /v1/conversations" and r.status == 401 for r in results)
    s = acc.summarize(results, 1000)
    assert s["requests"] == 0 and not s["pass"] and s["side_failures"][0]["status"] == 401
