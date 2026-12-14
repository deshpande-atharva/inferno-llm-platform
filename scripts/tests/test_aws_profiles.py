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
                            "ADMISSION_QUEUE_BUFFER": "0"}}
    return {**base, **over}


def test_profiles():
    assert ap.profile_context("production")["inference_autoscaling"] == "true"
    g = ap.profile_context("grading")
    assert g == {"inference_autoscaling": "false", "gpu_enabled": "true", "inference_count": "1",
                 "inference_count_smart": "1", "admission_queue_buffer": "0"}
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
                                        "ADMISSION_QUEUE_BUFFER": "0"}}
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
