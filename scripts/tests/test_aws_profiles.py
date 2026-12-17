import json
from datetime import UTC, datetime

import pytest
from _load import load

ap = load("aws_profiles")
NOW = datetime(2026, 12, 13, tzinfo=UTC)
FUTURE = "2026-12-20T23:59:00Z"


def facts(**over):
    base = {"fast_target": True, "smart_service": True, "smart_target": True, "fast_desired": 1,
            "smart_desired": 1, "scheduled_actions": 2,
            "gateway_env": {"GRADER_URL_SHA256": "a" * 64, "GRADER_URL_EXPIRES": FUTURE,
                            "ADMISSION_QUEUE_BUFFER": "0", "GRADING_ANONYMOUS_TIER": "",
                            "AUTH_MODE": "jwt", "GPU_FALLBACK": "none", "UI_MODELS": "smart",
                            "INFERENCE_SLOTS": "4", "EXPOSE_DEBUG": "grader"},
            "alb_idle_timeouts": {"public": 60, "internal": 60}}
    return {**base, **over}


def test_profiles():
    assert ap.profile_context("production")["inference_autoscaling"] == "true"
    g = ap.profile_context("grading")
    assert g == {"inference_autoscaling": "false", "gpu_enabled": "true", "inference_count": "1",
                 "inference_count_smart": "1", "admission_queue_buffer": "0",
                 "gpu_fallback": "none", "ui_models": "smart"}
    assert "grading_anonymous_tier" not in g
    assert ap.profile_context("scenario-A")["inference_autoscaling"] == "false"
    assert ap.profile_context("scenario-B")["inference_autoscaling"] == "false"
    assert ap.profile_context("scenario-E")["inference_autoscaling"] == "true"
    with pytest.raises(ValueError):
        ap.profile_context("scenario-Z")


def test_set_cannot_override_the_profile():
    with pytest.raises(ValueError, match="override"):
        ap.merge_sets("production", ["inference_autoscaling=false"])
    ctx = ap.merge_sets("production", ["inference_slots_smart=8", "inference_autoscaling=true"])
    assert ctx["inference_slots_smart"] == "8"
    cmd = ap.cdk_command(ctx)
    assert cmd[:4] == ["cdk", "deploy", "--require-approval", "never"]
    assert "inference_autoscaling=true" in cmd


def test_verify_production_fails_when_autoscaling_is_off():
    assert ap.evaluate("production", facts(), NOW) == []
    off = ap.evaluate("production", facts(fast_target=False, smart_target=False), NOW)
    assert any("autoscaling is OFF on the fast pool" in p for p in off)
    assert any("smart pool" in p for p in off)


def test_verify_grading_needs_fixed_capacity_and_a_live_token():
    fixed = facts(fast_target=False, smart_target=False, scheduled_actions=0)
    assert ap.evaluate("grading", fixed, NOW) == []
    assert any("autoscaling is ON" in p for p in ap.evaluate("grading", facts(scheduled_actions=0), NOW))
    assert any("scale-to-zero" in p for p in ap.evaluate("grading", {**fixed, "scheduled_actions": 2}, NOW))
    assert any("1 fast + 1 smart" in p for p in ap.evaluate("grading", {**fixed, "smart_desired": 0}, NOW))
    expired = {**fixed, "gateway_env": {"GRADER_URL_SHA256": "a" * 64, "GRADER_URL_EXPIRES": "2026-12-01T00:00:00Z",
                                        "ADMISSION_QUEUE_BUFFER": "0", "GRADING_ANONYMOUS_TIER": "",
                            "AUTH_MODE": "jwt", "GPU_FALLBACK": "none", "UI_MODELS": "smart",
                            "INFERENCE_SLOTS": "4", "EXPOSE_DEBUG": "grader"},
            "alb_idle_timeouts": {"public": 60, "internal": 60}}
    assert any("expired" in p for p in ap.evaluate("grading", expired, NOW))
    assert any("no smart" in p for p in ap.evaluate("grading", {**fixed, "smart_service": False}, NOW))
    buffer2 = {**fixed, "gateway_env": {**fixed["gateway_env"], "ADMISSION_QUEUE_BUFFER": "2"}}
    assert any("ADMISSION_QUEUE_BUFFER=0" in p for p in ap.evaluate("grading", buffer2, NOW))


def test_grading_deploy_needs_a_token(tmp_path):
    ctx = tmp_path / "cdk.context.json"
    assert ap.grader_token_problems(ctx, NOW)
    ctx.write_text(json.dumps({"grader_url_sha256": "a" * 64, "grader_url_expires": "2026-12-01T00:00:00Z"}))
    assert "expired" in ap.grader_token_problems(ctx, NOW)[0]
    ctx.write_text(json.dumps({"grader_url_sha256": "a" * 64, "grader_url_expires": FUTURE}))
    assert ap.grader_token_problems(ctx, NOW) == []


def test_deploy_is_a_dry_run_without_apply(capsys, monkeypatch):
    monkeypatch.setattr(ap.subprocess, "run", lambda *a, **k: pytest.fail("must not run cdk"))
    assert ap.main(["deploy", "--profile", "production"]) == 0
    out = capsys.readouterr().out
    assert "-c inference_autoscaling=true" in out and "dry run" in out
    assert ap.main(["deploy", "--profile", "production", "--set", "inference_autoscaling=false"]) == 2


