"""Authentication (Phase 3a): who is calling, decided by the server.

auth_mode=none     the professor's core: user_id comes from the request body
                   (spoofable; see course notes "Spoofable User IDs").
auth_mode=api_key  `Authorization: Bearer <key>`; the gateway looks up the
                   SHA-256 of the key in a KeyStore and takes user_id (and role,
                   tier) from the key record. The body user_id is IGNORED.
                   jwt mode arrives with the chat UI in Phase 5.

Only key hashes are stored: a leaked store does not leak usable keys, and the
raw key is shown once by scripts/mint_api_key.py.

KeyStore is an interface: InMemoryKeyStore (loaded from a JSON file) now,
DynamoDB (PK=KEY#<sha256>) in Phase 3c.
"""

import hashlib
import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.metrics import log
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


class AuthError(Exception):
    """reason: missing | malformed | invalid | forbidden."""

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
            role = rec.get("role", "user")
            if role not in ROLES:
                continue
            tier = str(rec.get("tier", "free"))
            try:
                limits = parse_limits(rec.get("limits"))
            except ValueError as exc:
                log(event="api_key_skipped", reason=str(exc), user_id=str(rec.get("user_id")))
                continue
            if tier not in TIERS:
                log(event="api_key_skipped", reason="unknown tier " + tier, user_id=str(rec.get("user_id")))
                continue
            out[key_hash.lower()] = ApiKeyRecord(
                user_id=str(rec["user_id"]), role=role, tier=tier, limits=limits
            )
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
    def __init__(self, mode: str, store: KeyStore, anonymous_tier: str = "free"):
        self.mode = mode
        self.store = store
        self.anonymous_tier = anonymous_tier

    async def lookup(self, authorization: str | None) -> ApiKeyRecord:
        token = bearer_token(authorization)
        if token is None:
            raise AuthError("missing")
        record = await self.store.get(hash_key(token))
        if record is None:
            raise AuthError("invalid")
        return record

    async def identify(self, authorization: str | None, claimed_user_id: str) -> Identity:
        if self.mode == "none":
            # The body user_id is only a claim here (Break Scenario G).
            return Identity(user_id=claimed_user_id, role="anonymous", authenticated=False,
                            tier=self.anonymous_tier)
        record = await self.lookup(authorization)
        return Identity(user_id=record.user_id, role=record.role, authenticated=True, tier=record.tier,
                        limits=record.limits)

    async def require_admin(self, authorization: str | None) -> Identity:
        """Debug endpoints: an admin key is required in EVERY auth_mode."""
        record = await self.lookup(authorization)
        if record.role != "admin":
            raise AuthError("forbidden", status=403)
        return Identity(user_id=record.user_id, role=record.role, authenticated=True, tier=record.tier)
