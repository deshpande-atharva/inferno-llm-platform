"""Admission capacity that follows autoscaling (Phase 6).

Phase 3a admits slots x inference_count + buffer requests per pool. With
autoscaling the task count moves, so on AWS the gateway counts the pool's
HEALTHY targets in its target group (elbv2 DescribeTargetHealth) every
admission_targets_refresh_s and sets the pool's admission limit to

    slots x healthy_targets + admission_queue_buffer     (0 when no target is healthy)

Why healthy targets and not ECS runningCount: a task is RUNNING while
llama-server is still loading the model (Break Scenario E, cold start: minutes
for the 9B GGUF from S3). The ALB does not route to it until its health check
passes, so admitting for it would only queue requests on the tasks that are
already serving. Healthy = actually able to take a request now.

No healthy target (the GPU service scaled to zero, or every task loading):
limit 0, the pool is "full", and gpu_fallback decides (cpu: fast answers).

When the lookup fails (throttled, no permission, endpoint unreachable), the
limit falls back to the pool's MIN task count: under-admitting only costs some
429s that a retry absorbs; over-admitting rebuilds Scenario A's hidden queue.

Locally there is no target group (TARGET_GROUP_ARN_* empty): the static
inference_count applies and nothing is polled.

The gateway role needs exactly elasticloadbalancing:DescribeTargetHealth
(cdk/stack.py grants it; DescribeTargetHealth supports no resource-level
restriction, so the statement's resource is "*").
"""

from collections.abc import Callable
from functools import partial
from typing import Any

import anyio
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.metrics import Metrics, log

CAPACITY_ERRORS = (BotoCoreError, ClientError)


def make_elbv2_client(region: str, timeout_ms: int = 2000):
    seconds = timeout_ms / 1000
    return boto3.client("elbv2", region_name=region, config=Config(
        connect_timeout=seconds, read_timeout=seconds, retries={"max_attempts": 1, "mode": "standard"}))


def limit_for(slots: int, targets: int, queue_buffer: int) -> int:
    """No target able to serve -> no queue either (every request would 503)."""
    return slots * targets + queue_buffer if targets > 0 else 0


class TargetHealthCapacity:
    """Counts the healthy targets of one target group."""

    def __init__(self, client: Any, target_group_arn: str,
                 to_thread: Callable[..., Any] = anyio.to_thread.run_sync):
        self.client = client
        self.arn = target_group_arn
        self._to_thread = to_thread

    async def healthy_targets(self) -> int:
        resp = await self._to_thread(partial(self.client.describe_target_health, TargetGroupArn=self.arn))
        return sum(1 for d in resp.get("TargetHealthDescriptions", [])
                   if (d.get("TargetHealth") or {}).get("State") == "healthy")


class PoolCapacity:
    """Keeps one pool's admission limit in step with its healthy targets."""

    def __init__(self, pool, source: TargetHealthCapacity, min_count: int, metrics: Metrics | None = None):
        self.pool = pool
        self.source = source
        self.min_count = min_count
        self.metrics = metrics
        self.targets: int | None = None  # last count used (None = the min-count fallback)
        # Until the first lookup: the safe floor.
        self.apply(min_count, "startup")

    def apply(self, targets: int, source: str) -> None:
        spec = self.pool.spec
        limit = limit_for(spec.slots, targets, spec.queue_buffer)
        if limit != self.pool.admission.limit:
            log(event="pool_capacity", pool=self.pool.name, targets=targets, source=source,
                limit=limit, was=self.pool.admission.limit)
        self.pool.admission.set_limit(limit)

    async def refresh(self) -> int:
        """One lookup; returns the admission limit now in force."""
        try:
            targets = await self.source.healthy_targets()
        except CAPACITY_ERRORS as exc:
            log(event="pool_capacity_failed", pool=self.pool.name, error=type(exc).__name__,
                fallback_targets=self.min_count)
            if self.metrics is not None:
                self.metrics.emit_dims({"Pool": self.pool.name}, CapacityLookupFailures=1)
            self.targets = None
            self.apply(self.min_count, "min_count")
            return self.pool.admission.limit
        self.targets = targets
        if self.metrics is not None:
            self.metrics.emit_dims({"Pool": self.pool.name}, HealthyTargets=targets)
        self.apply(targets, "target_health")
        return self.pool.admission.limit
