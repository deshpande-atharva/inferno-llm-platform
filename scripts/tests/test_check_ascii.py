"""Tests for scripts/check_ascii.py."""

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "check_ascii", Path(__file__).resolve().parent.parent / "check_ascii.py"
)
check_ascii = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_ascii)


def test_clean_file_has_no_problems(tmp_path):
    f = tmp_path / "ok.py"
    f.write_text("print('hello')\n# plain ASCII -- dashes and 'quotes'\n")
    assert check_ascii.scan(f, "ok.py") == []


def test_reports_line_column_and_codepoint(tmp_path):
    f = tmp_path / "bad.md"
    f.write_bytes("line one\nsmart \u201cquote\u201d and em \u2014 dash\n".encode())
    problems = check_ascii.scan(f, "bad.md")
    assert problems[0].startswith("bad.md:2:7: U+201C LEFT DOUBLE QUOTATION MARK")
    assert any("U+2014 EM DASH" in p for p in problems)
    assert len(problems) == 3


def test_invalid_utf8_byte_is_reported(tmp_path):
    f = tmp_path / "latin1.txt"
    f.write_bytes(b"caf\xe9\n")
    assert check_ascii.scan(f, "latin1.txt") == ["latin1.txt:1:4: byte 0xE9 (not valid UTF-8)"]


def test_binary_content_is_skipped(tmp_path):
    f = tmp_path / "blob.dat"
    f.write_bytes(b"\x00\x01\xff\xfe binary")
    assert check_ascii.scan(f, "blob.dat") == []


@pytest.mark.parametrize(
    "rel, expected",
    [
        ("models/Qwen3.5-2B-Q4_K_M.gguf", True),
        ("docs/diagram.PNG", True),
        ("frontend/node_modules/pkg/index.js", True),
        ("cdk/cdk.out/manifest.json", True),
        ("services/gateway/main.py", False),
        ("README.md", False),
    ],
)
def test_skip_rules(rel, expected):
    assert check_ascii.skipped(rel) is expected


def test_main_exit_codes(tmp_path, capsys):
    good = tmp_path / "good.txt"
    good.write_text("fine\n")
    bad = tmp_path / "bad.txt"
    bad.write_text("emoji \U0001f680\n")
    assert check_ascii.main([str(good)]) == 0
    assert check_ascii.main([str(good), str(bad)]) == 1
    assert "U+1F680" in capsys.readouterr().out
