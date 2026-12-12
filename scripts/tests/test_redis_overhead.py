import json

from _load import load

ro = load("redis_overhead")


def line(**kw):
    return "gateway  | " + json.dumps({"event": "redis_timing", "component": "gateway", **kw})


def test_report_percentiles():
    lines = [line(backend="redis", admission_counter="redis_lease", check_ms=float(i), admission_ms=1.0,
                  stream_ms=2.0, stream_calls=3, settle_ms=1.0, release_ms=0.5,
                  before_first_token_ms=float(i) + 1, total_ms=float(i) + 5.5) for i in range(1, 101)]
    lines.append("not json")
    events = ro.parse(lines)
    assert len(events) == 100
    out = ro.report(events)
    assert "100 requests, backend/admission: redis/redis_lease" in out
    assert "51.00" in out and "100.00" in out  # p50 / p99 of check_ms


def test_report_empty():
    assert "no redis_timing" in ro.report([])
