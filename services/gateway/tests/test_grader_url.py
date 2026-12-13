"""Conformance F1/F2: the grader URL /g/<token>/... and expose_debug=grader.

The professor's files send no Authorization header. On AWS (auth on) a TA sets
ALB_DNS=<alb>/g/<token>; every original builds "http://" + ALB_DNS + path.
"""

import hashlib
import json

import httpx
import pytest

from _gw import CHAT_URL, INFERENCE_URL, log_events, metric_sum, text_stream
from app.auth import hash_key
from app.config import Settings
from app.grader_url import GraderUrlMiddleware, split_prefix

pytestmark = pytest.mark.anyio

TOKEN = "Tk-grader-0123456789abcdef"
TOKEN_SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
FUTURE = "2999-01-01T00:00:00Z"
PAST = "2001-01-01T00:00:00Z"
USER_KEY = "inf_user_test_key"
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "user_id": "ta-1"}


@pytest.fixture
def keys_file(tmp_path):
    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"keys": {hash_key(USER_KEY): {"user_id": "alice", "role": "user",
                                                               "tier": "free"}}}))
    return str(path)


def env(keys_file, **extra):
    return {"AUTH_MODE": "api_key", "API_KEYS_FILE": keys_file, "GRADER_URL_SHA256": TOKEN_SHA,
            "GRADER_URL_EXPIRES": FUTURE, **extra}


def assert_no_token(out: str) -> None:
    assert TOKEN not in out
    assert TOKEN_SHA not in out


# ------------------------------------------------------------------ prefix parsing
def test_split_prefix():
    assert split_prefix("/g/abc/v1/chat") == ("abc", "/v1/chat")
    assert split_prefix("/g/abc/") == ("abc", "/")
    assert split_prefix("/g/abc") == ("abc", "/")
    assert split_prefix("/g//v1/chat") is None
    assert split_prefix("/v1/chat") is None
    assert split_prefix("/gx/abc/v1/chat") is None


# ------------------------------------------------------------------ settings
def test_settings_require_expiry_and_valid_hash():
    with pytest.raises(ValueError, match="GRADER_URL_EXPIRES"):
        Settings.from_env({"GRADER_URL_SHA256": TOKEN_SHA})
    with pytest.raises(ValueError, match="GRADER_URL_EXPIRES"):
        Settings.from_env({"GRADING_ANONYMOUS_TIER": "grader"})
    with pytest.raises(ValueError, match="64 lowercase hex"):
        Settings.from_env({"GRADER_URL_SHA256": "abc", "GRADER_URL_EXPIRES": FUTURE})
    with pytest.raises(ValueError, match="UTC offset"):
        Settings.from_env({"GRADER_URL_SHA256": TOKEN_SHA, "GRADER_URL_EXPIRES": "2999-01-01T00:00:00"})
    with pytest.raises(ValueError, match="GRADING_ANONYMOUS_TIER"):
        Settings.from_env({"GRADING_ANONYMOUS_TIER": "root", "GRADER_URL_EXPIRES": FUTURE})
    s = Settings.from_env({"GRADER_URL_SHA256": TOKEN_SHA.upper(), "GRADER_URL_EXPIRES": FUTURE})
    assert s.grader_url_sha256 == TOKEN_SHA and s.grader_url_expires == 32472144000.0


def test_expose_debug_values():
    assert Settings.from_env({}).expose_debug == "off"
    assert Settings.from_env({"EXPOSE_DEBUG": "false"}).expose_debug == "off"
    assert Settings.from_env({"EXPOSE_DEBUG": "true"}).expose_debug == "admin"  # pre-F2 meaning kept
    assert Settings.from_env({"EXPOSE_DEBUG": "grader"}).expose_debug == "grader"
    with pytest.raises(ValueError):
        Settings.from_env({"EXPOSE_DEBUG": "yes"})


# ------------------------------------------------------------------ /v1/chat
async def test_bare_host_still_needs_a_credential(gateway, upstream, keys_file):
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(**env(keys_file)) as client:
        resp = await client.post("/v1/chat", json=BODY)
    assert resp.status_code == 401


async def test_grader_url_serves_chat_as_grader(gateway, upstream, keys_file, capsys):
    chat = upstream.post(CHAT_URL).mock(return_value=text_stream("hello"))
    async with gateway(**env(keys_file)) as client:
        resp = await client.post("/g/{}/v1/chat".format(TOKEN), json=BODY)
        stream = await client.post("/g/{}/v1/chat".format(TOKEN), json={**BODY, "stream": True})
    assert resp.status_code == 200 and chat.called
    assert set(resp.json()) == {"text", "output_tokens", "ttft_ms", "total_ms", "tokens_per_second",
                                "thinking_tokens", "blocked"}  # the professor's contract
    assert stream.status_code == 200 and '"type": "done"' in stream.text
    out = capsys.readouterr().out
    assert_no_token(out)
    assert {e["user_id"] for e in log_events(out, "request_complete")} == {"grader:ta-1"}
    assert not log_events(out, "user_id_ignored")
    assert metric_sum(out, "GraderUrlRequests") == 2


async def test_grader_identity_is_grader_tier_not_admin(gateway, upstream, keys_file):
    async with gateway(**env(keys_file)) as client:
        stats = await client.get("/g/{}/v1/admin/stats".format(TOKEN))
        convs = await client.get("/g/{}/v1/conversations".format(TOKEN))
    # The prefix grants /v1/chat and /debug/* only; admin and history still need credentials.
    assert stats.status_code == 401
    assert convs.status_code == 401


