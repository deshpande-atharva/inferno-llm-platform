"""Authentication (Phase 3a): who is calling, decided by the server.

auth_mode=none     the professor's core: user_id comes from the request body
                   (spoofable; see course notes "Spoofable User IDs").
auth_mode=api_key  `Authorization: Bearer <key>`; the gateway looks up the
                   SHA-256 of the key in a KeyStore and takes user_id (and role,
                   tier) from the key record. The body user_id is IGNORED.
auth_mode=jwt      (Phase 5) OIDC access tokens from the chat UI, verified
                   against the issuer's JWKS (app/jwt_auth.py); a bearer value
                   that is not shaped like a JWT is treated as an API key, so
                   Artillery and grader keys keep working.

Only key hashes are stored: a leaked store does not leak usable keys, and the
raw key is shown once by scripts/mint_api_key.py.

KeyStore is an interface (SPEC key_store):
  file      InMemoryKeyStore, loaded from a JSON file (Phase 3a; tests).
  dynamodb  DynamoKeyStore, item PK=KEY#<sha256> SK=KEY in the gateway's
            table (Phase 3c; dynamodb-local locally). Wrapped in
            CachedKeyStore: key_cache_ttl_s in-process cache, so a request
            does not pay a DynamoDB round trip; a revoked key stops working
            within that time. When DynamoDB fails, an expired cached record
            is still served (stale-on-error); a key never seen gets 503
            auth_unavailable. Auth fails CLOSED, never open.
"""

import hashlib
import json
import os
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from app.dynamo import DYNAMO_ERRORS, DynamoTable
from app.jwt_auth import JwksUnavailable, JwtInvalid, JwtVerifier, looks_like_jwt
from app.metrics import Metrics, log
from app.ratelimit import LIMIT_NAMES, TIERS

ROLES = ("user", "admin", "grader")


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApiKeyRecord:
    user_id: str
    role: str = "user"
    tier: str = "free"  # free | pro | admin | grader (rate_limit_tiers)
    # Per-key overrides of the tier's limits, e.g. (("otpm", 800),).
    limits: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Identity:
    user_id: str
    role: str
    authenticated: bool
    tier: str = "free"
    limits: tuple[tuple[str, int], ...] = ()


def parse_limits(raw: object) -> tuple[tuple[str, int], ...]:
    """{"otpm": 800} -> (("otpm", 800),). Unknown names or bad values raise ValueError."""
    if not raw:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("limits must be an object")
    out = []
    for name, value in sorted(raw.items()):
        if name not in LIMIT_NAMES or isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("bad limit {}={!r}".format(name, value))
        out.append((name, value))
    return tuple(out)


def record_from_doc(rec: dict) -> ApiKeyRecord | None:
    """One stored key record (JSON file entry or DynamoDB item) -> ApiKeyRecord.
    None (logged) when it is unusable: bad role, tier or limits, or revoked."""
    user_id = str(rec.get("user_id"))
    if rec.get("revoked"):
        return None
    role = rec.get("role", "user")
    if role not in ROLES:
        log(event="api_key_skipped", reason="unknown role " + str(role), user_id=user_id)
        return None
    tier = str(rec.get("tier", "free"))
    try:
        limits = parse_limits(rec.get("limits"))
    except ValueError as exc:
        log(event="api_key_skipped", reason=str(exc), user_id=user_id)
        return None
    if tier not in TIERS:
        log(event="api_key_skipped", reason="unknown tier " + tier, user_id=user_id)
        return None
    return ApiKeyRecord(user_id=user_id, role=role, tier=tier, limits=limits)


class AuthError(Exception):
    """reason: missing | malformed | invalid | jwt_<why> (jwt_expired, jwt_bad_audience, ...) |
    forbidden (403) | unavailable (503)."""

    def __init__(self, reason: str, status: int = 401):
        super().__init__(reason)
        self.reason = reason
        self.status = status


class KeyStore(ABC):
    @abstractmethod
    async def get(self, key_hash: str) -> ApiKeyRecord | None: ...


