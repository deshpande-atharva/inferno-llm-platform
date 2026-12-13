"""Tests for scripts/redact_report.py."""

import json

from _load import load

rr = load("redact_report")


def test_grader_segment_is_redacted_without_knowing_the_token():
    report = json.dumps({"target": "http://alb.example/g/EyYa00abc-_XYZ/v1/chat"})
    out = rr.redact(report, env={})
    assert "EyYa00" not in out and "/g/<token>/v1/chat" in out


def test_env_secrets_and_api_keys_are_redacted():
    key = "inf_" + "a" * 43
    out = rr.redact("tok=secretvalue123 key={}".format(key), env={"GRADER_TOKEN": "secretvalue123"})
    assert "secretvalue123" not in out and key not in out


def test_short_env_values_are_not_replaced_everywhere():
    assert rr.redact("abc def", env={"API_KEY": "abc"}) == "abc def"


def test_redact_file_rewrites_in_place_and_skips_missing(tmp_path):
    f = tmp_path / "containment.json"
    f.write_text('{"target": "http://h/g/tok12345678"}')
    assert rr.redact_file(f, env={}) is True
    assert "tok12345678" not in f.read_text()
    assert rr.redact_file(f, env={}) is False
    assert rr.redact_file(tmp_path / "missing.json", env={}) is False


def test_already_redacted_text_is_stable():
    assert rr.redact("/g/<token>/x", env={}) == "/g/<token>/x"
