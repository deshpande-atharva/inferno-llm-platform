import json
import re
from datetime import UTC, datetime

import pytest
from _load import load

grader_token = load("grader_token")


def token_from(err: str) -> str:
    return re.search(r"shown once; give it to the TAs out of band\): (\S+)", err).group(1)


def test_new_writes_only_the_hash(tmp_path, capsys):
    ctx = tmp_path / "cdk.context.json"
    ctx.write_text(json.dumps({"model_bucket": "keep-me"}))
    assert grader_token.main(["--context-file", str(ctx), "new", "--expires", "2999-01-01T00:00:00+00:00"]) == 0
    token = token_from(capsys.readouterr().err)
    doc = json.loads(ctx.read_text())
    assert doc["model_bucket"] == "keep-me"  # other context values kept
    assert doc["grader_url_sha256"] == grader_token.sha256_hex(token)
    assert doc["grader_url_expires"] == "2999-01-01T00:00:00Z"
    assert token not in ctx.read_text()
    assert len(token) >= 32


def test_rotate_replaces_the_hash(tmp_path, capsys):
    ctx = tmp_path / "cdk.context.json"
    grader_token.main(["--context-file", str(ctx), "new", "--expires", "2999-01-01T00:00:00Z"])
    first = json.loads(ctx.read_text())["grader_url_sha256"]
    grader_token.main(["--context-file", str(ctx), "new", "--expires", "2999-01-01T00:00:00Z"])
    assert json.loads(ctx.read_text())["grader_url_sha256"] != first
    capsys.readouterr()
    grader_token.main(["--context-file", str(ctx), "show"])
    out = capsys.readouterr().out
    assert "on, sha256" in out and "2999-01-01T00:00:00Z" in out
    grader_token.main(["--context-file", str(ctx), "off"])
    assert "grader_url_sha256" not in json.loads(ctx.read_text())


def test_local_prints_env_lines(tmp_path, capsys):
    ctx = tmp_path / "cdk.context.json"
    assert grader_token.main(["--context-file", str(ctx), "new", "--local", "--expires", "2999-01-01T00:00:00Z"]) == 0
    out = capsys.readouterr()
    lines = dict(line.split("=", 1) for line in out.out.strip().splitlines())
    assert lines["GRADER_URL_SHA256"] == grader_token.sha256_hex(token_from(out.err))
    assert not ctx.exists()


@pytest.mark.parametrize("value", ["2999-01-01T00:00:00", "tomorrow", "2001-01-01T00:00:00Z"])
def test_bad_expiry(value):
    with pytest.raises(ValueError):
        grader_token.parse_expires(value, now=datetime(2026, 12, 13, tzinfo=UTC))
