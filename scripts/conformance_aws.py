"""AWS mode of the professor conformance suite (scripts/professor_conformance.py --aws).

Locally the suite reads `docker compose logs` and reconfigures the stack itself. On AWS:
  - logs come from CloudWatch Logs (FilterLogEvents on the log group the ECS task
    definition names; read-only),
  - the stack is never reconfigured by the suite: deploys go through scripts/aws_up.sh,
    and the suite only CHECKS that the deployed settings match the test's scenario,
  - G8 (Scenario E, the original's manual steps) changes the fast service's desired
    count to 2 and back to 1. That is the only AWS change, and it runs only with
    --allow-aws-changes.

boto3 is imported lazily so the local suite and its tests never need AWS.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

STACK_NAME = "LlmServingStack"


def region() -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"


@dataclass
class AwsTarget:
    """Names of the deployed stack, resolved once (read-only calls)."""

    cluster: str
    gateway_service: str
    inference_service: str
    gateway_log_group: str
    inference_log_group: str
    fast_target_group: str
    public_alb_arn: str
    alb_dns: str = ""
    region: str = field(default_factory=region)
    clients: dict[str, Any] = field(default_factory=dict, repr=False)

    def client(self, name: str) -> Any:
        if name not in self.clients:
            import boto3  # noqa: PLC0415

            self.clients[name] = boto3.client(name, region_name=self.region)
        return self.clients[name]


def _log_group(ecs: Any, task_definition: str, container: str | None) -> str:
    defs = ecs.describe_task_definition(taskDefinition=task_definition)["taskDefinition"]["containerDefinitions"]
    for c in defs:
        if container is None or c["name"] == container:
            group = c.get("logConfiguration", {}).get("options", {}).get("awslogs-group")
            if group:
                return group
    raise KeyError("no awslogs-group for {} in {}".format(container, task_definition))


def resolve(stack: str = STACK_NAME, clients: dict[str, Any] | None = None) -> AwsTarget:
    """Read the stack outputs, the services' task definitions and target groups."""
    probe = AwsTarget("", "", "", "", "", "", "", clients=dict(clients or {}))
    cfn, ecs, elb = probe.client("cloudformation"), probe.client("ecs"), probe.client("elbv2")
    outputs = {o["OutputKey"]: o["OutputValue"]
               for o in cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])}
    cluster = outputs["ClusterName"]
    gw, inf = outputs["GatewayServiceName"], outputs["InferenceServiceName"]
    services = {s["serviceName"]: s for s in ecs.describe_services(cluster=cluster, services=[gw, inf])["services"]}
    gw_svc = services[gw.rsplit("/", 1)[-1]]
    inf_svc = services[inf.rsplit("/", 1)[-1]]
    dns = outputs["PublicAlbDns"]
    albs = elb.describe_load_balancers()["LoadBalancers"]
    alb_arn = next(lb["LoadBalancerArn"] for lb in albs if lb["DNSName"] == dns)
    return AwsTarget(
        cluster=cluster, gateway_service=gw_svc["serviceName"], inference_service=inf_svc["serviceName"],
        gateway_log_group=_log_group(ecs, gw_svc["taskDefinition"], "Gateway"),
        inference_log_group=_log_group(ecs, inf_svc["taskDefinition"], None),
        fast_target_group=inf_svc["loadBalancers"][0]["targetGroupArn"],
        public_alb_arn=alb_arn, alb_dns=dns, clients=probe.clients)


def log_text(aws: AwsTarget, group: str, since: float, until: float, prefix: str | None = None,
             pattern: str | None = None) -> str:
    """Every log message of `group` between two epoch times (seconds), oldest first."""
    logs = aws.client("logs")
    kwargs: dict[str, Any] = {"logGroupName": group, "startTime": int(since * 1000), "endTime": int(until * 1000)}
    if prefix:
        kwargs["logStreamNamePrefix"] = prefix
    if pattern:
        kwargs["filterPattern"] = pattern
    events = []
    for page in logs.get_paginator("filter_log_events").paginate(**kwargs):
        events.extend(page.get("events", []))
    events.sort(key=lambda e: (e["timestamp"], e.get("eventId", "")))
    return "\n".join(e["message"] for e in events)


def wait_for_logs(aws: AwsTarget, group: str, since: float, until: float, ready: Callable[[str], bool],
                  timeout_s: float = 90.0, every_s: float = 10.0, sleep: Callable[[float], None] = time.sleep
                  ) -> str:
    """CloudWatch ingestion lags a few seconds: poll until `ready(text)` or the timeout."""
    deadline = time.monotonic() + timeout_s
    while True:
        text = log_text(aws, group, since, until)
        if ready(text) or time.monotonic() >= deadline:
            return text
        sleep(every_s)


def alb_idle_timeout(aws: AwsTarget) -> int:
    attrs = aws.client("elbv2").describe_load_balancer_attributes(LoadBalancerArn=aws.public_alb_arn)["Attributes"]
    return int(next(a["Value"] for a in attrs if a["Key"] == "idle_timeout.timeout_seconds"))


def healthy_targets(aws: AwsTarget) -> int:
    desc = aws.client("elbv2").describe_target_health(TargetGroupArn=aws.fast_target_group)
    return sum(1 for t in desc["TargetHealthDescriptions"] if t["TargetHealth"]["State"] == "healthy")


def set_desired(aws: AwsTarget, count: int) -> None:
    """AWS CHANGE: the original Scenario E step `aws ecs update-service --desired-count N`."""
    aws.client("ecs").update_service(cluster=aws.cluster, service=aws.inference_service, desiredCount=count)


def wait_healthy(aws: AwsTarget, want: int, timeout_s: float, every_s: float = 10.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic
                 ) -> tuple[bool, float, list[tuple[float, int]]]:
    """Poll the fast target group until `want` targets are healthy: (reached, seconds, samples)."""
    start = clock()
    samples: list[tuple[float, int]] = []
    while True:
        n = healthy_targets(aws)
        elapsed = clock() - start
        samples.append((round(elapsed, 1), n))
        if n >= want:
            return True, elapsed, samples
        if elapsed >= timeout_s:
            return False, elapsed, samples
        sleep(every_s)
