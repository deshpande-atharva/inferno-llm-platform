"""OIDC JWT verification (Phase 5, auth_mode=jwt).

The browser UI signs in with OIDC (authorization code + PKCE): Cognito Hosted
UI on AWS, the dev issuer (services/dev_issuer) locally. It then sends the
ACCESS token as `Authorization: Bearer <jwt>`. The gateway verifies it against
the issuer's public keys (JWKS) and takes the identity from its claims:

  user_id  sub
  role     admin when "admin" is in the groups claim (cognito:groups), else user
  tier     admin for admins; else the first "tier-<name>" group naming a known
           tier (tier-pro, tier-trial); else jwt_default_tier

Checks: alg RS256 only (no "none", no HS256 signed with the public key), a kid
that is in the JWKS, signature, iss, exp / nbf / iat with jwt_leeway_s, sub,
token_use=access when present (Cognito ID tokens are refused: they are for the
client, not for APIs), and the audience: aud (ID-token style) or client_id
(Cognito access tokens carry no aud) must equal jwt_audience when it is set.

JwksCache: the key set is fetched once and trusted for jwt_jwks_cache_s. A
token signed with an unknown kid triggers a refetch (key rotation, or the dev
issuer restarted with a new key), at most once per REFETCH_MIN_S so a flood
of forged kids costs one fetch, not one per request. If a fetch fails the old
keys keep working (stale-on-error); with no keys at all auth fails CLOSED
(503 auth_unavailable), like the API key store.
"""

import asyncio
import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from app.metrics import Metrics, log

ALGORITHMS = ["RS256"]
REFETCH_MIN_S = 30.0  # unknown kid: refetch the JWKS at most this often
NO_KEYS_RETRY_S = 5.0  # no keys at all (issuer down at startup): retry this often
JWKS_TIMEOUT_S = 3.0  # one JWKS fetch (fail fast; old keys keep working)


class JwtInvalid(Exception):
    """The token is not acceptable. reason is logged, never sent with details."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class JwksUnavailable(Exception):
    """No usable key set: the issuer's JWKS cannot be fetched and nothing is cached."""


def looks_like_jwt(token: str) -> bool:
    """Three dot-separated base64url parts whose first part is a JSON header
    with "alg". API keys (secrets.token_urlsafe) never contain dots."""
    parts = token.split(".")
    if len(parts) != 3 or not all(parts[:2]):
        return False
    try:
        header = json.loads(base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(header, dict) and "alg" in header


class JwksCache:
    def __init__(self, url: str, ttl_s: float, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.monotonic, http: httpx.AsyncClient | None = None):
        self.url = url
        self.ttl_s = ttl_s
        self.metrics = metrics
        self.clock = clock
        self._http = http
        self._keys: dict[str, object] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self._lock = asyncio.Lock()

    def _count(self, result: str) -> None:
        if self.metrics is not None:
            self.metrics.emit_dims({"Result": result}, JwksFetches=1)

    async def _fetch(self) -> None:
        self._last_attempt = self.clock()
        http = self._http or httpx.AsyncClient()
        try:
            resp = await http.get(self.url, timeout=JWKS_TIMEOUT_S)
            resp.raise_for_status()
            keys: dict[str, object] = {}
            for jwk in resp.json().get("keys", []):
                if jwk.get("kty") != "RSA" or not jwk.get("kid") or jwk.get("use", "sig") != "sig":
                    continue
                keys[jwk["kid"]] = RSAAlgorithm.from_jwk(json.dumps(jwk))
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self._count("error")
            log(event="jwks_fetch_failed", url=self.url, error=type(exc).__name__, cached_keys=len(self._keys))
            return
        finally:
            if self._http is None:
                await http.aclose()
        self._keys = keys
        self._fetched_at = self.clock()
        self._count("ok")
        log(event="jwks_fetched", url=self.url, keys=len(keys))

    def _should_fetch(self, kid: str) -> bool:
        now = self.clock()
        stale = self._fetched_at is None or now - self._fetched_at >= self.ttl_s
        if not stale and kid in self._keys:
            return False
        # Rate-limit attempts: REFETCH_MIN_S while we hold keys (unknown kids
        # cannot force a fetch per request); NO_KEYS_RETRY_S when we hold none,
        # so the gateway recovers quickly once the issuer is reachable.
        gap = REFETCH_MIN_S if self._keys else NO_KEYS_RETRY_S
        return self._last_attempt is None or now - self._last_attempt >= gap

    async def get(self, kid: str) -> object:
        """The public key for kid. Raises JwtInvalid (unknown kid) or
        JwksUnavailable (nothing usable)."""
        if self._should_fetch(kid):
            async with self._lock:
                # Re-checked under the lock: another request may have just fetched.
                if self._should_fetch(kid):
                    await self._fetch()
        if not self._keys:
            raise JwksUnavailable()
        key = self._keys.get(kid)
        if key is None:
            raise JwtInvalid("unknown_kid")
        return key


@dataclass(frozen=True)
class JwtClaims:
    user_id: str
    role: str
    tier: str


class JwtVerifier:
    def __init__(self, jwks: JwksCache, issuer: str, audience: str, leeway_s: float,
                 groups_claim: str, default_tier: str, tiers: tuple[str, ...]):
        self.jwks = jwks
        self.issuer = issuer
        self.audience = audience
        self.leeway_s = leeway_s
        self.groups_claim = groups_claim
        self.default_tier = default_tier
        self.tiers = tiers

    async def verify(self, token: str) -> JwtClaims:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise JwtInvalid("malformed") from exc
        if header.get("alg") not in ALGORITHMS:
            raise JwtInvalid("bad_alg")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise JwtInvalid("no_kid")
        key = await self.jwks.get(kid)
        try:
            claims = jwt.decode(
                token, key, algorithms=ALGORITHMS, issuer=self.issuer, leeway=self.leeway_s,
                options={"require": ["exp", "iat", "iss", "sub"], "verify_aud": False},
            )
        except jwt.ExpiredSignatureError as exc:
            raise JwtInvalid("expired") from exc
        except jwt.InvalidIssuerError as exc:
            raise JwtInvalid("bad_issuer") from exc
        except jwt.PyJWTError as exc:
            raise JwtInvalid("bad_token") from exc
        if claims.get("token_use", "access") != "access":
            raise JwtInvalid("not_access_token")
        if self.audience:
            aud = claims.get("aud")
            auds = aud if isinstance(aud, list) else [aud] if aud else []
            if self.audience not in auds and claims.get("client_id") != self.audience:
                raise JwtInvalid("bad_audience")
        return self.identity(claims)

    def identity(self, claims: dict) -> JwtClaims:
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise JwtInvalid("bad_sub")
        groups = claims.get(self.groups_claim) or []
        if isinstance(groups, str):
            groups = groups.split()
        groups = [g for g in groups if isinstance(g, str)]
        if "admin" in groups:
            return JwtClaims(user_id=sub, role="admin", tier="admin" if "admin" in self.tiers else self.default_tier)
        tier = next((g[5:] for g in groups if g.startswith("tier-") and g[5:] in self.tiers), self.default_tier)
        return JwtClaims(user_id=sub, role="user", tier=tier)
