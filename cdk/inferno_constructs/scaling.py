"""Phase 6: autoscaling for an inference pool (fast on Fargate, smart on GPU).

Scale OUT on RequestsQueued (Maximum, the pool's Pool dimension): a request
waiting inside llama-server for a slot means every slot is busy. With
per-pool admission (slots x healthy targets + admission_queue_buffer) the
queue can only hold up to the buffer, so a threshold of 1 queued request is
the earliest honest signal; larger queues add 2 tasks at once.

Scale IN on SlotsBusy (Maximum) at or below scale_in_slots_busy for
scale_in_minutes: "queue empty" is NOT a scale-in signal (the queue is also
empty while every slot is busy), so scale-in watches the slots themselves
and waits long enough to ride out gaps between bursts.

Both metrics are gauges the gateway polls from llama-server /metrics through
the internal ALB, so each sample is ONE task's view; Maximum over the minute
across every gateway's samples is the busiest task seen. Good enough to
detect "all slots busy somewhere"; Phase 9 checks it against the per-target
ALB metrics.

New tasks only count for admission once their target is HEALTHY (gateway
app/capacity.py), i.e. after the model is loaded (Scenario E), so a
scale-out never over-admits while the new task is still loading.

GPU scale-to-zero: a scheduled action sets min = max = 0 (gpu_schedule_down)
and restores them (gpu_schedule_up). At zero, smart requests follow
gpu_fallback (cpu: fast answers, the badge says "Smart unavailable").
"""

from aws_cdk import Duration, aws_applicationautoscaling as appscaling, aws_cloudwatch as cw, aws_ecs as ecs


def pool_metric(namespace: str, name: str, pool: str, stat: str = "Maximum") -> cw.Metric:
    return cw.Metric(namespace=namespace, metric_name=name,
                     dimensions_map={"Service": "gateway", "Pool": pool},
                     statistic=stat, period=Duration.minutes(1))


def add_pool_scaling(
    service: ecs.BaseService,
    *,
    namespace: str,
    pool: str,
    min_count: int,
    max_count: int,
    scale_out_queued: int,
    scale_in_slots_busy: int,
    scale_out_cooldown_s: int,
    scale_in_cooldown_s: int,
    scale_in_minutes: int,
    desired_count: int,
) -> ecs.ScalableTaskCount:
    if not 0 <= min_count <= max_count:
        raise ValueError("{} pool: need 0 <= min_count ({}) <= max_count ({})".format(pool, min_count, max_count))
    if not min_count <= desired_count <= max_count:
        # Autoscaling would silently clamp it; say so at synth instead.
        raise ValueError("{} pool: the deploy count ({}) must be within min ({}) .. max ({}); "
                         "set the min/max counts or -c inference_autoscaling=false"
                         .format(pool, desired_count, min_count, max_count))
    if scale_in_minutes < 1:
        raise ValueError("scale_in_minutes must be >= 1")
    if scale_out_queued < 1:
        raise ValueError("scale_out_queued must be >= 1")
    scaling = service.auto_scale_task_count(min_capacity=min_count, max_capacity=max_count)
    scaling.scale_on_metric(
        "QueuedScaleOut",
        metric=pool_metric(namespace, "RequestsQueued", pool),
        scaling_steps=[
            appscaling.ScalingInterval(upper=scale_out_queued, change=0),
            appscaling.ScalingInterval(lower=scale_out_queued, upper=scale_out_queued * 3, change=+1),
            appscaling.ScalingInterval(lower=scale_out_queued * 3, change=+2),
        ],
        adjustment_type=appscaling.AdjustmentType.CHANGE_IN_CAPACITY,
        cooldown=Duration.seconds(scale_out_cooldown_s),
        evaluation_periods=2,  # 2 of 2 minutes: one spike does not buy a task
        datapoints_to_alarm=2,
    )
    scaling.scale_on_metric(
        "SlotsScaleIn",
        metric=pool_metric(namespace, "SlotsBusy", pool),
        scaling_steps=[
            appscaling.ScalingInterval(upper=scale_in_slots_busy + 0.5, change=-1),
            appscaling.ScalingInterval(lower=scale_in_slots_busy + 0.5, change=0),
        ],
        adjustment_type=appscaling.AdjustmentType.CHANGE_IN_CAPACITY,
        cooldown=Duration.seconds(scale_in_cooldown_s),
        evaluation_periods=scale_in_minutes,
        datapoints_to_alarm=scale_in_minutes,
    )
    return scaling


def add_scale_to_zero(scaling: ecs.ScalableTaskCount, *, down_cron: str, up_cron: str,
                      min_count: int, max_count: int) -> None:
    """Cron expressions in UTC, e.g. cron(0 4 * * ? *). Empty = no schedule."""
    if not down_cron and not up_cron:
        return
    if not (down_cron and up_cron):
        raise ValueError("gpu_schedule_down and gpu_schedule_up go together (both or neither)")
    scaling.scale_on_schedule("ScaleToZero", schedule=appscaling.Schedule.expression(down_cron),
                              min_capacity=0, max_capacity=0)
    scaling.scale_on_schedule("ScaleBackUp", schedule=appscaling.Schedule.expression(up_cron),
                              min_capacity=min_count, max_capacity=max_count)
