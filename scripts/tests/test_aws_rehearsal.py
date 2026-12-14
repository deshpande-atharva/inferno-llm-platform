"""AWS rehearsal plan: each scenario runs on base + only its own settings."""

from _load import load

ar = load("aws_rehearsal")
pc = load("professor_conformance")


def test_each_step_is_grading_plus_exactly_the_original_scenario_context():
    base = ar.effective(0)
    for s in ar.STEPS[1:]:
        eff = ar.effective(s["step"])
        changed = {k for k in eff if eff[k] != base[k]}
        want = pc.config_for(s["scenario"])  # DEFAULTS + original context (+ notebook B flag)
        assert changed == {k for k in want if want[k] != pc.config_for(None)[k]}, s["scenario"]


def test_the_previous_scenario_is_reverted_in_the_next_deploy():
    assert ar.step_sets(2)["safety_mode"] == "off"
    assert ar.step_sets(3)["inference_ctx"] == "8192" and ar.step_sets(3)["alb_idle_timeout_s"] == "60"
    assert ar.step_sets(5)["enable_thinking"] == "false"


def test_the_grading_profile_is_never_overridden():
    for s in ar.STEPS:
        assert not set(ar.step_sets(s["step"])) & set(ar.grading())


def test_every_step_runs_with_admission_queue_buffer_0():
    # Local sustained overload: buffer 2 gave 5 x 504, buffer 0 gave 0 (fast 429 instead).
    assert ar.defaults()["admission_queue_buffer"] == "2"  # SPEC default unchanged
    for s in ar.STEPS:
        assert ar.effective(s["step"])["admission_queue_buffer"] == "0", s["scenario"]
        assert ar.context(s["step"])["admission_queue_buffer"] == "0", s["scenario"]
    assert "-c admission_queue_buffer=0" in " ".join("-c {}={}".format(k, v) for k, v in ar.context(0).items())


def test_guards_flag_anything_that_changes_task_counts():
    sns = {"Topic": {"Type": "AWS::SNS::Topic"}}
    ok = {"Resources": {**sns, "A": {"Type": "AWS::CloudWatch::Alarm", "Properties": {"AlarmActions": [
        {"Ref": "Topic"}]}}, "S": {"Type": "AWS::ECS::Service", "Properties": {"DesiredCount": 1}}}}
    assert ar.guard_problems(ok) == []
    bad = {"Resources": {"T": {"Type": "AWS::ApplicationAutoScaling::ScalableTarget", "Properties": {}},
                         "A": {"Type": "AWS::CloudWatch::Alarm", "Properties": {"AlarmActions": ["arn:policy"]}},
                         "R": {"Type": "AWS::Events::Rule", "Properties": {}}}}
    assert len(ar.guard_problems(bad)) == 3
