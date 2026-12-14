"""Tester accounts in the stack's Cognito user pool (self sign-up is off).

One account per person (each TA, the professor, each simulated user): per-user rate
limits key on the account, so testers sharing one account look like ONE user.

  python3 scripts/cognito_users.py create ta-alice ta-bob --out <secrets file>
  python3 scripts/cognito_users.py list
  python3 scripts/cognito_users.py delete ta-alice ta-bob

create: AdminCreateUser with a random temporary password and MessageAction=SUPPRESS
(Cognito sends no email: the password goes to the person out of band). The account is
FORCE_CHANGE_PASSWORD: Cognito makes the person choose a new password at first login.
--group adds a group (tier-pro, tier-trial; none = jwt_default_tier, free).
Temporary passwords go ONLY to --out (created 0600, one "username<TAB>password" line
each), never to stdout or a result file.

The pool id comes from the stack output UserPoolId (--pool-id overrides).
These are AWS CHANGES (create / delete): run them only when approved.
"""

from __future__ import annotations

import argparse
import os
import secrets
import string
import sys
from pathlib import Path
from typing import Any

STACK_NAME = "LlmServingStack"
SYMBOLS = "^$*.[]{}()?-!@#%&,><:;|_~"  # Cognito's accepted special characters


def region() -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"


def temporary_password(length: int = 20) -> str:
    """Meets the pool policy (min 12; upper, lower, digit, symbol: the CDK defaults)."""
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, SYMBOLS]
    chars = [secrets.choice(p) for p in pools]
    alphabet = "".join(pools)
    chars += [secrets.choice(alphabet) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def pool_id_from_stack(cfn: Any, stack: str = STACK_NAME) -> str:
    outputs = {o["OutputKey"]: o["OutputValue"]
               for o in cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])}
    return outputs["UserPoolId"]


def write_secret_lines(path: Path, lines: list[str]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write("".join(line + "\n" for line in lines))
    os.chmod(path, 0o600)


def create(idp: Any, pool_id: str, users: list[str], group: str | None) -> list[tuple[str, str]]:
    made = []
    for user in users:
        password = temporary_password()
        idp.admin_create_user(UserPoolId=pool_id, Username=user, TemporaryPassword=password,
                              MessageAction="SUPPRESS")
        if group:
            idp.admin_add_user_to_group(UserPoolId=pool_id, Username=user, GroupName=group)
        made.append((user, password))
    return made


def delete(idp: Any, pool_id: str, users: list[str]) -> list[str]:
    gone = []
    for user in users:
        idp.admin_delete_user(UserPoolId=pool_id, Username=user)
        gone.append(user)
    return gone


def list_users(idp: Any, pool_id: str) -> list[tuple[str, str]]:
    out = []
    for page in idp.get_paginator("list_users").paginate(UserPoolId=pool_id):
        out += [(u["Username"], u["UserStatus"]) for u in page["Users"]]
    return out


def main(argv: list[str] | None = None, clients: dict[str, Any] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pool-id", default=None, help="default: stack output UserPoolId")
    ap.add_argument("--stack", default=STACK_NAME)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_c = sub.add_parser("create")
    p_c.add_argument("users", nargs="+")
    p_c.add_argument("--group", default=None, help="e.g. tier-pro; omit = free tier")
    p_c.add_argument("--out", required=True, help="secrets file (0600) for the temporary passwords")
    p_d = sub.add_parser("delete")
    p_d.add_argument("users", nargs="+")
    sub.add_parser("list")
    args = ap.parse_args(argv)

    if clients is None:
        import boto3  # noqa: PLC0415

        clients = {n: boto3.client(n, region_name=region()) for n in ("cognito-idp", "cloudformation")}
    idp = clients["cognito-idp"]
    pool_id = args.pool_id or pool_id_from_stack(clients["cloudformation"], args.stack)
    if args.cmd == "create":
        made = create(idp, pool_id, args.users, args.group)
        write_secret_lines(Path(args.out), ["{}\t{}".format(u, p) for u, p in made])
        print("created {} (FORCE_CHANGE_PASSWORD); temporary passwords -> {}".format(
            ", ".join(u for u, _ in made), args.out))
    elif args.cmd == "delete":
        print("deleted {}".format(", ".join(delete(idp, pool_id, args.users))))
    else:
        for user, status in list_users(idp, pool_id):
            print("{:<24} {}".format(user, status))
    return 0


if __name__ == "__main__":
    sys.exit(main())
