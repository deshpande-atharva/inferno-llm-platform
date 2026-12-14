"""UI tokens: the dev issuer PKCE flow (mock) and the Cognito forced first-login change (stub SRP)."""

import os
import stat

import httpx
from _load import load

ut = load("ui_tokens")


def test_dev_login_is_the_uis_pkce_code_flow():
    seen = {}

    def handler(req):
        form = dict(httpx.QueryParams(req.content.decode()))
        if req.url.path == "/idp/authorize":
            seen["authorize"] = form
            return httpx.Response(302, headers={"location": form["redirect_uri"] + "?code=c1&state=s"})
        seen["token"] = form
        return httpx.Response(200, json={"access_token": "at-" + seen["authorize"]["username"]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        token = ut.dev_token(client, "http://h", "alice", "pw", "inferno-web", "http://h/callback/")
    assert token == "at-alice"
    assert seen["authorize"]["code_challenge_method"] == "S256" and seen["token"]["code"] == "c1"
    verifier = seen["token"]["code_verifier"]
    assert ut.pkce_pair.__name__ and len(verifier) >= 43


class ForceChangePasswordException(Exception):
    pass


class Srp:
    """pycognito AWSSRP stand-in: first login of a FORCE_CHANGE_PASSWORD account raises."""

    changed: dict = {}

    def __init__(self, username, password, pool_id, client_id, client):
        self.username, self.password = username, password

    def authenticate_user(self):
        if self.password.startswith("temp"):
            raise ForceChangePasswordException()
        return {"AuthenticationResult": {"AccessToken": "at-" + self.username}}

    def set_new_password_challenge(self, new_password):
        Srp.changed[self.username] = new_password
        return {"AuthenticationResult": {"AccessToken": "at-" + self.username}}


class Cfn:
    def describe_stacks(self, StackName):
        return {"Stacks": [{"Outputs": [{"OutputKey": "UserPoolId", "OutputValue": "p"},
                                        {"OutputKey": "WebClientId", "OutputValue": "c"}]}]}


def test_cognito_forced_first_login_change_then_tokens(tmp_path, capsys):
    accounts = tmp_path / "accounts"
    accounts.write_text("accept-1\ttemp-A1!xxxxxxxx\naccept-2\tnew-already-set\n")
    out, pw = tmp_path / "tokens", tmp_path / "passwords"
    rc = ut.main(["cognito", "--accounts", str(accounts), "--passwords", str(pw), "--out", str(out)],
                 clients={"cognito-idp": None, "cloudformation": Cfn()}, srp_factory=Srp)
    assert rc == 0
    assert out.read_text().splitlines() == ["at-accept-1", "at-accept-2"]
    assert pw.read_text() == "accept-1\t{}\n".format(Srp.changed["accept-1"])  # only the forced one
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600 and stat.S_IMODE(os.stat(pw).st_mode) == 0o600
    printed = capsys.readouterr().out
    assert "at-accept" not in printed and Srp.changed["accept-1"] not in printed


def test_read_accounts_takes_the_newest_password():
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d) / "a"
        p.write_text("u1\told\nu2\tx\nu1\tnew\n")
        assert ut.read_accounts(p) == [("u1", "new"), ("u2", "x")]