class InMemoryKeyStore(KeyStore):
    """Key records in a dict, optionally loaded from a JSON file:

        {"keys": {"<sha256 hex>": {"user_id": "...", "role": "user", "tier": "free"}}}

    The file is re-read when its modification time changes, so a key minted
    with scripts/mint_api_key.py works without restarting the gateway."""

    def __init__(self, records: dict[str, ApiKeyRecord] | None = None, path: str = ""):
        self._records = dict(records or {})
        self._path = path
        self._mtime: float | None = None
        if path:
            self._reload_if_changed()

    @staticmethod
    def parse(doc: dict) -> dict[str, ApiKeyRecord]:
        out = {}
        for key_hash, rec in (doc.get("keys") or {}).items():
            if "user_id" not in rec:
                raise KeyError("user_id")
            record = record_from_doc(rec)
            if record is not None:
                out[key_hash.lower()] = record
        return out

    def _reload_if_changed(self) -> None:
        try:
            mtime = os.stat(self._path).st_mtime
        except FileNotFoundError:
            if self._mtime is not None or not self._records:
                log(event="api_keys_file_missing", path=self._path)
            self._records, self._mtime = {}, None
            return
        if mtime == self._mtime:
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                self._records = self.parse(json.load(f))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(event="api_keys_file_invalid", path=self._path, error=type(exc).__name__)
            self._records = {}
        self._mtime = mtime
        log(event="api_keys_loaded", path=self._path, keys=len(self._records))

    async def get(self, key_hash: str) -> ApiKeyRecord | None:
        if self._path:
            self._reload_if_changed()
        return self._records.get(key_hash.lower())


def key_pk(key_hash: str) -> str:
    return "KEY#" + key_hash.lower()


KEY_SK = "KEY"


class DynamoKeyStore(KeyStore):
    """PK=KEY#<sha256> SK=KEY. Raises DYNAMO_ERRORS when DynamoDB fails."""

    def __init__(self, table: DynamoTable):
        self.table = table

    async def get(self, key_hash: str) -> ApiKeyRecord | None:
        item = await self.table.get(key_pk(key_hash), KEY_SK)
        return record_from_doc(item) if item else None


class KeyStoreUnavailable(Exception):
    """The key store failed and nothing usable is cached: 503, never fail open."""


class CachedKeyStore(KeyStore):
    """In-process TTL cache in front of a remote KeyStore.

    ttl_s: how long a found record is trusted (= worst-case revocation delay).
    negative_ttl_s: how long "no such key" is remembered (min(ttl, 5 s)): a
      flood of random keys costs one DynamoDB read per key per 5 s, and a key
      minted right after a failed try works within 5 s.
    max_entries: bounded (oldest evicted), so random keys cannot grow memory."""

    def __init__(self, inner: KeyStore, ttl_s: float, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.monotonic, max_entries: int = 10000):
        self.inner = inner
        self.ttl_s = ttl_s
        self.negative_ttl_s = min(ttl_s, 5.0)
        self.metrics = metrics
        self.clock = clock
        self.max_entries = max_entries
        self._cache: OrderedDict[str, tuple[ApiKeyRecord | None, float]] = OrderedDict()

    def _count(self, result: str) -> None:
        if self.metrics is not None:
            self.metrics.emit_dims({"Result": result}, KeyStoreLookups=1)

    async def get(self, key_hash: str) -> ApiKeyRecord | None:
        key_hash = key_hash.lower()
        now = self.clock()
        cached = self._cache.get(key_hash)
        if cached is not None:
            record, fetched = cached
            ttl = self.ttl_s if record is not None else self.negative_ttl_s
            if now - fetched < ttl:
                self._count("hit")
                return record
        try:
            record = await self.inner.get(key_hash)
        except DYNAMO_ERRORS as exc:
            log(event="key_store_error", error=type(exc).__name__, stale=bool(cached and cached[0]))
            if cached is not None and cached[0] is not None:
                self._count("stale")
                return cached[0]
            self._count("error")
            raise KeyStoreUnavailable() from exc
        self._count("miss")
        self._cache[key_hash] = (record, now)
        self._cache.move_to_end(key_hash)
        while len(self._cache) > self.max_entries:
            self._cache.popitem(last=False)
        return record


