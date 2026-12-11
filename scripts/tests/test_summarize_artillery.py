"""Tests for scripts/summarize_artillery.py."""

import json

from _load import load

sa = load("summarize_artillery")

AGG = {
    "aggregate": {
        "counters": {
            "http.requests": 30,
            "http.responses": 28,
            "http.codes.200": 8,
            "http.codes.504": 20,
            "errors.ETIMEDOUT": 2,
            "vusers.failed": 2,
        },
        "summaries": {
            "http.response_time": {"p50": 60000, "p95": 60100, "p99": 60200},
            "http.response_time.2xx": {"p50": 40000, "p99": 59300},
        },
    }
}


def test_summarize_counts_and_percentiles():
    s = sa.summarize("collapse", AGG["aggregate"])
    assert (s["requests"], s["200"], s["429"], s["5xx"], s["504"], s["timeouts"]) == (30, 8, 0, 20, 20, 2)
    assert s["p99"] == 60.2 and s["ok_p99"] == 59.3


def test_main_writes_and_merges_summary(tmp_path, capsys):
    f = tmp_path / "collapse.json"
    f.write_text(json.dumps(AGG))
    g = tmp_path / "containment.json"
    g.write_text(json.dumps({"aggregate": {"counters": {"http.requests": 12, "http.codes.200": 12}}}))
    assert sa.main([str(f)]) == 0
    assert sa.main([str(g)]) == 0
    assert sa.main([str(f)]) == 0  # re-run replaces its row instead of duplicating
    text = (tmp_path / "summary.txt").read_text()
    rows = sa.parse_existing(text)
    assert [r[0] for r in rows] == ["containment", "collapse"]
    assert rows[1][COL("504")] == "20"
    assert "p50 s" in capsys.readouterr().out


def COL(name):
    return sa.COLUMNS.index(name)


def test_rejects_non_artillery_json(tmp_path):
    f = tmp_path / "x.json"
    f.write_text("{}")
    try:
        sa.main([str(f)])
    except ValueError as exc:
        assert "aggregate" in str(exc)
    else:
        raise AssertionError("expected ValueError")
