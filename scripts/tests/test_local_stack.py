"""Tests for scripts/local_stack.py."""

import pytest
from _load import load

local_stack = load("local_stack")


def test_detect_machine_env_wins():
    assert local_stack.detect_machine({"MACHINE": "Mac"}, system="Linux") == "mac"
    assert local_stack.detect_machine({"MACHINE": "windows"}, system="Darwin") == "windows"


def test_detect_machine_from_platform():
    assert local_stack.detect_machine({}, system="Darwin") == "mac"
    assert local_stack.detect_machine({}, system="Linux") == "windows"


def test_detect_machine_rejects_unknown():
    with pytest.raises(ValueError):
        local_stack.detect_machine({"MACHINE": "linux"})


def test_windows_args_use_override_and_full_profile(tmp_path):
    args = local_stack.compose_args("windows", root=tmp_path)
    assert args[:6] == ["-f", "docker-compose.yml", "-f", "docker-compose.windows.yml", "--profile", "full"]
    # no .env.local yet -> the committed example
    assert args[-2:] == ["--env-file", ".env.local.example"]


def test_mac_args_have_no_override(tmp_path):
    args = local_stack.compose_args("mac", root=tmp_path)
    assert "docker-compose.windows.yml" not in args
    assert "full" not in args


def test_env_files_order(tmp_path):
    (tmp_path / ".env.local").write_text("X=1\n")
    assert local_stack.env_files(tmp_path) == [".env.local"]
    (tmp_path / ".env.scenario").write_text("X=2\n")
    # later file wins in docker compose, so the scenario must come last
    assert local_stack.env_files(tmp_path) == [".env.local", ".env.scenario"]


def test_base_urls():
    assert local_stack.base_url("windows") == "http://127.0.0.1:8080"
    assert local_stack.base_url("mac") == "http://127.0.0.1:8000"


# Deliberate LOCAL differences from cdk/stack.py DEFAULTS (key -> local value).
# auth_mode: CDK keeps none so the TAs' Artillery works without a key; the local
# stack ran api_key (Phase 3a) and runs jwt since Phase 5 (the UI's JWTs plus API keys).
# admission_queue_buffer: 0 locally, 2 in CDK until the Fargate measurement in
# Phase 9 (results/local-hardened/SUMMARY.txt).
# Conformance F3 made auth_mode=jwt and anonymous_tier=free the CDK defaults too.
# Locally: max_input_tokens 1024 keeps the Phase 3a numbers (CDK: 4096, the slot
# binds first), expose_debug false (no grader URL locally unless minted).
# Phase 6: the smart pool is a 4B on CPU locally (2 slots, 8192 ctx; results/local-pools)
# vs a GPU on AWS (4 slots, 16384 ctx).
LOCAL_OVERRIDES = {"admission_queue_buffer": "0", "max_input_tokens": "1024", "expose_debug": "false",
                   "inference_slots_smart": "1", "inference_ctx_smart": "8192"}


def test_example_env_mirrors_cdk_defaults():
    """Every cdk/stack.py DEFAULTS key has an upper-case line in .env.local.example,
    with the same value unless listed in LOCAL_OVERRIDES."""
    import ast

    root = local_stack.REPO_ROOT
    tree = ast.parse((root / "cdk" / "stack.py").read_text())
    defaults = next(
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "DEFAULTS" for t in node.targets)
    )
    keys = {k.value: v.value for k, v in zip(defaults.keys, defaults.values, strict=True)}
    env = {}
    for line in (root / ".env.local.example").read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            env[name] = value
    for key, value in keys.items():
        assert env.get(key.upper()) == LOCAL_OVERRIDES.get(key, value), key


def test_inference_urls_bypass_the_gateway():
    assert local_stack.inference_url("windows") == "http://127.0.0.1:8081"
    assert local_stack.inference_url("mac") == "http://127.0.0.1:8080"


def test_smart_adds_the_profile_on_windows_only(tmp_path):
    args = local_stack.compose_args("windows", root=tmp_path, env={"SMART": "1"})
    assert args[:8] == ["-f", "docker-compose.yml", "-f", "docker-compose.windows.yml",
                        "--profile", "full", "--profile", "smart"]
    assert "smart" not in local_stack.compose_args("windows", root=tmp_path, env={})
    assert "smart" not in local_stack.compose_args("mac", root=tmp_path, env={"SMART": "1"})


def test_smart_service_mirrors_inference():
    import yaml

    root = local_stack.REPO_ROOT
    base = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]
    win = yaml.safe_load((root / "docker-compose.windows.yml").read_text())["services"]
    smart = base["inference-smart"]
    assert smart["profiles"] == ["smart"] and smart["build"] == base["inference"]["build"]
    assert "Qwen3.5-4B-Q4_K_M.gguf" in smart["environment"]["MODEL_PATH"]
    assert "healthcheck" in win["inference-smart"] and "mem_limit" in win["inference-smart"]
    # The gateway must NOT wait for the smart pool: gpu_fallback covers it while it loads.
    assert "inference-smart" not in win["gateway"]["depends_on"]
    assert base["internal-alb"]["environment"]["ALB_UPSTREAM_SMART"] == "http://inference-smart:8080"
