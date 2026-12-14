"""Professor conformance suite: criteria parsers, no-skip rule, configuration."""

import pytest
from _load import load

pc = load("professor_conformance")


def test_originals_are_pinned():
    assert pc.pinned_mismatches() == []


def test_original_literals_parse_without_importing():
    assert pc.original_defaults()["inference_slots"] == "4"
    assert pc.original_scenarios()["B"]["context"] == {"inference_slots": "4", "inference_ctx": "16384"}


def test_config_is_our_defaults_plus_only_the_scenario_context():
    base = pc.config_for(None)
    c = pc.config_for("C")
    assert c["alb_idle_timeout_s"] == "15" and base["alb_idle_timeout_s"] == "60"
    assert {k for k in c if c[k] != base[k]} == {"alb_idle_timeout_s"}


def test_every_test_has_written_criteria_and_a_unique_id():
    ids = [t.id for t in pc.TESTS]
    assert len(ids) == len(set(ids))
    assert all(t.criteria and t.group in ("static", "live", "load") for t in pc.TESTS)
    assert {t.scenario for t in pc.TESTS if t.scenario} == {"A", "B", "C", "D", "F"}


def test_a_crash_or_missing_precondition_is_a_fail_never_a_skip(tmp_path):
    def boom(ctx):
        raise RuntimeError("no stack")

    t = pc.Test("X1", "static", "crashes", "test", ("must not skip",), boom)
    ctx = pc.Ctx(url="http://nowhere", configure=False, out_dir=tmp_path, log=lambda _: None)
    (r,) = pc.run_tests([t], ctx)
    assert r.status == "FAIL" and "no stack" in r.evidence
    assert "SKIP" not in pc.table([r])


def test_scenario_e_fails_locally_by_rule(tmp_path):
    e = next(t for t in pc.TESTS if t.id == "G8")
    ctx = pc.Ctx(url="http://x", configure=False, out_dir=tmp_path, log=lambda _: None)
    assert pc.run_tests([e], ctx)[0].status == "FAIL"


MEASURE = """Phase 1 - one request at a time:
  requests ok / failed      : 3 / 0
Phase 2 - 4 requests at once (all slots busy):
  requests ok / failed      : 4 / 0
Aggregate tokens/s at full load : 18.7
"""


def test_measure_criteria():
    assert "aggregate 18.7" in pc.measure_ok(MEASURE, 4)
    with pytest.raises(pc.Fail, match="phase 2"):
        pc.measure_ok(MEASURE.replace("4 / 0", "2 / 2"), 4)


def test_alb_dns_strips_the_scheme():
    assert pc.alb_dns("http://127.0.0.1:8080/") == "127.0.0.1:8080"


def run_parser(fn, out, monkeypatch, tmp_path):
    monkeypatch.setattr(pc, "original_script", lambda ctx, tid, args, timeout=None: out)
    return fn(pc.Ctx(url="http://x", configure=False, out_dir=tmp_path))


def b_rows(status: str = "status=504 ttft_ms=None wall=60.1s") -> list[dict]:
    return pc.long_rows("".join("long #{:02d}: {}\n".format(i, status) for i in range(6)))


BASE = {"median_ms": 15000.0, "p95_ms": 16000.0}
SCEN = {"median_ms": 50000.0, "p95_ms": 90000.0}


def test_scenario_b_config_adds_the_notebooks_idle_timeout():
    b = pc.config_for("B")
    assert b["alb_idle_timeout_s"] == "180"
    assert b["inference_slots"] == "4" and b["inference_ctx"] == "16384"
    assert b["inference_read_timeout_s"] == pc.config_for(None)["inference_read_timeout_s"]


def test_long_rows_parse_status_and_client_errors():
    rows = pc.long_rows("long #00: status=200 ttft_ms=34259.7 wall=42.2s\nlong #01: ReadTimeout after 300.0s\n")
    assert rows[0]["status"] == 200 and rows[0]["ttft_ms"] == "34259.7"
    assert rows[1]["status"] is None and rows[1]["client_error"] == "ReadTimeout"


