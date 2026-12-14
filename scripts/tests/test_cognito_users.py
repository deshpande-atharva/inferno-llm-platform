"""Tester accounts: a stub Cognito client (moto's Cognito needs an extra package), no AWS."""

import os
import stat

import pytest
from _load import load

cu = load("cognito_users")


def test_temporary_password_meets_the_pool_policy():
    for _ in range(50):
        p = cu.temporary_password()
        assert len(p) >= 12
        assert any(c.isupper() for c in p) and any(c.islower() for c in p) and any(c.isdigit() for c in p)
        assert any(c in cu.SYMBOLS for c in p)


class Idp:
    """The AdminCreateUser / AdminAddUserToGroup / AdminDeleteUser / ListUsers subset."""

    def __init__(self):
        self.users, self.groups, self.calls = {}, {}, []

    def admin_create_user(self, UserPoolId, Username, TemporaryPassword, MessageAction):
        self.calls.append(("create", Username, MessageAction))
        assert len(TemporaryPassword) >= 12
        self.users[Username] = "FORCE_CHANGE_PASSWORD"

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        self.groups.setdefault(Username, []).append(GroupName)

    def admin_delete_user(self, UserPoolId, Username):
        del self.users[Username]

    def get_paginator(self, name):
        assert name == "list_users"
        users = self.users

        class P:
            def paginate(self, UserPoolId):
                return [{"Users": [{"Username": u, "UserStatus": s} for u, s in users.items()]}]

        return P()


@pytest.fixture
def pool():
    return Idp(), "us-east-1_test"


def test_create_list_delete_passwords_only_in_the_0600_file(pool, tmp_path, capsys):
    idp, pid = pool
    out = tmp_path / "secrets.tsv"
    clients = {"cognito-idp": idp, "cloudformation": None}
    cu.main(["--pool-id", pid, "create", "accept-1", "accept-2", "--out", str(out)], clients)
    printed = capsys.readouterr().out
    lines = out.read_text().splitlines()
    assert [line.split("\t")[0] for line in lines] == ["accept-1", "accept-2"]
    assert all(line.split("\t")[1] not in printed for line in lines)
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert dict(cu.list_users(idp, pid)) == {"accept-1": "FORCE_CHANGE_PASSWORD",
                                             "accept-2": "FORCE_CHANGE_PASSWORD"}
    assert all(c[2] == "SUPPRESS" for c in idp.calls)  # Cognito sends no email: out of band
    cu.main(["--pool-id", pid, "delete", "accept-1", "accept-2"], clients)
    assert cu.list_users(idp, pid) == []


def test_group_sets_the_tier(pool, tmp_path):
    idp, pid = pool
    cu.create(idp, pid, ["ta-1"], "tier-pro")
    assert idp.groups == {"ta-1": ["tier-pro"]}
