"""Dev OIDC issuer: code + PKCE flow, single-use codes, refresh, and tokens the
gateway's own verifier (app/jwt_auth.py) accepts: the same code path as Cognito."""

import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import respx

from issuer import Config, create_app

pytestmark = pytest.mark.anyio

ISSUER = "http://localhost:8080/idp"
REDIRECT = "http://localhost:8080/callback"
USERS = {
    "alice": {"sub": "dev-alice", "password": "inferno-dev", "groups": []},
    "admin": {"sub": "dev-admin", "password": "inferno-dev", "groups": ["admin"]},
    "trial": {"sub": "dev-trial", "password": "inferno-dev", "groups": ["tier-trial"]},
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def client(clock):
    cfg = Config(issuer=ISSUER, client_id="inferno-web", redirect_uris=(REDIRECT,), access_ttl_s=900, users=USERS)
    app = create_app(cfg, clock=clock)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://issuer.test")


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_params(challenge, **over):
    p = {"client_id": "inferno-web", "redirect_uri": REDIRECT, "response_type": "code", "scope": "openid",
         "state": "st-1", "code_challenge": challenge, "code_challenge_method": "S256"}
    p.update(over)
    return p


async def login(client, challenge, user="alice", password="inferno-dev"):
    form = {**auth_params(challenge), "username": user, "password": password}
    return await client.post("/idp/authorize", data=form)


async def get_code(client, user="alice"):
    verifier, challenge = pkce()
    resp = await login(client, challenge, user)
    assert resp.status_code == 302
    q = parse_qs(urlsplit(resp.headers["location"]).query)
    assert q["state"] == ["st-1"]
    return q["code"][0], verifier


def token_form(code, verifier, **over):
    f = {"grant_type": "authorization_code", "client_id": "inferno-web", "code": code,
         "redirect_uri": REDIRECT, "code_verifier": verifier}
    f.update(over)
    return f


async def test_discovery_and_jwks(client):
    d = (await client.get("/idp/.well-known/openid-configuration")).json()
    assert d["issuer"] == ISSUER and d["jwks_uri"] == ISSUER + "/jwks.json"
    assert d["code_challenge_methods_supported"] == ["S256"]
    keys = (await client.get("/idp/jwks.json")).json()["keys"]
    assert len(keys) == 1 and keys[0]["kty"] == "RSA" and keys[0]["alg"] == "RS256"
    assert "d" not in keys[0]  # public part only


async def test_authorize_page_validates_request(client):
    _, challenge = pkce()
    ok = await client.get("/idp/authorize", params=auth_params(challenge))
    assert ok.status_code == 200 and 'name="code_challenge"' in ok.text and "alice" in ok.text
    for bad in ({"redirect_uri": "http://evil.test/cb"}, {"client_id": "x"},
                {"code_challenge_method": "plain"}, {"response_type": "token"}):
        resp = await client.get("/idp/authorize", params=auth_params(challenge, **bad))
        assert resp.status_code == 400
        assert "location" not in resp.headers  # never redirect to an unregistered URI


async def test_wrong_password(client):
    _, challenge = pkce()
    resp = await login(client, challenge, password="nope")
    assert resp.status_code == 401 and "Wrong username or password" in resp.text


async def test_code_flow_with_pkce(client):
    code, verifier = await get_code(client)
    resp = await client.post("/idp/token", data=token_form(code, verifier))
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] == 900
    access = jwt.decode(body["access_token"], options={"verify_signature": False})
    assert access["token_use"] == "access" and access["client_id"] == "inferno-web" and "aud" not in access
    assert access["sub"] == "dev-alice" and access["cognito:groups"] == []
    idt = jwt.decode(body["id_token"], options={"verify_signature": False})
    assert idt["aud"] == "inferno-web" and idt["token_use"] == "id"


async def test_code_is_single_use_and_pkce_checked(client):
    code, verifier = await get_code(client)
    bad = await client.post("/idp/token", data=token_form(code, "wrong-verifier"))
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
    # The failed attempt burned the code: the right verifier no longer works either.
    again = await client.post("/idp/token", data=token_form(code, verifier))
    assert again.status_code == 400


async def test_code_expires(client, clock):
    code, verifier = await get_code(client)
    clock.t += 61
    assert (await client.post("/idp/token", data=token_form(code, verifier))).status_code == 400


