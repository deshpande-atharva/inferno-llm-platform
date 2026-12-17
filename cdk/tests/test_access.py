"""Conformance F1-F4: secure DEFAULTS, the grader URL knobs and the input cap
knobs reach the gateway; bad values fail synth. Synth only, no AWS calls."""

import hashlib
import importlib.util
import os
import sys

import pytest

cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Template  # noqa: E402


def _load_stack_module():
    cdk_dir = os.path.join(os.path.dirname(__file__), "..")
    sys.path.insert(0, cdk_dir)
    try:
        spec = importlib.util.spec_from_file_location("inferno_cdk_stack_access", os.path.join(cdk_dir, "stack.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(cdk_dir)
    return module


stack = _load_stack_module()
SHA = hashlib.sha256(b"token").hexdigest()


def synth(**context) -> Template:
    app = cdk.App(context={"model_bucket": "test-bucket", "model_key": "m.gguf", **context})
    return Template.from_stack(stack.LlmServingStack(app, "TestStack"))


def gateway_env(t: Template) -> dict:
    for td in t.find_resources("AWS::ECS::TaskDefinition").values():
        for c in td["Properties"]["ContainerDefinitions"]:
            if c["Name"] == "Gateway":
                return {e["Name"]: e["Value"] for e in c["Environment"]}
    raise AssertionError("no Gateway container")


def test_defaults_are_secure():
    """F3: the professor's break_scenarios.py deploys pass only their scenario's
    -c values, so the DEFAULTS are what those deploys run with."""
    d = stack.DEFAULTS
    assert d["auth_mode"] == "jwt"
    assert d["expose_debug"] == "grader"
    assert d["anonymous_tier"] == "free"
    assert d["grading_anonymous_tier"] == ""
    assert d["grader_url_sha256"] == ""
    assert d["input_cap_mode"] == "slot"


def test_default_deploy_env():
    env = gateway_env(synth())
    assert env["AUTH_MODE"] == "jwt" and env["EXPOSE_DEBUG"] == "grader"
    assert env["GRADER_URL_SHA256"] == "" and env["GRADING_ANONYMOUS_TIER"] == ""
    assert env["INPUT_CAP_MODE"] == "slot" and env["MAX_INPUT_TOKENS"] == "4096"


def test_grader_url_knobs_reach_the_gateway():
    env = gateway_env(synth(grader_url_sha256=SHA, grader_url_expires="2026-12-20T23:59:00Z",
                            grading_anonymous_tier="grader"))
    assert env["GRADER_URL_SHA256"] == SHA
    assert env["GRADER_URL_EXPIRES"] == "2026-12-20T23:59:00Z"
    assert env["GRADING_ANONYMOUS_TIER"] == "grader"


@pytest.mark.parametrize("context,message", [
    ({"grader_url_sha256": SHA}, "grader_url_expires"),
    ({"grading_anonymous_tier": "grader"}, "grader_url_expires"),
    ({"grader_url_sha256": "abc", "grader_url_expires": "2026-12-20T23:59:00Z"}, "64 hex"),
    ({"grader_url_sha256": SHA, "grader_url_expires": "2026-12-20T23:59:00"}, "UTC offset"),
    ({"grader_url_sha256": SHA, "grader_url_expires": "next week"}, "ISO-8601"),
    ({"grading_anonymous_tier": "root", "grader_url_expires": "2026-12-20T23:59:00Z"}, "not a rate_limit_tiers"),
    ({"expose_debug": "yes"}, "expose_debug"),
    ({"web_enabled": "false"}, "auth_mode=jwt needs web_enabled"),
])
def test_bad_access_values_fail_synth(context, message):
    with pytest.raises(ValueError, match=message):
        synth(**context)


def test_ui_models_reaches_the_gateway_and_bad_values_fail():
    assert gateway_env(synth())["UI_MODELS"] == "fast,smart"
    get = {**stack.DEFAULTS, "ui_models": "smart", "gpu_enabled": "true"}
    assert stack.access_problems(get.__getitem__) == []
    for bad in ("huge", "smart,smart", ""):
        probs = stack.access_problems({**stack.DEFAULTS, "ui_models": bad}.__getitem__)
        assert any("ui_models" in p for p in probs)
    no_gpu = stack.access_problems({**stack.DEFAULTS, "ui_models": "smart", "gpu_enabled": "false"}.__getitem__)
    assert any("needs gpu_enabled=true" in p for p in no_gpu)


def test_grading_profile_synth_gateway_env():
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
    import aws_profiles

    ctx = aws_profiles.profile_context("grading")
    env = gateway_env(synth(**ctx, grader_url_sha256=SHA, grader_url_expires="2030-01-01T00:00:00Z"))
    assert env["UI_MODELS"] == "smart" and env["GPU_FALLBACK"] == "none"
    assert env["GRADING_ANONYMOUS_TIER"] == "" and env["AUTH_MODE"] in ("jwt", "api_key")
    assert env["ADMISSION_QUEUE_BUFFER"] == "0" and env["INFERENCE_SLOTS"] == "4"
