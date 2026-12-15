"""Dev OIDC issuer (Phase 5). LOCAL ONLY: never deployed, not in SERVICE_DIRS.

A tiny stand-in for the Cognito Hosted UI, so the chat UI and the gateway run
the SAME code locally as on AWS:

  UI       authorization code + PKCE (S256) against /idp/authorize and
           /idp/token, refresh with grant_type=refresh_token
  gateway  verifies RS256 access tokens against /idp/jwks.json
           (auth_mode=jwt, app/jwt_auth.py)

Tokens copy Cognito's claim shapes: the access token has token_use=access,
client_id (no aud), username, cognito:groups; the ID token has aud, email,
name. Test users and their groups come from users.json ("admin" -> role
admin; "tier-<name>" -> rate-limit tier).

Deliberately small: in-memory codes (single use, CODE_TTL_S) and refresh
tokens (lost on restart: users sign in again), a NEW signing key at every
start (the gateway refetches the JWKS on the unknown kid), one registered
public client (no secret, PKCE required), redirect URIs from an allow-list
matched EXACTLY (no prefix or trailing-slash leniency, as Cognito).

Environment:
  ISSUER              public issuer URL, as the BROWSER reaches it
                      (default http://localhost:8080/idp, through the alb)
  CLIENT_ID           default inferno-web
  CLIENT_CONFIGS      comma-separated paths of the UI's runtime config files
                      (frontend/public/config.json, config.dev.json, mounted
                      read-only): their redirectUri and logoutRedirectUri ARE
                      the allow-list, so the UI and the issuer cannot drift
  ACCESS_TOKEN_TTL_S  default 900 (Cognito's default is 3,600; shorter here so
                      the UI's refresh path is exercised)
  USERS_FILE          default users.json next to this file
"""

import base64
import hashlib
import html
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jwt.algorithms import RSAAlgorithm

PREFIX = "/idp"
CODE_TTL_S = 60
REFRESH_TTL_S = 8 * 3600


@dataclass
class Config:
    issuer: str
    client_id: str
    redirect_uris: tuple[str, ...]
    access_ttl_s: int
    users: dict[str, dict]

    @classmethod
    def from_env(cls) -> "Config":
        users_file = os.environ.get("USERS_FILE", str(Path(__file__).with_name("users.json")))
        with open(users_file, encoding="utf-8") as f:
            users = json.load(f)["users"]
        configs = os.environ.get("CLIENT_CONFIGS", "")
        return cls(
            issuer=os.environ.get("ISSUER", "http://localhost:8080/idp").rstrip("/"),
            client_id=os.environ.get("CLIENT_ID", "inferno-web"),
            redirect_uris=redirect_uris_from_configs(p.strip() for p in configs.split(",") if p.strip()),
            access_ttl_s=int(os.environ.get("ACCESS_TOKEN_TTL_S", "900")),
            users=users,
        )


def redirect_uris_from_configs(paths) -> tuple[str, ...]:
    """The allow-list: redirectUri and logoutRedirectUri of each UI config file,
    verbatim. A file without them is an error at startup, not a 400 at sign-in."""
    uris: list[str] = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for field in ("redirectUri", "logoutRedirectUri"):
            value = data.get(field)
            if not isinstance(value, str) or not value.startswith(("http://", "https://")):
                raise ValueError("{}: {} must be an absolute URL, got {!r}".format(path, field, value))
            if value not in uris:
                uris.append(value)
    if not uris:
        raise ValueError("CLIENT_CONFIGS names no UI config file: no redirect URI would be allowed")
    return tuple(uris)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def s256(verifier: str) -> str:
    return b64url(hashlib.sha256(verifier.encode()).digest())


