"""The redirect URI the UI sends is the one the issuer allows, from ONE source.

Regression: GET /idp/authorize answered 400 "redirect_uri is not registered"
for http://127.0.0.1:8080/callback/ because the UI built the URI from the
page's origin while the issuer had its own hard-coded list (localhost only).
Now both read frontend/public/config.json (and config.dev.json for npm run
dev); the frontend side is frontend/tests/config.test.ts. Matching stays exact.
"""

import base64
import hashlib
import json
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml

from issuer import Config, create_app, redirect_uris_from_configs

pytestmark = pytest.mark.anyio

REPO = Path(__file__).resolve().parents[3]
PUBLIC = REPO / "frontend" / "public"
UI_CONFIGS = [PUBLIC / "config.json", PUBLIC / "config.dev.json"]
USERS = {"demo": {"sub": "dev-demo", "password": "inferno-dev", "groups": [], "name": "Sam Rivera"}}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def ui(name: str) -> dict:
    return json.loads((PUBLIC / name).read_text())


def issuer_client(paths=UI_CONFIGS) -> httpx.AsyncClient:
    cfg = Config(issuer="http://localhost:8080/idp", client_id="inferno-web",
                 redirect_uris=redirect_uris_from_configs(paths), access_ttl_s=900, users=USERS)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cfg)), base_url="http://issuer.test")


def params(redirect_uri: str) -> dict:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return {"client_id": "inferno-web", "redirect_uri": redirect_uri, "response_type": "code",
            "scope": "openid", "state": "s", "code_challenge": challenge, "code_challenge_method": "S256"}


def test_allow_list_is_exactly_the_ui_configs_uris():
    expected = []
    for path in UI_CONFIGS:
        data = json.loads(path.read_text())
        expected += [data["redirectUri"], data["logoutRedirectUri"]]
    assert redirect_uris_from_configs(UI_CONFIGS) == tuple(expected)
    assert "http://127.0.0.1:8080/callback/" in expected  # the URL make up prints


@pytest.mark.parametrize("name", ["config.json", "config.dev.json"])
async def test_the_uis_redirect_uri_is_accepted_and_signs_in(name):
    redirect = ui(name)["redirectUri"]
    async with issuer_client() as client:
        page = await client.get("/idp/authorize", params=params(redirect))
        assert page.status_code == 200, page.text  # the sign-in form, not 400
        form = {**params(redirect), "username": "demo", "password": "inferno-dev"}
        resp = await client.post("/idp/authorize", data=form)
    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith(redirect + "?") and "code" in parse_qs(urlsplit(location).query)


@pytest.mark.parametrize("variant", [
    "http://127.0.0.1:8080/callback",          # trailing slash dropped
    "http://localhost:8080/callback/",         # other host for the same machine
    "http://127.0.0.1:8080/callback/extra",    # prefix match would allow this
    "http://127.0.0.1:8080/callback/?x=1",
    "https://127.0.0.1:8080/callback/",
])
async def test_matching_stays_exact(variant):
    async with issuer_client() as client:
        resp = await client.get("/idp/authorize", params=params(variant))
    assert resp.status_code == 400 and "redirect_uri is not registered" in resp.text


async def test_logout_returns_only_to_the_registered_login_page():
    login = ui("config.json")["logoutRedirectUri"]
    async with issuer_client() as client:
        ok = await client.get("/idp/logout", params={"client_id": "inferno-web", "logout_uri": login})
        bad = await client.get("/idp/logout", params={"client_id": "inferno-web",
                                                      "logout_uri": "http://localhost:8080/login/"})
    assert ok.status_code == 302 and ok.headers["location"] == login
    assert bad.status_code == 200 and "location" not in bad.headers  # signed out, not redirected


def test_config_from_env_reads_client_configs(monkeypatch):
    monkeypatch.setenv("CLIENT_CONFIGS", ",".join(str(p) for p in UI_CONFIGS))
    assert Config.from_env().redirect_uris == redirect_uris_from_configs(UI_CONFIGS)


def test_a_config_without_uris_fails_at_startup(tmp_path, monkeypatch):
    bad = tmp_path / "config.json"
    bad.write_text(json.dumps({"clientId": "inferno-web", "redirectUri": "/callback/"}))
    with pytest.raises(ValueError, match="redirectUri must be an absolute URL"):
        redirect_uris_from_configs([bad])
    monkeypatch.setenv("CLIENT_CONFIGS", "")
    with pytest.raises(ValueError, match="no redirect URI"):
        Config.from_env()


def test_compose_gives_the_issuer_the_ui_configs():
    """The container reads the SAME files the frontend image is built from."""
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    issuer = compose["services"]["dev-issuer"]
    assert "./frontend/public:/ui-config:ro" in issuer["volumes"]
    paths = issuer["environment"]["CLIENT_CONFIGS"].split(",")
    assert paths == ["/ui-config/config.json", "/ui-config/config.dev.json"]
    assert "REDIRECT_URIS" not in issuer["environment"]
