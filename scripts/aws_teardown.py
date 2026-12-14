"""Forced teardown for a destroy stuck on an ECS service (scripts/aws_up.sh unstick).

Seen in the AWS rehearsal 2026-12-14: `cdk destroy` timed out (DELETE_FAILED) on the GPU
pool's ECS service. The service sat in DRAINING with 0 tasks because its ECS Managed
Instances container instance stayed ACTIVE with agentConnected=false, and the g4dn host
kept running (and billing). Force-deregistering that container instance was enough:
the service went INACTIVE and ECS terminated the host.

  scripts/aws_up.sh unstick                 # read-only: prints the facts and the plan
  scripts/aws_up.sh unstick --apply         # runs the plan step by step (AWS CHANGES)
  then: cd cdk && cdk destroy LlmServingStack --force

The plan, in this order, each step only if the previous one did not clear it:
  1. deregister-container-instance --force for every container instance in the STACK's
     cluster whose agent is disconnected,
  2. delete-service --force for every stack service still DRAINING (after --wait-s),
  3. terminate-instances for every EC2 instance still running whose aws:ecs:clusterName
     tag is the stack's cluster (ECS Managed Instances may refuse; that is reported).
Ownership guard: an instance whose clusterName tag is not the stack's cluster is never
touched (the whole run stops). Nothing outside the stack's cluster is changed.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

STACK_NAME = "LlmServingStack"
REGION = "us-east-1"


@dataclass
class Facts:
    stack_status: str
    cluster: str  # physical name of the stack's AWS::ECS::Cluster
    services: dict[str, str] = field(default_factory=dict)  # service name -> ECS status
    container_instances: list[dict[str, Any]] = field(default_factory=list)
    # {arn, ec2: instance id, status, agent: bool}
    instances: dict[str, dict[str, str]] = field(default_factory=dict)  # id -> {state, cluster_tag}


class NotOurs(Exception):
    """An instance in the plan does not carry the stack's cluster tag."""


def ownership_problems(f: Facts) -> list[str]:
    out = []
    for ci in f.container_instances:
        inst = f.instances.get(ci["ec2"])
        if inst is not None and inst.get("cluster_tag") != f.cluster:
            out.append("{} has aws:ecs:clusterName {!r}, not {}".format(ci["ec2"], inst.get("cluster_tag"), f.cluster))
    return out


def step1(f: Facts) -> list[str]:
    """Container instances to force-deregister: the stack cluster's, agent disconnected."""
    return [ci["arn"] for ci in f.container_instances
            if ci["status"] in ("ACTIVE", "DRAINING") and not ci["agent"]]


def step2(f: Facts) -> list[str]:
    return sorted(name for name, status in f.services.items() if status == "DRAINING")


def step3(f: Facts) -> list[str]:
    live = ("pending", "running", "stopping", "stopped")
    return sorted(i for i, v in f.instances.items() if v.get("cluster_tag") == f.cluster and v.get("state") in live)


def plan_text(f: Facts) -> list[str]:
    lines = ["stack {} {}; cluster {}".format(STACK_NAME, f.stack_status, f.cluster)]
    lines += ["  service {} {}".format(n, s) for n, s in sorted(f.services.items())]
    lines += ["  container instance {} {} {} agentConnected={}".format(
        ci["arn"].rsplit("/", 1)[-1], ci["ec2"], ci["status"], ci["agent"]) for ci in f.container_instances]
    lines += ["  ec2 {} {} clusterName={}".format(i, v.get("state"), v.get("cluster_tag"))
              for i, v in sorted(f.instances.items())]
    lines.append("plan:")
    lines.append("  1. deregister --force: {}".format([a.rsplit("/", 1)[-1] for a in step1(f)] or "none"))
    lines.append("  2. delete-service --force if still DRAINING: {}".format(step2(f) or "none now"))
    lines.append("  3. terminate if still running: {}".format(step3(f) or "none now"))
    return lines


# --------------------------------------------------------------------------- AWS

