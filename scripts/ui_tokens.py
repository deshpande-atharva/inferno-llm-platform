"""Access tokens for signed-in test accounts (the acceptance test's --api ui users).

The chat UI sends `Authorization: Bearer <access token>`. This gets the same tokens
without a browser, one per account, into a 0600 file (one token per line, in order):

  dev      the local dev issuer (make up): the UI's authorization-code + PKCE flow
           python3 scripts/ui_tokens.py dev --users alice,bob,demo,admin --out <file>
  cognito  the stack's Cognito pool (AWS): SRP login (the app client allows only SRP
           and the Hosted UI code flow, no plain password auth). An account still on
           its temporary password (FORCE_CHANGE_PASSWORD) gets the forced first-login
           change: a new random password, appended to --passwords as user<TAB>password.
           python3 scripts/ui_tokens.py cognito --accounts <cognito_users.py --out file> \\
               --passwords <file> --out <file>
           Needs pycognito (scripts/requirements.txt; install with uv pip, into .venv).
           The forced change is an AWS change (it sets the password): run it only when approved.

Tokens and passwords never go to stdout or result files.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import secrets
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

STACK_NAME = "LlmServingStack"
DEV_PASSWORD = "inferno-dev"  # services/dev_issuer/users.json (local only)


def write_private(path: Path, lines: list[str], append: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a" if append else "w") as f:
        f.write("".join(line + "\n" for line in lines))
    os.chmod(path, 0o600)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def dev_token(client: httpx.Client, base: str, username: str, password: str, client_id: str,
              redirect_uri: str) -> str:
    """The UI's login against the dev issuer: POST /idp/authorize (the login form), then /idp/token."""
    verifier, challenge = pkce_pair()
    form = {"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": "openid email profile", "state": secrets.token_urlsafe(8), "code_challenge": challenge,
            "code_challenge_method": "S256", "username": username, "password": password}
    r = client.post(base + "/idp/authorize", data=form, follow_redirects=False)
    if r.status_code != 302:
        raise RuntimeError("login {} -> {}".format(username, r.status_code))
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    t = client.post(base + "/idp/token", data={"grant_type": "authorization_code", "code": code,
                                                "client_id": client_id, "redirect_uri": redirect_uri,
                                                "code_verifier": verifier})
    t.raise_for_status()
    return t.json()["access_token"]


def cognito_token(srp_factory: Any, idp: Any, pool_id: str, client_id: str, username: str, password: str
                  ) -> tuple[str, str | None]:
    """(access token, the new password when Cognito forced a first-login change, else None)."""
    srp = srp_factory(username=username, password=password, pool_id=pool_id, client_id=client_id, client=idp)
    try:
        result = srp.authenticate_user()
        new_password = None
    except Exception as exc:  # pycognito raises ForceChangePasswordException on NEW_PASSWORD_REQUIRED
        if type(exc).__name__ != "ForceChangePasswordException":
            raise
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from cognito_users import temporary_password  # noqa: PLC0415

        new_password = temporary_password()
        result = srp.set_new_password_challenge(new_password)
    return result["AuthenticationResult"]["AccessToken"], new_password


def read_accounts(path: Path) -> list[tuple[str, str]]:
    """user<TAB>password lines; a later line for the same user wins (the newest password)."""
    accounts: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "\t" in line:
            user, password = line.split("\t", 1)
            accounts[user] = password
    return list(accounts.items())


def stack_outputs(cfn: Any, stack: str) -> dict[str, str]:
    return {o["OutputKey"]: o["OutputValue"]
            for o in cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])}


def main(argv: list[str] | None = None, clients: dict[str, Any] | None = None, srp_factory: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_dev = sub.add_parser("dev")
    p_dev.add_argument("--url", default="http://127.0.0.1:8080")
    p_dev.add_argument("--users", required=True, help="comma-separated dev issuer users")
    p_dev.add_argument("--client-id", default="inferno-web")
    p_dev.add_argument("--redirect-uri", default="http://127.0.0.1:8080/callback/")
    p_dev.add_argument("--out", required=True)
    p_cog = sub.add_parser("cognito")
    p_cog.add_argument("--accounts", required=True, help="user<TAB>password file (cognito_users.py create --out)")
    p_cog.add_argument("--passwords", required=True, help="where forced new passwords are appended (0600)")
    p_cog.add_argument("--stack", default=STACK_NAME)
    p_cog.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    tokens: list[str] = []
    if args.cmd == "dev":
        with httpx.Client(timeout=30.0) as client:
            for user in [u for u in args.users.split(",") if u]:
                tokens.append(dev_token(client, args.url.rstrip("/"), user, DEV_PASSWORD, args.client_id,
                                        args.redirect_uri))
    else:
        if clients is None:
            import boto3  # noqa: PLC0415

            region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
            clients = {n: boto3.client(n, region_name=region) for n in ("cognito-idp", "cloudformation")}
        if srp_factory is None:
            try:
                from pycognito.aws_srp import AWSSRP as srp_factory  # noqa: PLC0415, N813
            except ImportError:
                print("cognito needs pycognito: uv pip install -r scripts/requirements.txt", file=sys.stderr)
                return 2
        out = stack_outputs(clients["cloudformation"], args.stack)
        changed = []
        for user, password in read_accounts(Path(args.accounts)):
            token, new_password = cognito_token(srp_factory, clients["cognito-idp"], out["UserPoolId"],
                                                out["WebClientId"], user, password)
            tokens.append(token)
            if new_password:
                write_private(Path(args.passwords), ["{}\t{}".format(user, new_password)], append=True)
                changed.append(user)
        if changed:
            print("forced first-login password change done for {} (new passwords -> {})".format(
                ", ".join(changed), args.passwords))
    write_private(Path(args.out), tokens)
    print("{} access tokens -> {}".format(len(tokens), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
