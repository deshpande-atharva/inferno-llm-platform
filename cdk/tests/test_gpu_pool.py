"""Phase 6: the smart pool on GPU (synth only), model pools wiring and the
healthy-target admission permission. No AWS calls."""

import importlib.util
import os
import sys

import pytest

cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Match, Template  # noqa: E402


def _load_stack_module():
    cdk_dir = os.path.join(os.path.dirname(__file__), "..")
    sys.path.insert(0, cdk_dir)
    try:
        spec = importlib.util.spec_from_file_location("inferno_cdk_stack_gpu", os.path.join(cdk_dir, "stack.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(cdk_dir)
    return module


stack = _load_stack_module()


def synth(**context) -> Template:
    app = cdk.App(context={"model_bucket": "test-bucket", "model_key": "m.gguf", "web_enabled": "false", **context})
    return Template.from_stack(stack.LlmServingStack(app, "TestStack"))


@pytest.fixture(scope="module")
def cpu_only() -> Template:
    return synth()


@pytest.fixture(scope="module")
def gpu() -> Template:
    return synth(gpu_enabled="true")


def gateway_env(template: Template) -> dict:
    for task in template.find_resources("AWS::ECS::TaskDefinition").values():
        for c in task["Properties"]["ContainerDefinitions"]:
            if c["Name"] == "Gateway":
                return {e["Name"]: e["Value"] for e in c["Environment"]}
    raise AssertionError("no gateway container")


def gpu_task(template: Template) -> dict:
    tasks = [t for t in template.find_resources("AWS::ECS::TaskDefinition").values()
             if t["Properties"].get("RequiresCompatibilities") == ["MANAGED_INSTANCES"]]
    assert len(tasks) == 1
    return tasks[0]["Properties"]


# ------------------------------------------------------------- without GPU
def test_no_gpu_resources_by_default(cpu_only):
    cpu_only.resource_count_is("AWS::ECS::CapacityProvider", 0)
    cpu_only.resource_count_is("AWS::ElasticLoadBalancingV2::ListenerRule", 0)
    cpu_only.resource_count_is("AWS::ECS::Service", 2)  # gateway + fast inference
    env = gateway_env(cpu_only)
    assert env["INFERENCE_URL_SMART"] == "" and env["TARGET_GROUP_ARN_SMART"] == ""
    assert env["GPU_FALLBACK"] == "cpu"  # smart requests are answered by fast


def test_gateway_counts_healthy_targets_with_read_only_permission(cpu_only):
    env = gateway_env(cpu_only)
    assert "Ref" in env["TARGET_GROUP_ARN_FAST"]  # the fast pool's target group
    assert env["ADMISSION_TARGETS_REFRESH_S"] == "30"
    statements = [s for p in cpu_only.find_resources("AWS::IAM::Policy").values()
                  for s in p["Properties"]["PolicyDocument"]["Statement"]
                  if s.get("Sid") == "CountHealthyInferenceTargets"]
    assert statements == [{"Sid": "CountHealthyInferenceTargets", "Action": "elasticloadbalancing:DescribeTargetHealth",
                           "Effect": "Allow", "Resource": "*"}]


# ---------------------------------------------------------------- with GPU
def test_managed_instances_capacity_provider(gpu):
    gpu.has_resource_properties("AWS::ECS::CapacityProvider", {
        "ManagedInstancesProvider": {
            "InstanceLaunchTemplate": {
                "CapacityOptionType": "ON_DEMAND",
                "InstanceRequirements": {
                    "AllowedInstanceTypes": ["g4dn.xlarge"],
                    "AcceleratorCount": {"Min": 1},
                    # Required by ECS when AcceleratorCount.Min > 0 (first AWS deploy failed without it).
                    "AcceleratorTypes": ["gpu"],
                    "AcceleratorManufacturers": ["nvidia"],
                    "VCpuCount": {"Min": 4},
                    "MemoryMiB": {"Min": 16384},
                },
                "StorageConfiguration": {"StorageSizeGiB": 60},
            },
        },
    })


def test_gpu_task_one_gpu_after_the_model_fetch(gpu):
    task = gpu_task(gpu)
    assert task["NetworkMode"] == "awsvpc"
    containers = {c["Name"]: c for c in task["ContainerDefinitions"]}
    server, fetcher = containers["InferenceGpu"], containers["ModelFetcher"]
    assert server["ResourceRequirements"] == [{"Type": "GPU", "Value": "1"}]
    assert server["DependsOn"] == [{"ContainerName": "ModelFetcher", "Condition": "SUCCESS"}]
    env = {e["Name"]: e["Value"] for e in server["Environment"]}
    assert (env["LLAMA_N_GPU_LAYERS"], env["LLAMA_PARALLEL"], env["LLAMA_CTX"]) == ("99", "4", "16384")
    fetch_env = {e["Name"]: e["Value"] for e in fetcher["Environment"]}
    assert fetch_env["MODEL_KEY"] == "models/Qwen3.5-9B-Q4_K_M.gguf"  # default model_key_smart=9b


def test_gpu_service_runs_on_the_capacity_provider(gpu):
    gpu.has_resource_properties("AWS::ECS::Service", {
        "CapacityProviderStrategy": [{"CapacityProvider": Match.any_value(), "Weight": 1}],
        "HealthCheckGracePeriodSeconds": 600,
    })


def test_listener_rule_routes_the_header_to_the_gpu_pool(gpu):
    gpu.has_resource_properties("AWS::ElasticLoadBalancingV2::ListenerRule", {
        "Priority": 10,
        "Conditions": [{"Field": "http-header",
                        "HttpHeaderConfig": {"HttpHeaderName": "X-Model-Pool", "Values": ["smart"]}}],
    })
    # The 8080 listener itself is unchanged: explicit HTTP (course convention).
    gpu.has_resource_properties("AWS::ElasticLoadBalancingV2::Listener", {"Port": 8080, "Protocol": "HTTP"})


def test_gateway_gets_the_smart_pool(gpu):
    env = gateway_env(gpu)
    assert env["INFERENCE_URL_SMART"] != "" and "Ref" in env["TARGET_GROUP_ARN_SMART"]
    assert (env["INFERENCE_SLOTS_SMART"], env["INFERENCE_CTX_SMART"]) == ("4", "16384")


def test_spot_and_other_instance_types():
    t = synth(gpu_enabled="true", gpu_capacity="spot", gpu_instance_type="g6e.xlarge", model_key_smart="35b-a3b")
    t.has_resource_properties("AWS::ECS::CapacityProvider", {"ManagedInstancesProvider": {"InstanceLaunchTemplate": {
        "CapacityOptionType": "SPOT",
        "InstanceRequirements": Match.object_like(
            {"AllowedInstanceTypes": ["g6e.xlarge"], "MemoryMiB": {"Min": 32768}}),
    }}})


# ------------------------------------------------------- model vs GPU check
@pytest.mark.parametrize("model,instance,fits", [
    ("4b", "g4dn.xlarge", True), ("9b", "g4dn.xlarge", True), ("9b", "g5.xlarge", True),
    ("35b-a3b", "g4dn.xlarge", False), ("35b-a3b", "g5.xlarge", False), ("35b-a3b", "g6e.xlarge", True),
])
def test_smart_model_must_fit_the_gpu(model, instance, fits):
    if fits:
        plan = stack.smart_model_plan(model, instance, 60)
        assert plan["vram_needed_gb"] <= plan["vram_gib"]
    else:
        with pytest.raises(ValueError, match="g6e.xlarge"):
            stack.smart_model_plan(model, instance, 60)


def test_plan_rejects_bad_values():
    with pytest.raises(ValueError, match="gpu_instance_type"):
        stack.smart_model_plan("9b", "p5.48xlarge", 60)
    with pytest.raises(ValueError, match="model_key_smart"):
        stack.smart_model_plan("70b", "g6e.xlarge", 60)
    with pytest.raises(ValueError, match="model_size_gb_smart"):
        stack.smart_model_plan("models/custom.gguf", "g5.xlarge", 60)
    assert stack.smart_model_plan("models/custom.gguf", "g5.xlarge", 60, size_gb=8.0)["key"] == "models/custom.gguf"
    with pytest.raises(ValueError, match="gpu_storage_gib"):
        stack.smart_model_plan("35b-a3b", "g6e.xlarge", 30)


def test_synth_refuses_a_model_that_does_not_fit():
    with pytest.raises(Exception, match="needs ~26"):
        synth(gpu_enabled="true", model_key_smart="35b-a3b")  # default g4dn.xlarge


def test_gpu_service_dir_is_explicit():
    assert stack.SERVICE_DIRS["InferenceGpu"] == "inference_gpu"
    root = os.path.join(os.path.dirname(__file__), "..", "..", "services", "inference_gpu", "Dockerfile")
    assert os.path.exists(root)
