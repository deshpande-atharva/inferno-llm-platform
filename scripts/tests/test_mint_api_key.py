import json
import stat

import pytest
from _load import load

mint_api_key = load("mint_api_key")


def test_mint_stores_hash_only(tmp_path, capsys):
    path = tmp_path / "keys" / "api_keys.json"
    assert mint_api_key.main(["--user", "alice", "--role", "admin", "--store", "file", "--file", str(path)]) == 0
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


def test_limits_override(tmp_path, capsys):
    path = tmp_path / "k.json"
    assert mint_api_key.main(["--user", "bob", "--limit", "otpm=800", "--limit", "rpm=20",
                              "--store", "file", "--file", str(path)]) == 0
    raw = capsys.readouterr().out.strip()
    rec = json.loads(path.read_text())["keys"][mint_api_key.hash_key(raw)]
    assert rec["limits"] == {"otpm": 800, "rpm": 20}


@pytest.mark.parametrize("bad", ["otpm", "tpm=5", "otpm=0", "otpm=x"])
def test_bad_limit(tmp_path, bad):
    with pytest.raises(SystemExit):
        mint_api_key.main(["--user", "u", "--limit", bad, "--file", str(tmp_path / "k.json")])


def test_bad_tier(tmp_path):
    with pytest.raises(ValueError):
        mint_api_key.mint(tmp_path / "k.json", "u", "user", "platinum")


@pytest.fixture
def local_dynamo(monkeypatch):
    from moto import mock_aws

    for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                       "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        import boto3

        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="inferno",
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                  {"AttributeName": "SK", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            BillingMode="PAY_PER_REQUEST")
        monkeypatch.setattr(mint_api_key, "dynamo_client", lambda endpoint, region: client)
        yield client


def get_item(client, raw_or_hash, hashed=False):
    key_hash = raw_or_hash if hashed else mint_api_key.hash_key(raw_or_hash)
    item = client.get_item(TableName="inferno", Key={"PK": {"S": "KEY#" + key_hash}, "SK": {"S": "KEY"}})
    return item.get("Item")


def test_mint_dynamodb_default_store(local_dynamo, capsys):
    assert mint_api_key.main(["--user", "dana", "--tier", "pro", "--limit", "otpm=900"]) == 0
    raw = capsys.readouterr().out.strip()
    item = get_item(local_dynamo, raw)
    assert item["user_id"] == {"S": "dana"} and item["tier"] == {"S": "pro"}
    assert item["limits"] == {"M": {"otpm": {"N": "900"}}}
    assert raw not in str(item)


def test_import_file_keeps_old_keys_working(local_dynamo, tmp_path):
    path = tmp_path / "api_keys.json"
    old = mint_api_key.mint(path, "ta", "grader", "grader")
    assert mint_api_key.main(["--import-file", str(path)]) == 0
    assert get_item(local_dynamo, old)["role"] == {"S": "grader"}


def test_user_required_without_import():
    with pytest.raises(SystemExit):
        mint_api_key.main([])


def test_grader_key_saved_to_a_0600_file_and_printed_nowhere(local_dynamo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(mint_api_key, "table_from_stack", lambda stack, region: "inferno")
    key_file = tmp_path / "grader-key.txt"
    assert mint_api_key.main(["--aws", "--table-from-stack", "--user", "ta-grader", "--role", "grader",
                              "--tier", "grader", "--save-to", str(key_file)]) == 0
    raw = key_file.read_text().strip()
    out = capsys.readouterr()
    assert raw.startswith("inf_") and raw not in out.out and raw not in out.err
    assert (key_file.stat().st_mode & 0o777) == 0o600
    item = get_item(local_dynamo, raw)
    assert item["role"] == {"S": "grader"} and item["tier"] == {"S": "grader"}
    # never overwrite an existing key file
    with pytest.raises(SystemExit):
        mint_api_key.main(["--user", "x", "--save-to", str(key_file)])
    with pytest.raises(SystemExit):
        mint_api_key.main(["--user", "x", "--table-from-stack"])  # needs --aws
