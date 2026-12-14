"""Forced teardown (aws_up.sh unstick): plan, ownership guard, step order (fake AWS)."""

import pytest
from _load import load

td = load("aws_teardown")
ap = load("aws_profiles")

CLUSTER = "LlmServingStack-Cluster-X"
ARN = "arn:aws:ecs:us-east-1:1:container-instance/{}/ci1".format(CLUSTER)


def stuck(**over):
    base = dict(stack_status="DELETE_FAILED", cluster=CLUSTER, services={"GpuSvc": "DRAINING"},
                container_instances=[{"arn": ARN, "ec2": "i-1", "status": "ACTIVE", "agent": False}],
                instances={"i-1": {"state": "running", "cluster_tag": CLUSTER}})
    base.update(over)
    return td.Facts(**base)


GONE = td.Facts("DELETE_IN_PROGRESS", CLUSTER, {"GpuSvc": "INACTIVE"}, [],
                {"i-1": {"state": "shutting-down", "cluster_tag": CLUSTER}})


class FakeAws:
    """facts() returns the next snapshot each call (the last one repeats); records calls."""

    def __init__(self, *snapshots, refuse_terminate=False):
        self.snapshots, self.calls, self.refuse = list(snapshots), [], refuse_terminate

    def facts(self, stack):
        return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]

    def deregister(self, cluster, arn):
        self.calls.append(("deregister", cluster, arn))

    def delete_service(self, cluster, name):
        self.calls.append(("delete_service", cluster, name))

    def terminate(self, iid):
        self.calls.append(("terminate", iid))
        if self.refuse:
            raise RuntimeError("UnauthorizedOperation: managed instance")


def run(aws, wait_s=30):
    logs = []
    rc = td.apply(aws, "LlmServingStack", wait_s, log=logs.append, sleep=lambda s: None, poll_s=15)
    return rc, logs


def test_plan_targets_only_the_disconnected_instance_and_draining_service():
    f = stuck()
    assert td.step1(f) == [ARN] and td.step2(f) == ["GpuSvc"] and td.step3(f) == ["i-1"]
    assert td.step1(stuck(container_instances=[{"arn": ARN, "ec2": "i-1", "status": "ACTIVE", "agent": True}])) == []
    text = "\n".join(td.plan_text(f))
    assert "agentConnected=False" in text and "1. deregister --force: ['ci1']" in text


def test_step1_is_enough_when_the_service_clears():
    # The rehearsal: deregister -> service INACTIVE, host shutting-down.
    aws = FakeAws(stuck(), GONE)
    rc, logs = run(aws)
    assert rc == 0 and aws.calls == [("deregister", CLUSTER, ARN)]
    assert logs[-1] == "cleared after step 1"


def test_step2_then_step3_in_order_when_still_stuck():
    still = stuck()
    no_svc = stuck(services={"GpuSvc": "INACTIVE"}, container_instances=[])
    aws = FakeAws(still, still, still, still, no_svc, no_svc, no_svc)
    rc, _ = run(aws)
    assert rc == 0
    assert [c[0] for c in aws.calls] == ["deregister", "delete_service", "terminate"]
    assert aws.calls[2] == ("terminate", "i-1")


def test_terminate_refusal_is_reported_not_hidden():
    still = stuck()
    no_svc = stuck(services={"GpuSvc": "INACTIVE"}, container_instances=[])
    aws = FakeAws(still, still, still, still, no_svc, no_svc, no_svc, refuse_terminate=True)
    rc, logs = run(aws)
    assert rc == 1 and any(line.startswith("REFUSED terminate i-1") for line in logs)


def test_an_instance_of_another_cluster_is_never_touched():
    other = stuck(instances={"i-1": {"state": "running", "cluster_tag": "SomeOtherCluster"}})
    assert td.ownership_problems(other)
    aws = FakeAws(other)
    rc, logs = run(aws)
    assert rc == 2 and aws.calls == [] and logs[0].startswith("STOP ownership")
    # step 3 never picks an untagged / foreign instance either
    assert td.step3(td.Facts("X", CLUSTER, {}, [], {"i-9": {"state": "running", "cluster_tag": ""}})) == []


def test_unstick_is_read_only_without_apply(monkeypatch, capsys):
    fake = FakeAws(stuck())
    monkeypatch.setattr(td, "Aws", lambda: fake)
    monkeypatch.setitem(__import__("sys").modules, "aws_teardown", td)
    assert ap.main(["unstick"]) == 0
    assert fake.calls == []
    assert "read-only" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["unstick", "--apply", "--wait-s", "0"]])
def test_unstick_apply_runs_the_plan(monkeypatch, capsys, argv):
    fake = FakeAws(stuck(), GONE)
    monkeypatch.setattr(td, "Aws", lambda: fake)
    monkeypatch.setitem(__import__("sys").modules, "aws_teardown", td)
    assert ap.main(argv) == 0
    assert fake.calls == [("deregister", CLUSTER, ARN)]
    assert "cdk destroy LlmServingStack --force" in capsys.readouterr().out