async def test_grader_identity_object():
    from app.auth import Authenticator

    ident = Authenticator.grader("ta-1")
    assert (ident.user_id, ident.role, ident.tier, ident.authenticated) == ("grader:ta-1", "grader", "grader",
                                                                            True)


@pytest.mark.parametrize("case", ["wrong", "expired", "off"])
async def test_refused_prefix_is_an_ordinary_404(gateway, upstream, keys_file, capsys, case):
    chat = upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    extra = {"wrong": {}, "expired": {"GRADER_URL_EXPIRES": PAST}, "off": {"GRADER_URL_SHA256": ""}}[case]
    token = "not-the-token" if case == "wrong" else TOKEN
    async with gateway(**env(keys_file, **extra)) as client:
        resp = await client.post("/g/{}/v1/chat".format(token), json=BODY)
        unknown = await client.get("/no/such/path")
    assert resp.status_code == 404 and not chat.called
    assert resp.json() == unknown.json() == {"detail": "Not Found"}  # does not reveal the feature
    out = capsys.readouterr().out
    assert_no_token(out)
    assert "not-the-token" not in out
    ev = log_events(out, "grader_url_rejected")
    assert ev and ev[0]["reason"] == {"wrong": "wrong_token", "expired": "expired", "off": "off"}[case]
    assert ev[0]["path"] == "/v1/chat"


async def test_scope_rewritten_in_place_for_access_logs():
    """uvicorn's access log reads the SAME scope dict after the app ran: the
    token must be gone from it, for accepted and refused requests."""
    seen = {}

    async def inner(scope, receive, send):
        seen["path"] = scope["path"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b""}

    sent = []

    async def send(msg):
        sent.append(msg)

    mw = GraderUrlMiddleware(inner, TOKEN_SHA, expires=4e9, clock=lambda: 1.0)
    ok = {"type": "http", "path": "/g/{}/debug/slots".format(TOKEN), "raw_path": b"x"}
    await mw(ok, receive, send)
    assert ok["path"] == seen["path"] == "/debug/slots" and ok["raw_path"] == b"/debug/slots"
    assert ok["state"]["grader"] is True
    bad = {"type": "http", "path": "/g/wrong/debug/slots", "raw_path": b"x"}
    await mw(bad, receive, send)
    assert bad["path"] == "/g/***/debug/slots" and b"wrong" not in bad["raw_path"]
    assert sent[-2]["status"] == 404


async def test_health_through_prefix(gateway, keys_file):
    async with gateway(**env(keys_file)) as client:
        assert (await client.get("/g/{}/health".format(TOKEN))).json() == {"status": "ok"}
        assert (await client.get("/health")).json() == {"status": "ok"}


# ------------------------------------------------------------------ /debug (F2)
async def test_debug_only_on_grader_url(gateway, upstream, keys_file):
    upstream.get(INFERENCE_URL + "/slots").mock(return_value=httpx.Response(200, json=[{"id": 0}]))
    upstream.get(INFERENCE_URL + "/metrics").mock(return_value=httpx.Response(200, text="m 1"))
    async with gateway(**env(keys_file, EXPOSE_DEBUG="grader")) as client:
        for path in ("/debug/config", "/debug/slots", "/debug/metrics"):
            assert (await client.get(path)).status_code == 404
            assert (await client.get(path, headers={"Authorization": "Bearer " + USER_KEY})).status_code == 404
            assert (await client.get("/g/{}{}".format(TOKEN, path))).status_code == 200
        cfg = (await client.get("/g/{}/debug/config".format(TOKEN))).json()
    assert TOKEN_SHA not in json.dumps(cfg)
    assert "input_caps" in cfg


async def test_debug_off_even_on_grader_url(gateway, keys_file):
    async with gateway(**env(keys_file, EXPOSE_DEBUG="off")) as client:
        assert (await client.get("/g/{}/debug/config".format(TOKEN))).status_code == 404


# ------------------------------------------------------------------ grading_anonymous_tier
async def test_grading_anonymous_tier_window(gateway, upstream, keys_file, capsys):
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(**env(keys_file, GRADING_ANONYMOUS_TIER="grader")) as client:
        anon = await client.post("/v1/chat", json=BODY)
        wrong = await client.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer nope"})
        convs = await client.get("/v1/conversations")
    assert anon.status_code == 200
    assert wrong.status_code == 401  # a wrong credential is never downgraded to anonymous
    assert convs.status_code == 401  # only /v1/chat
    assert {e["user_id"] for e in log_events(capsys.readouterr().out, "request_complete")} == {"anon:ta-1"}


async def test_grading_anonymous_tier_closes_after_expiry(gateway, upstream, keys_file):
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(**env(keys_file, GRADING_ANONYMOUS_TIER="grader", GRADER_URL_EXPIRES=PAST)) as client:
        assert (await client.post("/v1/chat", json=BODY)).status_code == 401


async def test_grading_anonymous_tier_off_by_default(gateway, upstream, keys_file):
    upstream.post(CHAT_URL).mock(return_value=text_stream("x"))
    async with gateway(**env(keys_file)) as client:
        assert (await client.post("/v1/chat", json=BODY)).status_code == 401
