"""Mint an Inferno API key: prints the raw key ONCE, stores only its SHA-256.

Two stores, matching the gateway's SPEC key_store:

  --store dynamodb (default)  item PK=KEY#<sha256> SK=KEY in the gateway's table.
                              Default endpoint: the local dynamodb-local
                              (http://127.0.0.1:8002, table "inferno"). A new key
                              works within 5 s (the gateway's negative cache).
                              --aws writes to the REAL table (Phase 9 only).
  --store file                local/keys/api_keys.json (key_store=file, Phase 3a).

  python3 scripts/mint_api_key.py --user atharva
  python3 scripts/mint_api_key.py --user ops --role admin
  python3 scripts/mint_api_key.py --user ta-grader --role grader --tier grader
  python3 scripts/mint_api_key.py --user bob --tier free --limit otpm=800 --limit rpm=20
  python3 scripts/mint_api_key.py --import-file local/keys/api_keys.json
        (copies Phase 3a keys into DynamoDB: the raw keys you exported keep working)

Grading day (ONE grader-tier key in the deployed table; the key never reaches stdout, a log
or the repo, only the 0600 file):
  python3 scripts/mint_api_key.py --aws --table-from-stack --user ta-grader --role grader \
      --tier grader --save-to ~/inferno-grader-key.txt
  export API_KEY=$(cat ~/inferno-grader-key.txt)   # the TA's Artillery sends Authorization: Bearer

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
DEFAULT_ENDPOINT = "http://127.0.0.1:8002"  # dynamodb-local's host port (docker-compose.yml)
DEFAULT_TABLE = "inferno"
ROLES = ("user", "admin", "grader")
# Must match services/gateway/app/ratelimit.py TIERS and LIMIT_NAMES.
TIERS = ("free", "pro", "admin", "grader", "trial")
LIMIT_NAMES = ("rpm", "itpm", "otpm", "concurrency")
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


def parse_limit(text: str) -> tuple[str, int]:
    """'otpm=800' -> ('otpm', 800): a per-key override of the tier's limit."""
    name, sep, value = text.partition("=")
    if not sep or name not in LIMIT_NAMES or not value.isdigit() or int(value) < 1:
        raise ValueError("--limit must be NAME=N with NAME in {} and N >= 1, got {!r}".format(LIMIT_NAMES, text))
    return name, int(value)


def new_record(user_id: str, role: str, tier: str, limits: dict[str, int] | None = None) -> dict:
    if role not in ROLES:
        raise ValueError("role must be one of {}".format(ROLES))
    if tier not in TIERS:
        raise ValueError("tier must be one of {}".format(TIERS))
    record: dict = {
        "user_id": user_id,
        "role": role,
        "tier": tier,
        "created_at": int(time.time()),
    }
    if limits:
        record["limits"] = dict(limits)
    return record


def mint(path: Path, user_id: str, role: str, tier: str, limits: dict[str, int] | None = None) -> str:
    record = new_record(user_id, role, tier, limits)
    raw = new_key()
    doc = load(path)
    doc["keys"][hash_key(raw)] = record
    save(path, doc)
    return raw


# ---------------------------------------------------------------- DynamoDB
def dynamo_client(endpoint: str, region: str):
    """endpoint "" = the real AWS endpoint (credentials from the environment).
    A local endpoint gets dummy credentials when none are set."""
    import boto3

    kwargs: dict = {"region_name": region}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
        if not os.environ.get("AWS_ACCESS_KEY_ID"):
            kwargs.update(aws_access_key_id="local", aws_secret_access_key="local")
    return boto3.client("dynamodb", **kwargs)


def put_record(client, table: str, key_hash: str, record: dict) -> None:
    """Must match services/gateway/app/auth.py key_pk / KEY_SK."""
    from boto3.dynamodb.types import TypeSerializer

    ser = TypeSerializer()
    item = {"PK": "KEY#" + key_hash.lower(), "SK": "KEY", **record}
    client.put_item(TableName=table, Item={k: ser.serialize(v) for k, v in item.items()})


def mint_dynamo(client, table: str, user_id: str, role: str, tier: str,
                limits: dict[str, int] | None = None) -> str:
    record = new_record(user_id, role, tier, limits)
    raw = new_key()
    put_record(client, table, hash_key(raw), record)
    return raw


