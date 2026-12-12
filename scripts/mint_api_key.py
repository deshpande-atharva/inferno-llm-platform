"""Mint an Inferno API key: prints the raw key ONCE, stores only its SHA-256.

The gateway (auth_mode=api_key) reads the key records from API_KEYS_FILE and
re-reads the file when it changes, so a new key works without a restart.
Locally that is local/keys/api_keys.json (git-ignored), mounted read-only into
the gateway container at /keys/api_keys.json. Phase 3c moves the records to
DynamoDB (PK=KEY#<sha256>).

  python3 scripts/mint_api_key.py --user atharva
  python3 scripts/mint_api_key.py --user ops --role admin
  python3 scripts/mint_api_key.py --user ta-grader --role grader --tier grader

Then: export API_KEY=<the printed key>   (load tests and scripts send it as
Authorization: Bearer $API_KEY).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FILE = REPO_ROOT / "local" / "keys" / "api_keys.json"
ROLES = ("user", "admin", "grader")
KEY_PREFIX = "inf_"


def hash_key(raw_key: str) -> str:
    """Must match services/gateway/app/auth.py hash_key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def load(path: Path) -> dict:
    if not path.exists():
        return {"keys": {}}
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    doc.setdefault("keys", {})
    return doc


def save(path: Path, doc: dict) -> None:
    """Atomic replace, so the gateway never reads a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".api_keys.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o644)  # readable by the gateway container user
    os.replace(tmp, path)


def mint(path: Path, user_id: str, role: str, tier: str) -> str:
    if role not in ROLES:
        raise ValueError("role must be one of {}".format(ROLES))
    raw = new_key()
    doc = load(path)
    doc["keys"][hash_key(raw)] = {
        "user_id": user_id,
        "role": role,
        "tier": tier,
        "created_at": int(time.time()),
    }
    save(path, doc)
    return raw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--user", required=True, help="user_id the gateway will use for this key")
    ap.add_argument("--role", default="user", choices=ROLES)
    ap.add_argument("--tier", default="free", help="rate-limit tier (used from Phase 3b)")
    ap.add_argument("--file", type=Path, default=DEFAULT_FILE, help="key store file (default: %(default)s)")
    args = ap.parse_args(argv)
    raw = mint(args.file, args.user, args.role, args.tier)
    print("API key for user_id={} role={} tier={} (shown once, only its SHA-256 is stored in {}):".format(
        args.user, args.role, args.tier, args.file), file=sys.stderr)
    print(raw)
    print("export API_KEY={}".format(raw), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
