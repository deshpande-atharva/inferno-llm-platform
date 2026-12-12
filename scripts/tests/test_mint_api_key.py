import json
import stat

import pytest
from _load import load

mint_api_key = load("mint_api_key")


def test_mint_stores_hash_only(tmp_path, capsys):
    path = tmp_path / "keys" / "api_keys.json"
    assert mint_api_key.main(["--user", "alice", "--role", "admin", "--file", str(path)]) == 0
    raw = capsys.readouterr().out.strip()
    assert raw.startswith("inf_") and len(raw) > 40
    doc = json.loads(path.read_text())
    assert raw not in path.read_text()
    rec = doc["keys"][mint_api_key.hash_key(raw)]
    assert rec["user_id"] == "alice" and rec["role"] == "admin" and rec["tier"] == "free"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_mint_appends(tmp_path):
    path = tmp_path / "api_keys.json"
    a = mint_api_key.mint(path, "a", "user", "free")
    b = mint_api_key.mint(path, "b", "grader", "grader")
    assert a != b
    assert len(json.loads(path.read_text())["keys"]) == 2


def test_hash_matches_gateway():
    """The script and the gateway must agree on the stored hash."""
    import hashlib

    assert mint_api_key.hash_key("k") == hashlib.sha256(b"k").hexdigest()


def test_bad_role(tmp_path):
    with pytest.raises(ValueError):
        mint_api_key.mint(tmp_path / "k.json", "u", "root", "free")
