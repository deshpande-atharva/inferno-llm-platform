"""Phase 5: auth_mode=jwt. OIDC access tokens verified against a JWKS (cached),
API keys still accepted (routed by token shape), fail closed without keys."""

import base64
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from _gw import CHAT_URL, log_events, metric_sum, text_stream
from app.auth import hash_key
from app.jwt_auth import JwksCache, JwksUnavailable, JwtInvalid, JwtVerifier, looks_like_jwt

pytestmark = pytest.mark.anyio

JWKS_URL = "http://issuer.test/jwks.json"
ISSUER = "http://localhost:8080/idp"
CLIENT_ID = "inferno-web"
TIERS = ("free", "pro", "admin", "grader", "trial")
USER_KEY = "inf_user_test_key"
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "user_id": "spoofed"}


def new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY = new_key()
OTHER_KEY = new_key()


def jwks(*pairs):
    keys = []
    for kid, private in pairs:
        jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
        keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
    return {"keys": keys}


def token(private=KEY, kid="k1", alg="RS256", **claims):
    now = int(time.time())
    body = {"iss": ISSUER, "sub": "user-alice", "iat": now, "exp": now + 300, "token_use": "access",
            "client_id": CLIENT_ID, "cognito:groups": []}
    body.update(claims)
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, private, algorithm=alg, headers={"kid": kid})


def verifier(cache, audience=CLIENT_ID):
    return JwtVerifier(cache, ISSUER, audience, 30, "cognito:groups", "free", TIERS)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ----------------------------------------------------------------- unit tests
def test_token_shape():
    assert looks_like_jwt(token())
    assert not looks_like_jwt("inf_abcDEF-123_xyz")  # API keys never have dots
    assert not looks_like_jwt("a.b.c")
    assert not looks_like_jwt("..")


async def test_valid_token_claims(upstream):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    v = verifier(JwksCache(JWKS_URL, 3600))
    c = await v.verify(token())
    assert (c.user_id, c.role, c.tier) == ("user-alice", "user", "free")
    c = await v.verify(token(**{"cognito:groups": ["tier-pro"]}))
    assert c.tier == "pro"
    c = await v.verify(token(**{"cognito:groups": ["tier-nope", "tier-trial"]}))
    assert c.tier == "trial"
    c = await v.verify(token(**{"cognito:groups": ["admin"]}))
    assert (c.role, c.tier) == ("admin", "admin")


@pytest.mark.parametrize("claims,reason", [
    ({"exp": int(time.time()) - 120}, "expired"),
    ({"iss": "http://evil.test"}, "bad_issuer"),
    ({"client_id": "other-app"}, "bad_audience"),
    ({"token_use": "id"}, "not_access_token"),
    ({"sub": None}, "bad_token"),
    ({"nbf": int(time.time()) + 600}, "bad_token"),
])
async def test_rejected_claims(upstream, claims, reason):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    v = verifier(JwksCache(JWKS_URL, 3600))
    with pytest.raises(JwtInvalid) as err:
        await v.verify(token(**claims))
    assert err.value.reason == reason


async def test_audience_from_aud_claim(upstream):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    v = verifier(JwksCache(JWKS_URL, 3600))
    assert (await v.verify(token(client_id=None, aud=[CLIENT_ID]))).user_id == "user-alice"
    assert (await verifier(JwksCache(JWKS_URL, 3600), audience="").verify(token(client_id="x"))).user_id


async def test_expired_within_leeway_accepted(upstream):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    v = verifier(JwksCache(JWKS_URL, 3600))
    assert (await v.verify(token(exp=int(time.time()) - 10))).user_id == "user-alice"


async def test_wrong_signature_and_alg_confusion(upstream):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    v = verifier(JwksCache(JWKS_URL, 3600))
    with pytest.raises(JwtInvalid) as err:
        await v.verify(token(private=OTHER_KEY))
    assert err.value.reason == "bad_token"
    # HS256 "signed" with the public key, and alg=none: refused before any key lookup.
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": "k1"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "x"}).encode()).rstrip(b"=").decode()
    for bad in (header + "." + payload + ".", token(private="secret-from-the-public-key-0123456789", alg="HS256")):
        with pytest.raises(JwtInvalid) as err:
            await v.verify(bad)
        assert err.value.reason == "bad_alg"


async def test_jwks_cached_and_refetched_for_unknown_kid(upstream):
    route = upstream.get(JWKS_URL).mock(side_effect=[
        httpx.Response(200, json=jwks(("k1", KEY))),
        httpx.Response(200, json=jwks(("k1", KEY), ("k2", OTHER_KEY))),
    ])
    clock = Clock()
    v = verifier(JwksCache(JWKS_URL, 3600, clock=clock))
    for _ in range(5):
        await v.verify(token())
    assert route.call_count == 1
    # A rotated key: one refetch, then accepted.
    clock.t += 31
    assert (await v.verify(token(private=OTHER_KEY, kid="k2"))).user_id == "user-alice"
    assert route.call_count == 2


