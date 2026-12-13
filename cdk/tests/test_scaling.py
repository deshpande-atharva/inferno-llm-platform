"""Phase 6: inference autoscaling (inferno_constructs/scaling.py), the GPU
scale-to-zero schedule and the per-pool dashboard. Synth only, no AWS calls."""

import importlib.util
import json
import os
import sys

import pytest

cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Match, Template  # noqa: E402


def _load_stack_module():
    # pytest runs with --import-mode=importlib: load stack.py by path, as test_gpu_pool does.
    cdk_dir = os.path.join(os.path.dirname(__file__), "..")
    sys.path.insert(0, cdk_dir)
    try:
        spec = importlib.util.spec_from_file_location("inferno_cdk_stack_scaling", os.path.join(cdk_dir, "stack.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(cdk_dir)
    return module


stack = _load_stack_module()


def synth(**context) -> Template:
    # Autoscaling is off by DEFAULT (conformance S8); these tests are about it on.
    app = cdk.App(context={"model_bucket": "test-bucket", "model_key": "m.gguf", "web_enabled": "false",
                           "auth_mode": "api_key", "inference_autoscaling": "true", **context})
    return Template.from_stack(stack.LlmServingStack(app, "TestStack"))

TARGET = "AWS::ApplicationAutoScaling::ScalableTarget"
POLICY = "AWS::ApplicationAutoScaling::ScalingPolicy"
ALARM = "AWS::CloudWatch::Alarm"


@pytest.fixture(scope="module")
def cpu_only() -> Template:
    return synth()


@pytest.fixture(scope="module")
def gpu() -> Template:
    return synth(gpu_enabled="true")


def alarms_on(template: Template, metric: str, pool: str) -> list[dict]:
    found = []
    for alarm in template.find_resources(ALARM).values():
        props = alarm["Properties"]
        dims = {d["Name"]: d["Value"] for d in props.get("Dimensions", [])}
        if props.get("MetricName") == metric and dims == {"Service": "gateway", "Pool": pool}:
            found.append(props)
    return found


def test_fast_pool_scales_between_min_and_max(cpu_only):
    cpu_only.resource_count_is(TARGET, 1)
    cpu_only.has_resource_properties(TARGET, {"MinCapacity": 1, "MaxCapacity": 3,
                                              "ScalableDimension": "ecs:service:DesiredCount"})
    cpu_only.resource_count_is(POLICY, 2)


def test_scale_out_on_queue_scale_in_on_slots(cpu_only):
    # The alarms read the [Service, Pool] metric the gateway really emits.
    out = alarms_on(cpu_only, "RequestsQueued", "fast")
    assert len(out) == 1
    assert out[0]["Threshold"] == 1 and out[0]["EvaluationPeriods"] == 2
    assert out[0]["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    inn = alarms_on(cpu_only, "SlotsBusy", "fast")
    assert len(inn) == 1
    assert inn[0]["Threshold"] == 1.5 and inn[0]["EvaluationPeriods"] == 15
    assert inn[0]["ComparisonOperator"] == "LessThanOrEqualToThreshold"


def test_scale_out_cooldown_covers_model_load(cpu_only):
    cooldowns = sorted(p["Properties"]["StepScalingPolicyConfiguration"].get("Cooldown")
                       for p in cpu_only.find_resources(POLICY).values())
    assert cooldowns == [300, 600]


def test_gpu_pool_scales_and_sleeps(gpu):
    gpu.resource_count_is(TARGET, 2)
    gpu.has_resource_properties(TARGET, {
        "MinCapacity": 1, "MaxCapacity": 2,
        "ScheduledActions": Match.array_with([
            Match.object_like({"Schedule": "cron(0 4 * * ? *)",
                               "ScalableTargetAction": {"MinCapacity": 0, "MaxCapacity": 0}}),
            Match.object_like({"Schedule": "cron(0 12 * * ? *)",
                               "ScalableTargetAction": {"MinCapacity": 1, "MaxCapacity": 2}}),
        ]),
    })
    assert len(alarms_on(gpu, "RequestsQueued", "smart")) == 1


def test_gpu_schedule_off_when_empty():
    t = synth(gpu_enabled="true", gpu_schedule_down="", gpu_schedule_up="")
    for target in t.find_resources(TARGET).values():
        assert "ScheduledActions" not in target["Properties"]


def test_gpu_schedule_needs_both_ends():
    with pytest.raises(ValueError, match="both or neither"):
        synth(gpu_enabled="true", gpu_schedule_up="")


def test_autoscaling_is_off_by_default():
    """The professor's original deploy A / B pass only their own -c: they must get fixed capacity."""
    assert stack.DEFAULTS["inference_autoscaling"] == "false"
    app = cdk.App(context={"model_bucket": "test-bucket", "model_key": "m.gguf", "web_enabled": "false",
                           "auth_mode": "api_key", "gpu_enabled": "true"})
    t = Template.from_stack(stack.LlmServingStack(app, "TestStack"))
    t.resource_count_is(TARGET, 0)  # no target = no step scaling and no scale-to-zero schedule


def test_autoscaling_off_pins_capacity():
    """Break scenarios A and B deploy with this: fixed capacity, no scaling alarms.
    The GPU billing guard (GpuIdleHostAlarm) stays: it changes no capacity, and a
    manual scale to 0 needs it as much as the schedule does."""
    t = synth(inference_autoscaling="false", gpu_enabled="true")
    t.resource_count_is(TARGET, 0)  # no target = no step scaling and no scale-to-zero schedule
    t.resource_count_is(POLICY, 0)
    assert [k for k in t.find_resources(ALARM)] == [
        k for k in t.find_resources(ALARM) if k.startswith("GpuIdleHostAlarm")] != []


def test_deploy_count_must_be_inside_min_max():
    with pytest.raises(ValueError, match="deploy count"):
        synth(inference_count="4")
    synth(inference_count="4", inference_autoscaling="false")  # fixed 4 is fine


def test_gateway_admission_floor_follows_autoscaling(cpu_only):
    def env(template):
        for td in template.find_resources("AWS::ECS::TaskDefinition").values():
            for c in td["Properties"]["ContainerDefinitions"]:
                values = {e["Name"]: e["Value"] for e in c.get("Environment", [])}
                if "INFERENCE_MIN_COUNT" in values:
                    return values
        raise AssertionError("gateway env not found")

    assert env(cpu_only)["INFERENCE_MIN_COUNT"] == "1"
    fixed = env(synth(inference_autoscaling="false", inference_count="2", inference_min_count="1"))
    assert fixed["INFERENCE_MIN_COUNT"] == "2"  # fixed count: the floor is the count


def _dashboard_body(template: Template) -> str:
    (dash,) = template.find_resources("AWS::CloudWatch::Dashboard").values()
    return json.dumps(dash["Properties"]["DashboardBody"])


def test_dashboard_plots_each_pool(cpu_only, gpu):
    def slots(pool):
        # Dimensions render sorted by name: Pool before Service.
        return '\\"SlotsBusy\\",\\"Pool\\",\\"{}\\",\\"Service\\",\\"gateway\\"'.format(pool)

    cpu_body = _dashboard_body(cpu_only)
    assert slots("fast") in cpu_body and slots("smart") not in cpu_body
    # Fallbacks are plotted even CPU-only: an API client asking for smart gets not_configured.
    assert "PoolFallbacks" in cpu_body
    body = _dashboard_body(gpu)
    for text in (slots("smart"), "HealthyTargets", "RunningTaskCount"):
        assert text in body


def test_scaling_defaults_are_specs():
    for key in ("inference_autoscaling", "inference_min_count", "inference_max_count",
                "inference_min_count_smart", "inference_max_count_smart", "scale_out_queued",
                "scale_in_slots_busy", "scale_in_minutes", "scale_out_cooldown_s",
                "scale_in_cooldown_s", "gpu_schedule_down", "gpu_schedule_up"):
        assert key in stack.DEFAULTS


def test_grading_profile_is_fixed_capacity_with_one_gpu_task():
    """scripts/aws_profiles.py grading: 1 fast + 1 smart task, no autoscaling, no scale-to-zero."""
    t = synth(inference_autoscaling="false", gpu_enabled="true", inference_count="1", inference_count_smart="1")
    t.resource_count_is(TARGET, 0)
    counts = sorted(s["Properties"].get("DesiredCount") for s in t.find_resources("AWS::ECS::Service").values())
    assert counts.count(1) >= 2  # fast inference + smart (GPU); the gateway is 1 too by default
    assert "SmartServiceName" in t.to_json()["Outputs"]