def test_verify_grading_fails_on_anonymous_access_and_checks_the_rest():
    fixed = facts(fast_target=False, smart_target=False, scheduled_actions=0)
    env = fixed["gateway_env"]

    def probs(**over):
        return ap.evaluate("grading", {**fixed, **over}, NOW)

    assert probs() == []
    assert any("anonymous access is ON" in p for p in probs(gateway_env={**env, "GRADING_ANONYMOUS_TIER": "grader"}))
    assert any("authentication ON" in p for p in probs(gateway_env={**env, "AUTH_MODE": "none"}))
    assert any("GPU_FALLBACK=none" in p for p in probs(gateway_env={**env, "GPU_FALLBACK": "cpu"}))
    assert any("UI_MODELS=smart" in p for p in probs(gateway_env={**env, "UI_MODELS": "fast,smart"}))
    assert any("INFERENCE_SLOTS=4" in p for p in probs(gateway_env={**env, "INFERENCE_SLOTS": "2"}))
    assert any("EXPOSE_DEBUG=grader" in p for p in probs(gateway_env={**env, "EXPOSE_DEBUG": "off"}))
    assert any("idle timeout 60 s, public has 15" in p for p in probs(alb_idle_timeouts={"public": 15, "internal": 60}))
    assert any("no ALB idle timeout" in p for p in probs(alb_idle_timeouts={}))
    # production does not check the grading window
    assert ap.evaluate("production", facts(gateway_env={}), NOW) == []


def test_smart_tasks_option_is_grading_only_and_defaults_to_one():
    assert ap.profile_context("grading")["inference_count_smart"] == "1"
    assert ap.profile_context("grading", 2)["inference_count_smart"] == "2"
    with pytest.raises(ValueError, match="grading-profile option"):
        ap.profile_context("production", 2)
    with pytest.raises(ValueError, match="one of"):
        ap.profile_context("grading", 3)
    fixed = facts(fast_target=False, smart_target=False, scheduled_actions=0)
    assert any("1 fast + 2 smart" in p for p in ap.evaluate("grading", fixed, NOW, smart_tasks=2))
    assert ap.evaluate("grading", {**fixed, "smart_desired": 2}, NOW, smart_tasks=2) == []
    assert "inference_count_smart=2" in ap.cdk_command(ap.merge_sets("grading", [], 2))


def test_gpu_trouble_modes_keep_the_ui_working_on_fast():
    ui_fast = ap.profile_context("grading", mode="ui-fast")
    assert ui_fast["ui_models"] == "fast,smart" and ui_fast["gpu_fallback"] == "cpu"
    assert ui_fast["gpu_enabled"] == "true" and ui_fast["inference_count_smart"] == "1"
    no_gpu = ap.profile_context("grading", mode="no-gpu")
    assert no_gpu["gpu_enabled"] == "false" and no_gpu["ui_models"] == "fast" and "inference_count_smart" not in no_gpu
    for mode in ("ui-fast", "no-gpu"):  # everything else stays the grading profile
        ctx = ap.profile_context("grading", mode=mode)
        assert ctx["admission_queue_buffer"] == "0" and ctx["inference_autoscaling"] == "false"
    with pytest.raises(ValueError, match="grading-profile option"):
        ap.profile_context("production", mode="ui-fast")
    with pytest.raises(ValueError, match="drop --smart-tasks"):
        ap.profile_context("grading", 2, "no-gpu")

    fixed = facts(fast_target=False, smart_target=False, scheduled_actions=0)
    env = fixed["gateway_env"]
    fast_env = {**env, "UI_MODELS": "fast,smart", "GPU_FALLBACK": "cpu"}
    assert ap.evaluate("grading", {**fixed, "gateway_env": fast_env}, NOW, mode="ui-fast") == []
    assert ap.evaluate("grading", {**fixed, "gateway_env": fast_env}, NOW) != []  # default verify flags it
    no_gpu_facts = {**fixed, "smart_service": False, "smart_target": False, "smart_desired": None,
                    "gateway_env": {**env, "UI_MODELS": "fast", "GPU_FALLBACK": "cpu"}}
    assert ap.evaluate("grading", no_gpu_facts, NOW, mode="no-gpu") == []
    # anonymous access still fails in every mode
    anon = {**no_gpu_facts, "gateway_env": {**no_gpu_facts["gateway_env"], "GRADING_ANONYMOUS_TIER": "grader"}}
    assert any("anonymous" in p for p in ap.evaluate("grading", anon, NOW, mode="no-gpu"))


def test_gpu_trouble_flags_on_the_cli(capsys, monkeypatch):
    monkeypatch.setattr(ap, "grader_token_problems", lambda: [])
    assert ap.main(["deploy", "--profile", "grading", "--ui-fast"]) == 0
    out = capsys.readouterr().out
    assert "-c ui_models=fast,smart" in out and "-c gpu_fallback=cpu" in out and "--apply" in out
    assert ap.main(["deploy", "--profile", "grading", "--no-gpu"]) == 0
    out = capsys.readouterr().out
    assert "-c gpu_enabled=false" in out and "-c ui_models=fast\n" in out and "inference_count_smart" not in out
    assert "verify --profile grading --no-gpu" in out
    with pytest.raises(SystemExit):
        ap.main(["deploy", "--profile", "grading", "--ui-fast", "--no-gpu"])