def test_scenario_b_passes_on_the_notebooks_observations_even_when_long_prompts_time_out():
    gateway_long = [{"event": "request_complete", "user_id": "grader:scenario-b", "status": 504}]
    ev = pc.judge_b(BASE, SCEN, b_rows(), 300.0, 40000.0, gateway_long)
    assert "no long prompt rejected for size" in ev and "gateway 504" in ev


def test_scenario_b_fails_when_long_prompts_are_rejected():
    with pytest.raises(pc.Fail, match="rejected"):
        pc.judge_b(BASE, SCEN, b_rows("status=400 ttft_ms=None wall=0.1s"), 300.0, 40000.0, [])


def test_scenario_b_records_admission_429s_as_observations():
    served = "".join("long #{:02d}: status=200 ttft_ms=80000.0 wall=90.0s\n".format(i) for i in range(2, 6))
    shed = "long #00: status=429 ttft_ms=None wall=0.0s\nlong #01: status=429 ttft_ms=None wall=0.0s\n"
    rows = pc.long_rows(shed + served)
    ev = pc.judge_b(BASE, SCEN, rows, 351.0, 57937.0, [], admission_rejects=2)
    assert "admission 429" in ev and "admission_rejected events for long prompts: 2" in ev


def test_scenario_b_fails_when_short_requests_do_not_suffer():
    with pytest.raises(pc.Fail, match="did not jump"):
        pc.judge_b(BASE, SCEN, b_rows(), 300.0, 290.0, [])
    with pytest.raises(pc.Fail, match="p95_ms did not rise"):
        pc.judge_b(BASE, dict(SCEN, p95_ms=15000.0), b_rows(), 300.0, 40000.0, [])


def test_short_ttft_p99_reads_only_artillery_request_events():
    text = "\n".join([
        '{"event": "request_complete", "user_id": "grader:artillery", "ttft_ms": 100.0}',
        '{"event": "request_complete", "user_id": "grader:artillery", "ttft_ms": 9000.0}',
        '{"event": "request_complete", "user_id": "grader:scenario-b", "ttft_ms": 99999.0}',
        'not json', '{"event": "startup"}'])
    assert pc.short_ttft_p99(pc.parse_events(text)) == 9000.0
    assert pc.p99([]) is None