def import_file(client, table: str, path: Path) -> int:
    """Copy every record of a Phase 3a key file into DynamoDB (overwrites)."""
    doc = load(path)
    for key_hash, record in doc["keys"].items():
        put_record(client, table, key_hash, record)
    return len(doc["keys"])


def save_secret(path: Path, raw: str) -> None:
    """Create PATH with mode 0600 (never wider, even briefly) and write the key."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(raw + "\n")


def table_from_stack(stack: str, region: str) -> str:
    import boto3  # noqa: PLC0415

    outputs = boto3.client("cloudformation", region_name=region).describe_stacks(StackName=stack)["Stacks"][0]
    found = {o["OutputKey"]: o["OutputValue"] for o in outputs.get("Outputs", [])}
    if "TableName" not in found:
        raise SystemExit("stack {} has no TableName output".format(stack))
    return found["TableName"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--user", help="user_id the gateway will use for this key")
    ap.add_argument("--role", default="user", choices=ROLES)
    ap.add_argument("--tier", default="free", choices=TIERS, help="rate-limit tier (SPEC rate_limit_tiers)")
    ap.add_argument("--limit", action="append", default=[], metavar="NAME=N",
                    help="override one of the tier's limits for this key ({}); repeatable".format(
                        ", ".join(LIMIT_NAMES)))
    ap.add_argument("--store", default="dynamodb", choices=("dynamodb", "file"))
    ap.add_argument("--file", type=Path, default=DEFAULT_FILE,
                    help="--store file: key store file (default: %(default)s)")
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="DynamoDB endpoint (default: %(default)s)")
    ap.add_argument("--aws", action="store_true",
                    help="write to the REAL AWS table (ignores --endpoint). Phase 9 only")
    ap.add_argument("--table", default=DEFAULT_TABLE, help="DynamoDB table (default: %(default)s)")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--table-from-stack", nargs="?", const="LlmServingStack", metavar="STACK",
                    help="with --aws: the table name from the stack output TableName (read-only)")
    ap.add_argument("--save-to", type=Path, metavar="PATH",
                    help="write the raw key to PATH (mode 0600) and print it NOWHERE")
    ap.add_argument("--import-file", type=Path, metavar="PATH",
                    help="copy every key in a Phase 3a JSON key file into DynamoDB, then exit")
    args = ap.parse_args(argv)
    try:
        limits = dict(parse_limit(x) for x in args.limit)
    except ValueError as exc:
        ap.error(str(exc))
    if args.import_file is None and not args.user:
        ap.error("--user is required (or --import-file)")
    if args.table_from_stack and not args.aws:
        ap.error("--table-from-stack needs --aws")
    if args.save_to is not None and args.save_to.exists():
        ap.error("--save-to {} exists: refusing to overwrite a key file".format(args.save_to))

    if args.store == "file":
        if args.import_file is not None:
            ap.error("--import-file needs --store dynamodb")
        raw = mint(args.file, args.user, args.role, args.tier, limits)
        where = str(args.file)
    else:
        endpoint = "" if args.aws else args.endpoint
        if args.table_from_stack:
            args.table = table_from_stack(args.table_from_stack, args.region)
        client = dynamo_client(endpoint, args.region)
        where = "DynamoDB table {} at {}".format(args.table, endpoint or "AWS " + args.region)
        if args.import_file is not None:
            n = import_file(client, args.table, args.import_file)
            print("imported {} key(s) from {} into {}".format(n, args.import_file, where), file=sys.stderr)
            return 0
        raw = mint_dynamo(client, args.table, args.user, args.role, args.tier, limits)
    if args.save_to is not None:
        save_secret(args.save_to, raw)
        print("API key for user_id={} role={} tier={} saved to {} (mode 0600; sha256 {}... stored in {})".format(
            args.user, args.role, args.tier, args.save_to, hash_key(raw)[:12], where), file=sys.stderr)
        return 0
    print("API key for user_id={} role={} tier={} (shown once, only its SHA-256 is stored in {}):".format(
        args.user, args.role, args.tier, where), file=sys.stderr)
    print(raw)
    print("export API_KEY={}".format(raw), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