class Aws:
    """The calls used (boto3 clients, lazily); tests pass a fake with the same methods."""

    def __init__(self, region: str = REGION) -> None:
        import boto3  # noqa: PLC0415

        self.cfn = boto3.client("cloudformation", region_name=region)
        self.ecs = boto3.client("ecs", region_name=region)
        self.ec2 = boto3.client("ec2", region_name=region)

    def facts(self, stack: str) -> Facts:
        status = self.cfn.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        res = self.cfn.list_stack_resources(StackName=stack)["StackResourceSummaries"]
        cluster = next(r["PhysicalResourceId"] for r in res if r["ResourceType"] == "AWS::ECS::Cluster")
        svc_arns = [r["PhysicalResourceId"] for r in res if r["ResourceType"] == "AWS::ECS::Service"
                    and r["ResourceStatus"] != "DELETE_COMPLETE"]
        services = {}
        if svc_arns:
            for s in self.ecs.describe_services(cluster=cluster, services=svc_arns)["services"]:
                services[s["serviceName"]] = s["status"]
        arns = self.ecs.list_container_instances(cluster=cluster)["containerInstanceArns"]
        cis = []
        if arns:
            for x in self.ecs.describe_container_instances(cluster=cluster, containerInstances=arns)[
                    "containerInstances"]:
                cis.append({"arn": x["containerInstanceArn"], "ec2": x["ec2InstanceId"], "status": x["status"],
                            "agent": bool(x.get("agentConnected"))})
        instances = {}
        flt = [{"Name": "tag:aws:ecs:clusterName", "Values": [cluster]}]
        by_tag = self.ec2.describe_instances(Filters=flt)["Reservations"]
        ids = [ci["ec2"] for ci in cis]
        by_id = self.ec2.describe_instances(InstanceIds=ids)["Reservations"] if ids else []
        for r in by_tag + by_id:
            for i in r["Instances"]:
                tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
                instances[i["InstanceId"]] = {"state": i["State"]["Name"],
                                              "cluster_tag": tags.get("aws:ecs:clusterName", "")}
        return Facts(status, cluster, services, cis, instances)

    def deregister(self, cluster: str, arn: str) -> None:
        self.ecs.deregister_container_instance(cluster=cluster, containerInstance=arn, force=True)

    def delete_service(self, cluster: str, name: str) -> None:
        self.ecs.delete_service(cluster=cluster, service=name, force=True)

    def terminate(self, instance_id: str) -> None:
        self.ec2.terminate_instances(InstanceIds=[instance_id])


def cleared(f: Facts) -> bool:
    return not step2(f) and not step3(f)


def apply(aws: Any, stack: str, wait_s: float, log: Callable[[str], None] = print,
          sleep: Callable[[float], None] = time.sleep, poll_s: float = 15.0, first: Facts | None = None) -> int:
    """first: facts already read (main printed them); the plan acts on exactly what was shown."""
    f = first or aws.facts(stack)
    bad = ownership_problems(f)
    if bad:
        for b in bad:
            log("STOP ownership: " + b)
        return 2

    def wait_until_cleared() -> Facts:
        waited, cur = 0.0, aws.facts(stack)
        while not cleared(cur) and waited < wait_s:
            sleep(poll_s)
            waited += poll_s
            cur = aws.facts(stack)
        return cur

    for arn in step1(f):
        log("1. deregister --force {}".format(arn.rsplit("/", 1)[-1]))
        aws.deregister(f.cluster, arn)
    f = wait_until_cleared()
    if cleared(f):
        log("cleared after step 1")
        return 0
    for name in step2(f):
        log("2. delete-service --force {}".format(name))
        aws.delete_service(f.cluster, name)
    f = wait_until_cleared()
    if cleared(f):
        log("cleared after step 2")
        return 0
    rc = 0
    for iid in step3(f):
        if f.instances[iid].get("cluster_tag") != f.cluster:  # re-checked right before the terminate
            log("STOP ownership: {} is not tagged with {}".format(iid, f.cluster))
            return 2
        log("3. terminate {}".format(iid))
        try:
            aws.terminate(iid)
        except Exception as exc:  # noqa: BLE001 (report any refusal, e.g. managed-instance protection)
            log("REFUSED terminate {}: {}".format(iid, exc))
            rc = 1
    return rc


def main(stack: str, do_apply: bool, wait_s: float) -> int:
    aws = Aws()
    f = aws.facts(stack)
    for line in plan_text(f):
        print(line)
    bad = ownership_problems(f)
    for b in bad:
        print("STOP ownership: " + b)
    if bad:
        return 2
    if not do_apply:
        print("(read-only: add --apply to run the plan; then: cd cdk && cdk destroy {} --force)".format(stack))
        return 0
    rc = apply(aws, stack, wait_s, first=f)
    print("next: cd cdk && cdk destroy {} --force".format(stack))
    return rc