async def test_unknown_kid_flood_is_rate_limited(upstream):
    route = upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    clock = Clock()
    v = verifier(JwksCache(JWKS_URL, 3600, clock=clock))
    await v.verify(token())
    for i in range(20):
        with pytest.raises(JwtInvalid):
            await v.verify(token(kid="forged-{}".format(i)))
    assert route.call_count == 1


async def test_stale_keys_used_when_jwks_down(upstream):
    route = upstream.get(JWKS_URL).mock(side_effect=[
        httpx.Response(200, json=jwks(("k1", KEY))), httpx.ConnectError("down")])
    clock = Clock()
    v = verifier(JwksCache(JWKS_URL, 60, clock=clock))
    await v.verify(token())
    clock.t += 120  # cache expired, refetch fails: old keys still work
    assert (await v.verify(token())).user_id == "user-alice"
    assert route.call_count == 2


async def test_no_keys_fails_closed_then_recovers(upstream):
    route = upstream.get(JWKS_URL).mock(side_effect=[
        httpx.ConnectError("down"), httpx.Response(200, json=jwks(("k1", KEY)))])
    clock = Clock()
    v = verifier(JwksCache(JWKS_URL, 3600, clock=clock))
    with pytest.raises(JwksUnavailable):
        await v.verify(token())
    with pytest.raises(JwksUnavailable):  # within the retry gap: no second fetch
        await v.verify(token())
    assert route.call_count == 1
    clock.t += 6
    assert (await v.verify(token())).user_id == "user-alice"


# ------------------------------------------------------------ through the app
@pytest.fixture
def jwt_env(tmp_path):
    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"keys": {hash_key(USER_KEY): {"user_id": "loadtest", "tier": "grader"}}}))
    return {"AUTH_MODE": "jwt", "API_KEYS_FILE": str(path), "JWT_JWKS_URL": JWKS_URL,
            "JWT_ISSUER": ISSUER, "JWT_AUDIENCE": CLIENT_ID}


def bearer(value):
    return {"Authorization": "Bearer " + value}


async def test_jwt_mode_accepts_jwt_and_api_key(gateway, upstream, jwt_env, capsys):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    async with gateway(**jwt_env) as client:
        a = await client.post("/v1/chat", json=BODY, headers=bearer(token()))
        b = await client.post("/v1/chat", json=BODY, headers=bearer(USER_KEY))
    assert a.status_code == 200 and b.status_code == 200
    # The professor's response contract is unchanged.
    assert set(a.json()) == {"text", "output_tokens", "ttft_ms", "total_ms", "tokens_per_second",
                             "thinking_tokens", "blocked"}
    users = [e["user_id"] for e in log_events(capsys.readouterr().out, "request_complete")]
    assert users == ["user-alice", "loadtest"]


async def test_jwt_mode_rejections(gateway, upstream, jwt_env, capsys):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    route = upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    async with gateway(**jwt_env) as client:
        expired = await client.post("/v1/chat", json=BODY, headers=bearer(token(exp=int(time.time()) - 600)))
        missing = await client.post("/v1/chat", json=BODY)
        bad_key = await client.post("/v1/chat", json=BODY, headers=bearer("nope"))
    assert expired.status_code == 401 and expired.json()["reason"] == "jwt_expired"
    assert expired.headers["www-authenticate"] == "Bearer"
    assert missing.json()["reason"] == "missing" and bad_key.json()["reason"] == "invalid"
    assert not route.called
    out = capsys.readouterr().out
    assert metric_sum(out, "AuthFailures") == 3
    assert metric_sum(out, "JwksFetches") == 1


async def test_jwt_mode_jwks_down_is_503(gateway, upstream, jwt_env):
    upstream.get(JWKS_URL).mock(side_effect=httpx.ConnectError("down"))
    async with gateway(**jwt_env) as client:
        resp = await client.post("/v1/chat", json=BODY, headers=bearer(token()))
    assert resp.status_code == 503
    assert resp.json()["error"] == "auth_unavailable" and resp.headers["retry-after"] == "5"


async def test_jwt_conversations_and_admin(gateway, upstream, jwt_env):
    upstream.get(JWKS_URL).respond(200, json=jwks(("k1", KEY)))
    async with gateway(EXPOSE_DEBUG="true", **jwt_env) as client:
        created = await client.post("/v1/conversations", json={}, headers=bearer(token()))
        assert created.status_code == 201
        listed = await client.get("/v1/conversations", headers=bearer(token(sub="user-bob")))
        assert listed.json()["conversations"] == []  # bob does not see alice's conversation
        assert (await client.get("/debug/config", headers=bearer(token()))).status_code == 403
        admin = token(**{"cognito:groups": ["admin"]})
        assert (await client.get("/debug/config", headers=bearer(admin))).status_code == 200


def test_jwt_mode_needs_issuer_settings():
    from app.config import Settings

    with pytest.raises(ValueError, match="JWT_JWKS_URL"):
        Settings.from_env({"AUTH_MODE": "jwt"})
    s = Settings.from_env({"AUTH_MODE": "jwt", "JWT_JWKS_URL": JWKS_URL, "JWT_ISSUER": ISSUER})
    assert s.jwt_jwks_cache_s == 3600 and s.jwt_leeway_s == 30 and s.jwt_groups_claim == "cognito:groups"
