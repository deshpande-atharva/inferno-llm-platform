"""Classmate accounts for the live demo: class-01 .. class-25 in the stack's Cognito pool.

  python3 scripts/class_accounts.py create --out ~/inferno-class-accounts.tsv
  python3 scripts/class_accounts.py table  --from ~/inferno-class-accounts.tsv     # slide table
  python3 scripts/class_accounts.py delete

create: AdminCreateUser (MessageAction=SUPPRESS: no email) + AdminSetUserPassword with
Permanent=True, so a classmate signs in once with the password on the slide (no forced
change). Tier free: no group (jwt_default_tier), the smallest per-user limits, so 25
people cannot crowd out each other. The UI on the grading profile offers Smart only, so
classmates never take a fast-pool slot (the TA's Artillery target).
Passwords go ONLY to --out (created 0600, "username<TAB>password" lines), never to stdout.
`table` renders that file as a slide-ready grid (it prints passwords: run it yourself
when making the slide, not into a log). An account that exists already gets a new
permanent password (re-running create is safe).
delete: AdminDeleteUser for every class-NN (missing ones are skipped).

The pool id comes from the stack output UserPoolId (--pool-id overrides).
These are AWS CHANGES (create / delete): run them only when approved.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cognito_users import STACK_NAME, pool_id_from_stack, region, temporary_password  # noqa: E402

PREFIX = "class-"
COUNT = 25
COLUMNS = 3   # slide grid: 25 accounts in 3 columns fit one 16:9 slide at a readable size


def usernames(count: int = COUNT, prefix: str = PREFIX) -> list[str]:
    return ["{}{:02d}".format(prefix, i) for i in range(1, count + 1)]


def create(idp: Any, pool_id: str, users: list[str]) -> list[tuple[str, str]]:
    made = []
    for user in users:
        try:
            idp.admin_create_user(UserPoolId=pool_id, Username=user, TemporaryPassword=temporary_password(),
                                  MessageAction="SUPPRESS")
        except idp.exceptions.UsernameExistsException:
            pass  # re-run: give it a fresh permanent password below
        password = temporary_password()
        idp.admin_set_user_password(UserPoolId=pool_id, Username=user, Password=password, Permanent=True)
        made.append((user, password))
    return made


def delete(idp: Any, pool_id: str, users: list[str]) -> tuple[list[str], list[str]]:
    gone, missing = [], []
    for user in users:
        try:
            idp.admin_delete_user(UserPoolId=pool_id, Username=user)
            gone.append(user)
        except idp.exceptions.UserNotFoundException:
            missing.append(user)
    return gone, missing


def write_secrets(path: Path, rows: list[tuple[str, str]]) -> None:
    """Create (or replace) PATH with mode 0600 from the first byte."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join("{}\t{}\n".format(u, p) for u, p in rows))
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def read_secrets(path: Path) -> list[tuple[str, str]]:
    rows = []
    for line in path.read_text().splitlines():
        if line.strip():
            user, _, password = line.partition("\t")
            rows.append((user, password))
    return rows


def slide_table(rows: list[tuple[str, str]], url: str = "<CloudFront URL>", columns: int = COLUMNS) -> str:
    """Fixed-width grid (paste into a slide with a monospace font). Column-major, like a roster."""
    per_col = -(-len(rows) // columns)
    cols = [rows[i * per_col:(i + 1) * per_col] for i in range(columns)]
    cell_w = max((len(u) + 2 + len(p) for u, p in rows), default=0)
    lines = ["Inferno live demo - sign in at {}".format(url),
             "Pick ONE account, tell us its number. Free tier, Smart model.", ""]
    header = "   ".join("{:<{w}}".format("account  password", w=cell_w) for c in cols if c)
    lines += [header, "-" * len(header)]
    for r in range(per_col):
        cells = ["{:<{w}}".format("{}  {}".format(*c[r]), w=cell_w) for c in cols if r < len(c)]
        lines.append("   ".join(cells).rstrip())
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, clients: dict[str, Any] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pool-id", default=None, help="default: stack output UserPoolId")
    ap.add_argument("--stack", default=STACK_NAME)
    ap.add_argument("--count", type=int, default=COUNT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_c = sub.add_parser("create")
    p_c.add_argument("--out", required=True, type=Path, help="secrets file (0600)")
    sub.add_parser("delete")
    p_t = sub.add_parser("table", help="slide-ready grid from the secrets file (prints passwords)")
    p_t.add_argument("--from", dest="src", required=True, type=Path)
    p_t.add_argument("--url", default="<CloudFront URL>")
    args = ap.parse_args(argv)
    if not 1 <= args.count <= 99:
        ap.error("--count must be 1-99")

    if args.cmd == "table":
        if args.src.stat().st_mode & 0o077:
            print("{} is readable by others: chmod 600 it".format(args.src), file=sys.stderr)
            return 2
        print(slide_table(read_secrets(args.src), args.url), end="")
        return 0

    if clients is None:
        import boto3  # noqa: PLC0415

        clients = {n: boto3.client(n, region_name=region()) for n in ("cognito-idp", "cloudformation")}
    idp = clients["cognito-idp"]
    pool_id = args.pool_id or pool_id_from_stack(clients["cloudformation"], args.stack)
    users = usernames(args.count)
    if args.cmd == "create":
        made = create(idp, pool_id, users)
        write_secrets(args.out, made)
        print("created {} accounts {}..{} (CONFIRMED, free tier); passwords -> {}".format(
            len(made), made[0][0], made[-1][0], args.out))
        print("slide: python3 scripts/class_accounts.py table --from {} --url <CloudFront URL>".format(args.out))
    else:
        gone, missing = delete(idp, pool_id, users)
        print("deleted {} accounts{}".format(len(gone), "; not found: " + ", ".join(missing) if missing else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