def bearer_token(authorization: str | None) -> str | None:
    """The key from `Authorization: Bearer <key>`; None when absent or empty.
    Raises AuthError("malformed") for any other scheme."""
    if authorization is None or not authorization.strip():
        return None
    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        raise AuthError("malformed")
    token = token.strip()
    return token or None


class Authenticator:
    """mode none | api_key | jwt. jwt routes by the token's shape: a JWT is
    verified against the issuer's JWKS (the browser UI), anything else is an
    API key looked up in the key store (Artillery, graders, scripts). So one
    deployment serves both, and /v1/chat keeps its load-test contract."""

    def __init__(self, mode: str, store: KeyStore, anonymous_tier: str = "free",
                 jwt_verifier: JwtVerifier | None = None, grading_anonymous_tier: str = "",
                 grading_expires: float | None = None, clock: Callable[[], float] = time.time):
        if mode == "jwt" and jwt_verifier is None:
            raise ValueError("auth_mode=jwt needs a JwtVerifier")
        self.mode = mode
        self.store = store
        self.anonymous_tier = anonymous_tier
        self.jwt_verifier = jwt_verifier
        # Conformance F1 fallback: anonymous /v1/chat during the grading window only.
        self.grading_anonymous_tier = grading_anonymous_tier
        self.grading_expires = grading_expires
        self.clock = clock

    def grading_window_open(self) -> bool:
        return (bool(self.grading_anonymous_tier) and self.grading_expires is not None
                and self.clock() < self.grading_expires)

    async def lookup(self, authorization: str | None) -> ApiKeyRecord:
        token = bearer_token(authorization)
        if token is None:
            raise AuthError("missing")
        try:
            record = await self.store.get(hash_key(token))
        except KeyStoreUnavailable as exc:
            raise AuthError("unavailable", status=503) from exc
        if record is None:
            raise AuthError("invalid")
        return record

    async def resolve(self, authorization: str | None) -> Identity:
        """The caller's identity from a JWT (jwt mode) or an API key."""
        if self.mode == "jwt":
            assert self.jwt_verifier is not None
            token = bearer_token(authorization)
            if token is not None and looks_like_jwt(token):
                try:
                    claims = await self.jwt_verifier.verify(token)
                except JwtInvalid as exc:
                    raise AuthError("jwt_" + exc.reason) from exc
                except JwksUnavailable as exc:
                    raise AuthError("unavailable", status=503) from exc
                return Identity(user_id=claims.user_id, role=claims.role, authenticated=True, tier=claims.tier)
        record = await self.lookup(authorization)
        return Identity(user_id=record.user_id, role=record.role, authenticated=True, tier=record.tier,
                        limits=record.limits)

    async def identify(self, authorization: str | None, claimed_user_id: str) -> Identity:
        if self.mode == "none":
            # The body user_id is only a claim here (Break Scenario G).
            return Identity(user_id=claimed_user_id, role="anonymous", authenticated=False,
                            tier=self.anonymous_tier)
        if bearer_token(authorization) is None and self.grading_window_open():
            # SPEC grading_anonymous_tier: a TA whose tool cannot use the grader
            # URL. Only a request with NO credential; a wrong one is still 401.
            # "anon:" keeps these ids apart from real (key / JWT) user ids.
            return Identity(user_id="anon:" + claimed_user_id, role="anonymous", authenticated=False,
                            tier=self.grading_anonymous_tier)
        return await self.resolve(authorization)

    @staticmethod
    def grader(claimed_user_id: str) -> Identity:
        """The grader URL's identity (app/grader_url.py): grader tier and role,
        never admin. The body user_id is kept under a prefix, so the professor's
        per-user tests (Scenario G) still see distinct users."""
        return Identity(user_id="grader:" + claimed_user_id, role="grader", authenticated=True, tier="grader")

    async def require_key(self, authorization: str | None) -> Identity:
        """Conversation endpoints: a credential is required in EVERY auth_mode.
        With auth_mode=none a body user_id would let anyone read anyone's history."""
        return await self.resolve(authorization)

    async def require_admin(self, authorization: str | None) -> Identity:
        """Debug and admin endpoints: role=admin is required in EVERY auth_mode."""
        identity = await self.resolve(authorization)
        if identity.role != "admin":
            raise AuthError("forbidden", status=403)
        return identity
