"""Tests for scripts/local_metrics.py."""

import json

from _load import load

lm = load("local_metrics")


def emf(ts_ms, **values):
    doc = {"_aws": {"Timestamp": ts_ms, "CloudWatchMetrics": []}, "Service": "gateway"}
    doc.update(values)
    return json.dumps(doc)


def alb(ts, status, name="public", uri="/v1/chat"):
    return json.dumps({"component": "alb", "alb": name, "ts": ts, "status": status, "request_time": 1.0,
                       "upstream_status": "", "uri": uri})


def test_parse_emf_line_with_compose_prefix():
    ev = lm.parse_line("gateway-1  | " + emf(1_000_000, TTFTms=250.0, OutputTokens=10))
    assert ev.kind == "emf" and ev.ts == 1000.0
    assert ev.data == {"TTFTms": 250.0, "Pool": "fast"}  # OutputTokens is not shown; no Pool = fast


def test_parse_alb_and_gateway_lines():
    assert lm.parse_line(alb(5.0, 504)).data["status"] == 504
    gw = lm.parse_line(json.dumps({"component": "gateway", "event": "request_complete", "ts": 7.0, "status": 200}))
    assert gw.kind == "gateway" and gw.data["status"] == 200


def test_parse_ignores_noise():
    assert lm.parse_line("INFO:     Started server process [1]") is None
    assert lm.parse_line('{"component":"gateway","event":"startup"}') is None
    assert lm.parse_line("{not json") is None
    assert lm.parse_line(emf(1, OutputTokens=3)) is None


def test_percentile_nearest_rank():
    assert lm.percentile([], 50) is None
    assert lm.percentile([5, 1, 3], 50) == 3
    assert lm.percentile(list(range(1, 101)), 99) == 99
    assert lm.percentile([10], 99) == 10


def test_summarize_window_and_totals():
    lines = [
        emf(10_000, TTFTms=100.0, OutputTokensPerSecond=10.0),
        emf(100_000, TTFTms=300.0, OutputTokensPerSecond=6.0),
        emf(101_000, SlotsBusy=4.0, RequestsQueued=2.0),
        emf(102_000, UpstreamErrors=1, SafetyBlocks=1),
        alb(100.0, 200),
        alb(100.5, 504),
        alb(100.7, 429),
        alb(101.0, 504, name="internal", uri="/v1/chat/completions"),
        alb(101.5, 200, uri="/debug/metrics"),
        json.dumps({"component": "gateway", "event": "request_complete", "ts": 101.0, "status": 200}),
    ]
    events = [lm.parse_line(x) for x in lines]
    win = lm.summarize(events, now=105.0, window_s=60)
    assert win["ttft_p50"] == 300.0  # the t=10 s sample is outside the window
    assert win["public"] == {"all": 3, "2xx": 1, "5xx": 1, "504": 1, "4xx": 1, "429": 1}
    assert win["internal"]["504"] == 1
    assert win["slots_now"] == 4.0 and win["queued_max"] == 2.0
    assert win["upstream_errors"] == 1 and win["safety_blocks"] == 1
    tot = lm.summarize(events, now=None, window_s=None)
    assert tot["ttft_p50"] == 100.0 and tot["tps_avg"] == 8.0


def test_render_flags_edge_failures():
    events = [lm.parse_line(alb(100.0, 504)),
              lm.parse_line(json.dumps({"component": "gateway", "event": "request_complete", "ts": 100.0,
                                        "status": 200}))]
    out = lm.render(lm.summarize(events, 101.0, 60), lm.summarize(events, None, None), 60, "test", 101.0)
    assert "504 (ALB idle timeout)" in out
    assert "the edge saw failures the app did not" in out


def test_replay_file(tmp_path, capsys, monkeypatch):
    log = tmp_path / "x.log"
    log.write_text("\n".join([emf(100_000, TTFTms=200.0), alb(100.0, 200)]) + "\n")
    monkeypatch.setattr("sys.argv", ["local_metrics.py", "--file", str(log)])
    assert lm.main() == 0
    assert "TTFT ms p50 / p99" in capsys.readouterr().out


def test_phase3a_counters_summed_and_rendered():
    lines = [emf(1_000_000, AdmissionRejected=1), emf(1_001_000, AdmissionRejected=1),
             emf(1_002_000, ClientDisconnects=1), emf(1_003_000, InputTooLong=1)]
    events = [lm.parse_line(x) for x in lines]
    tot = lm.summarize(events, None, None)
    assert tot["counters"]["AdmissionRejected"] == 2
    assert tot["counters"]["ClientDisconnects"] == 1
    assert tot["counters"]["AuthFailures"] == 0
    text = lm.render(tot, tot, 60, "test", 1003.0)
    assert "429 overloaded (admission)" in text


def test_rate_limited_by_limit_type_and_in_flight():
    lines = [
        json.dumps({"_aws": {"Timestamp": 1000_000}, "Service": "gateway", "LimitType": "otpm", "RateLimited429": 1}),
        json.dumps({"_aws": {"Timestamp": 1000_500}, "Service": "gateway", "LimitType": "overloaded",
                    "RateLimited429": 1}),
        json.dumps({"_aws": {"Timestamp": 1001_000}, "Service": "gateway", "InFlight": 4}),
        json.dumps({"_aws": {"Timestamp": 1001_500}, "Service": "gateway", "AdmissionLeasesExpired": 4}),
    ]
    events = [lm.parse_line(line) for line in lines]
    tot = lm.summarize(events, None, None)
    assert tot["limited"]["otpm"] == 1 and tot["limited"]["overloaded"] == 1
    assert tot["in_flight_now"] == 4
    assert tot["counters"]["AdmissionLeasesExpired"] == 4
    assert "0/0/1/0/1" in lm.render(tot, tot, 60, "test", 1001.5)


def test_pools_get_their_own_rows_and_gauges_do_not_mix():
    lines = [
        emf(1000_000, SlotsBusy=4, Pool="fast"),
        emf(1000_100, SlotsBusy=1, Pool="smart"),
        emf(1000_200, TTFTms=200.0, OutputTokensPerSecond=10.0, Pool="fast"),
        emf(1000_300, TTFTms=900.0, OutputTokensPerSecond=4.0, Pool="smart"),
        emf(1000_400, PoolFallbacks=1, Pool="smart", Reason="full"),
    ]
    tot = lm.summarize([lm.parse_line(line) for line in lines], None, None)
    assert tot["slots_now"] == 4  # main row: the fast pool's server, not the last line seen
    assert tot["pools"]["smart"]["slots_now"] == 1 and tot["pools"]["smart"]["ttft_p50"] == 900.0
    assert tot["pools"]["fast"]["tps_avg"] == 10.0 and tot["fallbacks"] == 1
    out = lm.render(tot, tot, 60, "test", 1000.5)
    assert "[smart] requests / TTFT p50" in out and "Smart -> fast fallbacks" in out


def test_single_pool_has_no_pool_rows():
    tot = lm.summarize([lm.parse_line(emf(1000_000, TTFTms=100.0))], None, None)
    assert "[fast]" not in lm.render(tot, tot, 60, "test", 1000.5)