def oauth_error(code: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": description}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def create_app(config: Config | None = None, clock=time.time) -> FastAPI:
    cfg = config or Config.from_env()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = secrets.token_hex(8)
    jwk = {**json.loads(RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "use": "sig", "alg": "RS256"}
    codes: dict[str, dict] = {}
    refresh_tokens: dict[str, dict] = {}

    app = FastAPI(title="Inferno dev OIDC issuer (local only)", docs_url=None, redoc_url=None)

    def sign(claims: dict) -> str:
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})

    def tokens_for(username: str, scope: str, auth_time: int, refresh: str | None = None) -> dict:
        user = cfg.users[username]
        now = int(clock())
        groups = list(user.get("groups", []))
        access = sign({
            "iss": cfg.issuer, "sub": user["sub"], "client_id": cfg.client_id, "token_use": "access",
            "scope": scope, "auth_time": auth_time, "iat": now, "exp": now + cfg.access_ttl_s,
            "jti": str(uuid.uuid4()), "username": username, "cognito:groups": groups,
        })
        id_token = sign({
            "iss": cfg.issuer, "sub": user["sub"], "aud": cfg.client_id, "token_use": "id",
            "auth_time": auth_time, "iat": now, "exp": now + cfg.access_ttl_s,
            "cognito:username": username, "cognito:groups": groups,
            "email": user.get("email", ""), "name": user.get("name", username),
        })
        if refresh is None:
            refresh = secrets.token_urlsafe(32)
            refresh_tokens[refresh] = {"username": username, "scope": scope, "auth_time": auth_time,
                                       "expires": now + REFRESH_TTL_S}
        return {"access_token": access, "id_token": id_token, "refresh_token": refresh,
                "token_type": "Bearer", "expires_in": cfg.access_ttl_s}

    def redirect_ok(uri: str) -> bool:
        return uri in cfg.redirect_uris

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get(PREFIX + "/.well-known/openid-configuration")
    async def discovery():
        return {
            "issuer": cfg.issuer,
            "authorization_endpoint": cfg.issuer + "/authorize",
            "token_endpoint": cfg.issuer + "/token",
            "jwks_uri": cfg.issuer + "/jwks.json",
            "end_session_endpoint": cfg.issuer + "/logout",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "subject_types_supported": ["public"],
            "token_endpoint_auth_methods_supported": ["none"],
        }

    @app.get(PREFIX + "/jwks.json")
    async def jwks():
        return {"keys": [jwk]}

    def check_authorize(params: dict[str, str]) -> str | None:
        """None when the request is acceptable, else what is wrong. Errors are
        shown on the page, never redirected to an unknown redirect_uri."""
        if params.get("client_id") != cfg.client_id:
            return "unknown client_id"
        if not redirect_ok(params.get("redirect_uri", "")):
            return "redirect_uri is not registered"
        if params.get("response_type") != "code":
            return "response_type must be code"
        if params.get("code_challenge_method") != "S256" or len(params.get("code_challenge", "")) < 43:
            return "PKCE with code_challenge_method=S256 is required"
        return None

    AUTH_PARAMS = ("client_id", "redirect_uri", "response_type", "scope", "state",
                   "code_challenge", "code_challenge_method")

    def login_page(params: dict[str, str], error: str = "", status: int = 200) -> HTMLResponse:
        hidden = "".join('<input type="hidden" name="{}" value="{}">'.format(
            n, html.escape(params.get(n, ""), quote=True)) for n in AUTH_PARAMS)
        users = "".join(
            '<button type="button" class="user" data-user="{u}"><b>{u}</b><span>{g}</span></button>'.format(
                u=html.escape(name), g=html.escape(", ".join(info.get("groups", [])) or "free tier"))
            for name, info in cfg.users.items() if not info.get("hidden"))  # load-test accounts stay off the page
        err = '<p class="err" role="alert">{}</p>'.format(html.escape(error)) if error else ""
        return HTMLResponse(LOGIN_HTML.replace("{{hidden}}", hidden).replace("{{users}}", users)
                            .replace("{{error}}", err), status_code=status,
                            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    @app.get(PREFIX + "/authorize")
    async def authorize_form(request: Request):
        params = dict(request.query_params)
        problem = check_authorize(params)
        if problem:
            return HTMLResponse("<h1>Bad request</h1><p>{}</p>".format(html.escape(problem)), status_code=400)
        return login_page(params)

    @app.post(PREFIX + "/authorize")
    async def authorize_submit(request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        problem = check_authorize(form)
        if problem:
            return HTMLResponse("<h1>Bad request</h1><p>{}</p>".format(html.escape(problem)), status_code=400)
        username = form.get("username", "").strip().lower()
        user = cfg.users.get(username)
        if user is None or not secrets.compare_digest(form.get("password", ""), user["password"]):
            return login_page(form, "Wrong username or password.", status=401)
        code = secrets.token_urlsafe(24)
        codes[code] = {"username": username, "client_id": form["client_id"], "redirect_uri": form["redirect_uri"],
                       "challenge": form["code_challenge"], "scope": form.get("scope", "openid"),
                       "expires": clock() + CODE_TTL_S, "auth_time": int(clock())}
        query = {"code": code}
        if form.get("state"):
            query["state"] = form["state"]
        return RedirectResponse(form["redirect_uri"] + "?" + urlencode(query), status_code=302)

    @app.post(PREFIX + "/token")
    async def token(request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        if form.get("client_id") != cfg.client_id:
            return oauth_error("invalid_client", "unknown client_id", 401)
        grant = form.get("grant_type")
        if grant == "authorization_code":
            entry = codes.pop(form.get("code", ""), None)  # single use, even when it fails below
            if entry is None or entry["expires"] < clock():
                return oauth_error("invalid_grant", "code is invalid, used or expired")
            if entry["redirect_uri"] != form.get("redirect_uri") or entry["client_id"] != form["client_id"]:
                return oauth_error("invalid_grant", "redirect_uri does not match the authorization request")
            if not secrets.compare_digest(s256(form.get("code_verifier", "")), entry["challenge"]):
                return oauth_error("invalid_grant", "PKCE verification failed")
            return JSONResponse(tokens_for(entry["username"], entry["scope"], entry["auth_time"]),
                                headers={"Cache-Control": "no-store"})
        if grant == "refresh_token":
            refresh = form.get("refresh_token", "")
            entry = refresh_tokens.get(refresh)
            if entry is None or entry["expires"] < clock():
                refresh_tokens.pop(refresh, None)
                return oauth_error("invalid_grant", "refresh token is invalid or expired")
            # Like Cognito: a new access/ID token, the same refresh token.
            return JSONResponse(tokens_for(entry["username"], entry["scope"], entry["auth_time"], refresh=refresh),
                                headers={"Cache-Control": "no-store"})
        return oauth_error("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")

    @app.get(PREFIX + "/logout")
    async def logout(request: Request):
        """Cognito-style: /logout?client_id=...&logout_uri=... (also revokes a
        refresh token passed as ?refresh_token=, a dev convenience)."""
        params = dict(request.query_params)
        refresh_tokens.pop(params.get("refresh_token", ""), None)
        target = params.get("logout_uri", "")
        if params.get("client_id") != cfg.client_id or not redirect_ok(target):
            return HTMLResponse("<h1>Signed out</h1>", status_code=200)
        return RedirectResponse(target, status_code=302)

    app.state.config = cfg
    app.state.codes = codes
    app.state.kid = kid
    return app


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in - Inferno ID (dev)</title>
<style>
:root{--paper:#F5F0E8;--ink:#1B1512;--muted:#6E625A;--line:#DDD3C6;--ember:#E4572E;--card:#FBF8F3}
@media (prefers-color-scheme: dark){:root{--paper:#13100E;--ink:#F1EAE1;--muted:#A3968B;--line:#2E2723;
--card:#1B1714}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--paper);
color:var(--ink);font:15px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
main{width:min(420px,92vw);background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px}
.brand{font:600 13px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.brand i{display:inline-block;width:8px;height:8px;border-radius:2px;background:var(--ember);margin-right:8px}
h1{font:500 26px/1.2 Georgia,serif;margin:10px 0 4px}p{margin:0 0 18px;color:var(--muted)}
label{display:block;font-size:13px;color:var(--muted);margin:12px 0 4px}
input[type=text],input[type=password]{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;
background:var(--paper);color:var(--ink);font:inherit}
input:focus,button:focus-visible{outline:2px solid var(--ember);outline-offset:1px}
.submit{margin-top:18px;width:100%;padding:11px;border:0;border-radius:8px;background:var(--ink);color:var(--paper);
font:600 15px inherit;cursor:pointer}
.users{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:6px}
.user{text-align:left;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:transparent;
color:var(--ink);cursor:pointer;font:inherit}.user span{display:block;font-size:12px;color:var(--muted)}
.user:hover{border-color:var(--ember)}.err{color:var(--ember);font-weight:600}
.note{margin-top:16px;font-size:12px}
</style></head><body><main>
<div class="brand"><i></i>Inferno ID &middot; local dev issuer</div>
<h1>Sign in</h1><p>Pick a test user; the password is filled in for you.</p>
{{error}}
<div class="users">{{users}}</div>
<form method="post" autocomplete="off">{{hidden}}
<label for="username">Username</label><input id="username" name="username" type="text" required>
<label for="password">Password</label><input id="password" name="password" type="password" required>
<button class="submit" type="submit">Continue</button></form>
<p class="note">Local stand-in for the Cognito Hosted UI. Never deployed.</p>
</main><script>
document.querySelectorAll(".user").forEach(function(b){b.addEventListener("click",function(){
document.getElementById("username").value=b.dataset.user;
document.getElementById("password").value="inferno-dev";document.querySelector(".submit").focus();});});
</script></body></html>
"""
