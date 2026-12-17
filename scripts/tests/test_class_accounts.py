"""Classmate accounts: a stub Cognito client, no AWS."""

import os
import stat

import pytest
from _load import load

ca = load("class_accounts")


class Exists(Exception):
    pass


class Missing(Exception):
    pass


class Idp:
    class exceptions:
        UsernameExistsException = Exists
        UserNotFoundException = Missing

    def __init__(self):
        self.users, self.passwords, self.calls = {}, {}, []

    def admin_create_user(self, UserPoolId, Username, TemporaryPassword, MessageAction):
        self.calls.append(("create", Username, MessageAction))
        if Username in self.users:
            raise Exists(Username)
        self.users[Username] = "FORCE_CHANGE_PASSWORD"

    def admin_set_user_password(self, UserPoolId, Username, Password, Permanent):
        assert Permanent is True and len(Password) >= 12
        self.users[Username] = "CONFIRMED"
        self.passwords[Username] = Password

    def admin_add_user_to_group(self, **kw):
        raise AssertionError("class accounts are free tier: no group")

    def admin_delete_user(self, UserPoolId, Username):
        if Username not in self.users:
            raise Missing(Username)
        del self.users[Username]


@pytest.fixture
def clients():
    return {"cognito-idp": Idp(), "cloudformation": None}


def test_usernames():
    names = ca.usernames()
    assert names[0] == "class-01" and names[-1] == "class-25" and len(names) == 25


def test_create_permanent_free_passwords_only_in_the_0600_file(clients, tmp_path, capsys):
    out = tmp_path / "class.tsv"
    assert ca.main(["--pool-id", "p", "create", "--out", str(out)], clients) == 0
    idp = clients["cognito-idp"]
    rows = ca.read_secrets(out)
    assert [u for u, _ in rows] == ca.usernames()
    assert set(idp.users.values()) == {"CONFIRMED"}  # no forced change at first sign-in
    assert all(idp.passwords[u] == p for u, p in rows)
    assert all(c[2] == "SUPPRESS" for c in idp.calls)
    printed = capsys.readouterr().out
    assert not any(p in printed for _, p in rows)
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    # re-run: existing accounts get new permanent passwords, the file is replaced
    assert ca.main(["--pool-id", "p", "create", "--out", str(out)], clients) == 0
    again = ca.read_secrets(out)
    assert len(again) == 25 and again != rows and all(idp.passwords[u] == p for u, p in again)


def test_delete_skips_missing(clients, capsys):
    idp = clients["cognito-idp"]
    idp.users = {"class-01": "CONFIRMED", "class-02": "CONFIRMED", "ta-alice": "CONFIRMED"}
    assert ca.main(["--pool-id", "p", "delete"], clients) == 0
    assert idp.users == {"ta-alice": "CONFIRMED"}  # only class-NN accounts
    assert "deleted 2 accounts; not found: class-03" in capsys.readouterr().out


def test_slide_table(tmp_path, capsys):
    rows = [(u, "Pw{:02d}-xxxxxxxxxxxxxxx".format(i)) for i, u in enumerate(ca.usernames(), 1)]
    text = ca.slide_table(rows, "https://demo.example")
    lines = text.splitlines()
    assert lines[0] == "Inferno live demo - sign in at https://demo.example"
    body = lines[5:]
    assert len(body) == 9  # 25 accounts in 3 columns
    assert body[0].startswith("class-01  Pw01-") and "class-10  Pw10-" in body[0] and "class-19" in body[0]
    assert all(u in text for u in ca.usernames()) and text.isascii()
    src = tmp_path / "class.tsv"
    ca.write_secrets(src, rows)
    assert ca.main(["table", "--from", str(src)]) == 0
    assert "class-25" in capsys.readouterr().out
    src.chmod(0o644)
    assert ca.main(["table", "--from", str(src)]) == 2
