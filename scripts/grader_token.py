"""Mint or rotate the grader URL token (conformance F1).

  python3 scripts/grader_token.py new --expires 2026-12-20T23:59:00Z
  python3 scripts/grader_token.py show
  python3 scripts/grader_token.py off

`new` creates a random token, prints it ONCE, and writes only its sha256 and
the expiry to cdk/cdk.context.json (git-ignored). CDK reads that file on every
deploy from this machine, so the professor's break_scenarios.py deploys (which
pass only their scenario's -c values) keep the grader URL. Running `new` again
rotates: the next deploy refuses the old token.

The TAs get (out of band, never in git or a ticket):
  export ALB_DNS=<alb-dns>/g/<token>

--local prints the two values as env lines (GRADER_URL_SHA256=...,
GRADER_URL_EXPIRES=...) for the local stack instead of writing the file.
"""

import argparse
import hashlib
import json
import os
import secrets
import sys
from datetime import UTC, datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CONTEXT_FILE = os.path.join(ROOT, "cdk", "cdk.context.json")
KEYS = ("grader_url_sha256", "grader_url_expires")
TOKEN_BYTES = 24  # 192 bits: not guessable, short enough for a URL


def parse_expires(value: str, now: datetime | None = None) -> str:
    """ISO-8601 with an offset, in the future -> normalized ...Z string."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("--expires must be ISO-8601, e.g. 2026-12-20T23:59:00Z") from exc
    if parsed.tzinfo is None:
        raise ValueError("--expires needs a UTC offset, e.g. 2026-12-20T23:59:00Z")
    parsed = parsed.astimezone(UTC)
    if parsed <= (now or datetime.now(UTC)):
        raise ValueError("--expires is in the past")
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def sha256_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def read_context(path: str = CONTEXT_FILE) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_context(doc: dict, path: str = CONTEXT_FILE) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--context-file", default=CONTEXT_FILE, help=argparse.SUPPRESS)  # tests
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_new = sub.add_parser("new", help="mint (or rotate) the token")
    p_new.add_argument("--expires", required=True, help="ISO-8601 UTC, end of the grading window")
    p_new.add_argument("--local", action="store_true", help="print env lines for the local stack instead")
    sub.add_parser("show", help="the stored hash prefix and expiry (never the token)")
    sub.add_parser("off", help="remove the grader URL from cdk.context.json")
    args = ap.parse_args(argv)

    if args.cmd == "new":
        try:
            expires = parse_expires(args.expires)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        token = new_token()
        digest = sha256_hex(token)
        if args.local:
            print("GRADER_URL_SHA256={}".format(digest))
            print("GRADER_URL_EXPIRES={}".format(expires))
        else:
            doc = read_context(args.context_file)
            doc.update({"grader_url_sha256": digest, "grader_url_expires": expires})
            write_context(doc, args.context_file)
            print("wrote grader_url_sha256 and grader_url_expires to {}".format(args.context_file),
                  file=sys.stderr)
            print("deploy (cdk deploy) for it to take effect; the previous token stops working then",
                  file=sys.stderr)
        print("token (shown once; give it to the TAs out of band): {}".format(token), file=sys.stderr)
        print("TA setup: export ALB_DNS=<alb-dns>/g/{}".format(token), file=sys.stderr)
        return 0
    doc = read_context(args.context_file)
    if args.cmd == "show":
        digest = doc.get("grader_url_sha256", "")
        print("grader URL: {}".format("on, sha256 {}...".format(digest[:12]) if digest else "off"))
        print("expires:    {}".format(doc.get("grader_url_expires") or "-"))
        return 0
    for key in KEYS:
        doc.pop(key, None)
    write_context(doc, args.context_file)
    print("grader URL removed from {} (deploy to apply)".format(args.context_file))
    return 0


if __name__ == "__main__":
    sys.exit(main())
