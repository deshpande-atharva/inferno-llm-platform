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


def test_scenario_b_criteria(monkeypatch, tmp_path):
    ok = "".join("long #{:02d}: status=200 ttft_ms=900.1 wall=3.0s\n".format(i) for i in range(6))
    assert "6 long prompts" in run_parser(pc.t_scenario_b, ok, monkeypatch, tmp_path)
    capped = ok.replace("status=200 ttft_ms=900.1", "status=400 ttft_ms=None")
    with pytest.raises(pc.Fail, match="not served"):
        run_parser(pc.t_scenario_b, capped, monkeypatch, tmp_path)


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

    def fake_run(cmd, **kwargs):
        out = cmd[cmd.index("--output") + 1]
        pc.Path(out).write_text(pc.json.dumps({"target": "http://x/g/" + token, "aggregate": {"counters": {}}}))
        return pc.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(pc, "run", fake_run)
    pc.artillery(ctx, "G2", "load-test-containment.yml")
    assert token not in (tmp_path / "G2-artillery.json").read_text()
