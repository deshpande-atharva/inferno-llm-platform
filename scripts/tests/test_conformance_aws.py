"""AWS mode of the conformance suite: stub boto3 clients, no AWS calls."""

import json

import pytest
from _load import load

ca = load("conformance_aws")
pc = load("professor_conformance")


class Paginator:
    def __init__(self, pages):
        self.pages = pages
        self.kwargs = None

    def paginate(self, **kwargs):
        self.kwargs = kwargs
        return self.pages


class Logs:
    def __init__(self, pages):
        self.paginator = Paginator(pages)

    def get_paginator(self, name):
        assert name == "filter_log_events"
        return self.paginator


class Elb:
    def __init__(self, healthy_counts, idle=60):
        self.counts = list(healthy_counts)
        self.idle = idle

    def describe_target_health(self, TargetGroupArn):
        n = self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
        return {"TargetHealthDescriptions": [{"TargetHealth": {"State": "healthy"}}] * n
                + [{"TargetHealth": {"State": "initial"}}]}

    def describe_load_balancer_attributes(self, LoadBalancerArn):
        return {"Attributes": [{"Key": "idle_timeout.timeout_seconds", "Value": str(self.idle)}]}


class Ecs:
    def __init__(self):
        self.desired = []

    def update_service(self, cluster, service, desiredCount):
        self.desired.append(desiredCount)


def target(**clients):
    return ca.AwsTarget("c", "gw", "inf", "gw-logs", "inf-logs", "tg", "alb", alb_dns="x.elb", clients=clients)


def test_log_text_joins_pages_oldest_first_with_epoch_ms():
    logs = Logs([{"events": [{"timestamp": 2, "message": "b"}]}, {"events": [{"timestamp": 1, "message": "a"}]}])
    assert ca.log_text(target(logs=logs), "g", 10.0, 20.5, prefix="fetcher") == "a\nb"
    assert logs.paginator.kwargs == {"logGroupName": "g", "startTime": 10000, "endTime": 20500,
                                     "logStreamNamePrefix": "fetcher"}


def test_wait_for_logs_polls_until_ready_or_timeout():
    logs = Logs([{"events": [{"timestamp": 1, "message": "nothing yet"}]}])
    slept = []
    text = ca.wait_for_logs(target(logs=logs), "g", 0, 1, lambda t: "x" in t, timeout_s=0, sleep=slept.append)
    assert text == "nothing yet" and slept == []


def test_wait_healthy_counts_healthy_targets_only():
    t = iter(range(0, 1000, 10))
    ok, secs, samples = ca.wait_healthy(target(elbv2=Elb([1, 1, 2])), 2, 900, sleep=lambda _: None,
                                        clock=lambda: next(t))
    assert ok and [n for _, n in samples] == [1, 1, 2]


def test_wait_healthy_gives_up_at_the_timeout():
    t = iter(range(0, 1000, 100))
    ok, _, samples = ca.wait_healthy(target(elbv2=Elb([1])), 2, 250, sleep=lambda _: None, clock=lambda: next(t))
    assert not ok and samples[-1][1] == 1


def test_deployed_mismatches_names_what_differs():
    base = pc.config_for(None)
    dc = {"safety_mode": "off", "enable_thinking": False, "ctx_per_slot": 2048}
    assert pc.deployed_mismatches(base, dc, 4, 60) == {}
    b = pc.config_for("B")
    assert pc.deployed_mismatches(b, dc, 4, 60) == {"ctx_per_slot": ("4096", "2048"),
                                                    "alb_idle_timeout_s": ("180", "60")}
    assert set(pc.deployed_mismatches(pc.config_for("A"), dc, 4, 60)) == {"inference_slots", "ctx_per_slot"}
    assert set(pc.deployed_mismatches(pc.config_for("F"), dc, 4, 60)) == {"enable_thinking"}


def ctx(tmp_path, **kw):
    return pc.Ctx(url="http://x.elb", configure=False, out_dir=tmp_path, log=lambda _: None,
                  grader_token="tok", **kw)


def test_aws_mode_refuses_a_stack_deployed_for_another_scenario(tmp_path, monkeypatch):
    class R:
        def __init__(self, body):
            self.status_code, self.body = 200, body

        def json(self):
            return self.body

    pages = {"/debug/config": {"safety_mode": "off", "enable_thinking": False, "ctx_per_slot": 2048},
             "/debug/slots": [{"n_ctx": 2048, "is_processing": False}] * 4}
    monkeypatch.setattr(pc, "get", lambda c, path, **_: R(pages[path]))
    c = ctx(tmp_path, aws=target(elbv2=Elb([1], idle=60)))
    pc.apply_config(c, pc.config_for(None))  # base deployed, base expected: ok
    with pytest.raises(pc.Fail, match="not this test's scenario"):
        pc.apply_config(c, pc.config_for("C"))


def test_g8_needs_aws_and_explicit_permission(tmp_path):
    e = next(t for t in pc.TESTS if t.id == "G8")
    (r,) = pc.run_tests([e], ctx(tmp_path))
    assert r.status == "FAIL" and "not runnable locally" in r.evidence
    with pytest.raises(pc.Fail, match="--allow-aws-changes"):
        pc.t_scenario_e(ctx(tmp_path, aws=target()))


def g8_ctx(tmp_path, monkeypatch, healthy):
    ecs = Ecs()
    logs = Logs([{"events": [{"timestamp": 1, "message": json.dumps({"event": "download_complete",
                                                                       "download_seconds": 12.5})}]}])
    c = ctx(tmp_path, aws=target(ecs=ecs, elbv2=Elb(healthy), logs=logs), allow_aws_changes=True)

    class Proc:
        def poll(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(pc, "artillery_start", lambda *_: (Proc(), tmp_path / "r.json"))
    monkeypatch.setattr(pc, "artillery_finish", lambda *_: {"codes": {200: 20, 504: 10}})
    monkeypatch.setattr(pc.time, "sleep", lambda _: None)
    monkeypatch.setattr(pc, "E_HEALTHY_TIMEOUT_S", 0)
    return c, ecs


def test_g8_scales_to_two_times_it_and_restores_one(tmp_path, monkeypatch):
    c, ecs = g8_ctx(tmp_path, monkeypatch, [1, 2])
    out = pc.t_scenario_e(c)
    assert ecs.desired == [2, 1]
    assert "download_seconds 12.5" in out and (tmp_path / "G8-timeline.log").exists()


def test_g8_restores_one_even_when_the_second_target_never_gets_healthy(tmp_path, monkeypatch):
    c, ecs = g8_ctx(tmp_path, monkeypatch, [1])
    with pytest.raises(pc.Fail, match="not healthy"):
        pc.t_scenario_e(c)
    assert ecs.desired == [2, 1]


def test_token_check_reads_cloudwatch_on_aws(tmp_path):
    logs = Logs([{"events": [{"timestamp": 1, "message": '{"event": "grader_url_rejected", "path": "/g/***"}'}]}])
    assert "absent" in pc.t_token_not_logged(ctx(tmp_path, aws=target(logs=logs)))
    leak = Logs([{"events": [{"timestamp": 1, "message": "GET /g/tok/v1/chat /g/***"}]}])
    with pytest.raises(pc.Fail, match="appears"):
        pc.t_token_not_logged(ctx(tmp_path, aws=target(logs=leak)))