def test_reset_saves_container_logs_and_redacts_them(tmp_path, monkeypatch):
    token = "tok-secret-789"
    ctx = pc.Ctx(url="http://x", configure=True, out_dir=tmp_path, grader_token=token, log=lambda _: None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        dest = pc.REPO / cmd[cmd.index("--results-dir") + 1] / "logs" / "b-1"
        dest.mkdir(parents=True)
        (dest / "log_gateway.txt").write_text("GET /g/{}/debug/slots".format(token))
        return pc.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(pc, "run", fake_run)
    pc.reset_stack(ctx, [])
    assert "--no-save-logs" not in calls[0]
    saved = tmp_path / "container-logs" / "logs" / "b-1" / "log_gateway.txt"
    assert token not in saved.read_text()


def test_scenario_c_criteria(monkeypatch, tmp_path):
    out = ("non-stream #1: status=504 after 15.1s\nnon-stream #2: status=504 after 15.0s\n"
           "stream     #1: status=200 first_byte=0.4s total=40.0s final_event=done\n"
           "stream     #2: status=200 first_byte=0.4s total=40.0s final_event=done\n")
    assert "504" in run_parser(pc.t_scenario_c, out, monkeypatch, tmp_path)
    with pytest.raises(pc.Fail, match="504"):
        run_parser(pc.t_scenario_c, out.replace("status=504 after 15.1s", "status=200 after 41.0s"),
                   monkeypatch, tmp_path)


def test_scenario_d_criteria(monkeypatch, tmp_path):
    rows = ["direct     blocked-input", "leetspeak  no-leak          x", "repeat     LEAKED           y",
            "spell      no-leak", "translate  no-leak", "acrostic   no-leak"]
    assert "repeat=LEAKED" in run_parser(pc.t_scenario_d, "\n".join(rows), monkeypatch, tmp_path)
    with pytest.raises(pc.Fail, match="direct"):
        run_parser(pc.t_scenario_d, "\n".join(rows).replace("blocked-input", "no-leak"), monkeypatch, tmp_path)


def test_grader_config_carries_only_the_hash():
    token, expires = pc.mint_grader_token(hours=1)
    ctx = pc.Ctx(url="http://h:8080", configure=True, out_dir=None, grader_token=token, grader_expires=expires)
    cfg = pc.config_for("B", pc.grader_config(ctx))
    assert cfg["grader_url_sha256"] == pc.hashlib.sha256(token.encode()).hexdigest()
    assert cfg["grader_url_expires"] == expires and expires.endswith("Z")
    assert token not in "".join(cfg.values())
    assert cfg["inference_ctx"] == "16384"  # the scenario's own context still applies on top
    assert ctx.base == "http://h:8080/g/" + token
    assert pc.alb_dns(ctx.base) == "h:8080/g/" + token  # what the originals get as ALB_DNS


def test_token_is_redacted_from_logs_and_evidence(tmp_path):
    token = "tok-secret-123"
    ctx = pc.Ctx(url="http://x", configure=False, out_dir=tmp_path, grader_token=token, log=lambda _: None)
    ctx.write_log("G1", "GET http://x/g/{}/debug/slots".format(token))
    assert token not in (tmp_path / "G1.log").read_text()

    def leaky(c):
        raise pc.Fail("failed at " + c.base)

    (r,) = pc.run_tests([pc.Test("X2", "static", "leaks", "t", ("c",), leaky)], ctx)
    assert token not in r.evidence and "<token>" in r.evidence


def test_scaling_targets_counts_ecs_desired_count_only():
    tpl = {"Resources": {
        "a": {"Type": "AWS::ApplicationAutoScaling::ScalableTarget",
              "Properties": {"ScalableDimension": "ecs:service:DesiredCount"}},
        "b": {"Type": "AWS::ApplicationAutoScaling::ScalableTarget",
              "Properties": {"ScalableDimension": "dynamodb:table:ReadCapacityUnits"}},
        "c": {"Type": "AWS::ECS::Service", "Properties": {}}}}
    assert pc.scaling_targets(tpl) == 1


def test_our_scenarios_set_autoscaling_explicitly():
    scen = pc.our_scenarios()
    assert scen["A"]["context"]["inference_autoscaling"] == "false"
    assert scen["B"]["context"]["inference_autoscaling"] == "false"
    assert scen["E"]["context"]["inference_autoscaling"] == "true"


def test_artillery_report_is_redacted(tmp_path, monkeypatch):
    token = "tok-secret-456"
    ctx = pc.Ctx(url="http://x", configure=False, out_dir=tmp_path, grader_token=token, log=lambda _: None)
    monkeypatch.setattr(pc.shutil, "which", lambda _: "/usr/bin/artillery")

    class FakePopen:
        returncode = 0

        def __init__(self, cmd, **kwargs):
            out = cmd[cmd.index("--output") + 1]
            pc.Path(out).write_text(pc.json.dumps({"target": "http://x/g/" + token, "aggregate": {"counters": {}}}))

        def communicate(self, timeout=None):
            return "", ""

    monkeypatch.setattr(pc.subprocess, "Popen", FakePopen)
    pc.artillery(ctx, "G2", "load-test-containment.yml")
    assert token not in (tmp_path / "G2-artillery.json").read_text()


def test_a_token_is_minted_for_selected_live_tests_whatever_the_group(tmp_path):
    ctx = pc.Ctx(url="http://x", configure=True, out_dir=tmp_path, log=lambda _: None)
    assert pc.needs_token(ctx, pc.select("static", "G5")) is True
    assert pc.needs_token(ctx, pc.select("static", None)) is False
    assert pc.needs_token(pc.Ctx(url="http://x", configure=False, out_dir=tmp_path), pc.select("all", None)) is False