async def test_redirect_uri_must_match(client):
    code, verifier = await get_code(client)
    resp = await client.post("/idp/token", data=token_form(code, verifier, redirect_uri="http://localhost:3000/x"))
    assert resp.status_code == 400


async def test_refresh(client, clock):
    code, verifier = await get_code(client)
    first = (await client.post("/idp/token", data=token_form(code, verifier))).json()
    clock.t += 600
    resp = await client.post("/idp/token", data={"grant_type": "refresh_token", "client_id": "inferno-web",
                                                 "refresh_token": first["refresh_token"]})
    assert resp.status_code == 200
    second = resp.json()
    assert second["refresh_token"] == first["refresh_token"]
    exp = jwt.decode(second["access_token"], options={"verify_signature": False})["exp"]
    assert exp == int(clock.t) + 900
    bad = await client.post("/idp/token", data={"grant_type": "refresh_token", "client_id": "inferno-web",
                                                "refresh_token": "nope"})
    assert bad.status_code == 400


async def test_logout_redirects_only_to_registered_uri(client):
    ok = await client.get("/idp/logout", params={"client_id": "inferno-web", "logout_uri": REDIRECT})
    assert ok.status_code == 302 and ok.headers["location"] == REDIRECT
    other = await client.get("/idp/logout", params={"client_id": "inferno-web", "logout_uri": "http://evil.test"})
    assert other.status_code == 200 and "location" not in other.headers


async def test_gateway_verifier_accepts_issuer_tokens():
    """The SAME verifier the gateway runs in auth_mode=jwt (Cognito on AWS),
    full verification (signature, iss, exp, client_id) with the real clock."""
    import time

    from app.jwt_auth import JwksCache, JwtVerifier

    cfg = Config(issuer=ISSUER, client_id="inferno-web", redirect_uris=(REDIRECT,), access_ttl_s=900, users=USERS)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cfg, clock=time.time)),
                               base_url="http://issuer.test")
    jwks = (await client.get("/idp/jwks.json")).json()
    results = {}
    with respx.mock() as router:
        router.get("http://dev-issuer:9000/idp/jwks.json").respond(200, json=jwks)
        verifier = JwtVerifier(JwksCache("http://dev-issuer:9000/idp/jwks.json", 3600), ISSUER, "inferno-web",
                               30, "cognito:groups", "free", ("free", "pro", "admin", "grader", "trial"))
        for user in ("alice", "admin", "trial"):
            code, v = await get_code(client, user)
            access = (await client.post("/idp/token", data=token_form(code, v))).json()["access_token"]
            results[user] = await verifier.verify(access)
    assert (results["alice"].user_id, results["alice"].role, results["alice"].tier) == ("dev-alice", "user", "free")
    assert (results["admin"].role, results["admin"].tier) == ("admin", "admin")
    assert results["trial"].tier == "trial"


def test_users_file_is_valid_json():
    from pathlib import Path

    doc = json.loads((Path(__file__).resolve().parent.parent / "users.json").read_text())
    assert {"alice", "bob", "admin", "trial"} <= set(doc["users"])


async def test_hidden_users_can_sign_in_but_are_not_on_the_login_page(clock):
    users = {**USERS, "load-1": {"sub": "dev-load-1", "password": "inferno-dev", "groups": ["tier-pro"],
                                 "hidden": True}}
    cfg = Config(issuer=ISSUER, client_id="inferno-web", redirect_uris=(REDIRECT,), access_ttl_s=900, users=users)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cfg, clock=clock)),
                               base_url="http://issuer.test")
    _, challenge = pkce()
    page = await client.get("/idp/authorize", params=auth_params(challenge))
    assert 'data-user="alice"' in page.text and "load-1" not in page.text
    code, verifier = await get_code(client, "load-1")
    body = (await client.post("/idp/token", data=token_form(code, verifier))).json()
    assert jwt.decode(body["access_token"], options={"verify_signature": False})["sub"] == "dev-load-1"


def test_users_file_has_six_hidden_pro_load_users():
    from pathlib import Path

    doc = json.loads((Path(__file__).resolve().parent.parent / "users.json").read_text())
    load = {k: v for k, v in doc["users"].items() if k.startswith("load-")}
    assert sorted(load) == ["load-{}".format(i) for i in range(1, 7)]
    assert all(v["hidden"] and v["groups"] == ["tier-pro"] for v in load.values())
