"""Tests for scripts/break_scenarios.py (local path and Scenario B context)."""

from _load import load

bs = load("break_scenarios")
mt = load("measure_throughput")


def test_scenario_b_has_long_idle_timeout():
    ctx = bs.SCENARIOS["B"]["context"]
    assert ctx == {"inference_slots": "4", "inference_ctx": "16384", "alb_idle_timeout_s": "180"}
    assert bs.local_env(ctx)["ALB_IDLE_TIMEOUT_S"] == "180"


def test_aws_command_unchanged_shape():
    cmd = bs.cdk_command(bs.SCENARIOS["C"]["context"])
    assert cmd == ["cdk", "deploy", "--require-approval", "never", "-c", "alb_idle_timeout_s=15"]


def test_local_env_mapping():
    assert bs.local_env(bs.SCENARIOS["A"]["context"]) == {"INFERENCE_SLOTS": "1"}
    assert bs.local_env(bs.SCENARIOS["D"]["context"]) == {"SAFETY_MODE": "input_output"}
    assert bs.local_env(bs.SCENARIOS["F"]["context"]) == {"ENABLE_THINKING": "true"}
    assert bs.local_env({}) == {}


def test_scenario_env_text():
    text = bs.scenario_env_text({"alb_idle_timeout_s": "15"}, "scenario C")
    assert "ALB_IDLE_TIMEOUT_S=15\n" in text
    assert all(line.startswith("#") or "=" in line for line in text.splitlines())


def test_deploy_local_without_apply_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bs.local_stack, "REPO_ROOT", tmp_path)
    monkeypatch.setenv("MACHINE", "windows")
    bs.do_deploy_local({"inference_slots": "1"}, apply=False, label="scenario A")
    assert not (tmp_path / ".env.scenario").exists()
    assert "INFERENCE_SLOTS=1" in capsys.readouterr().out


def test_url_normalization(monkeypatch):
    assert bs.normalize_url("127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert bs.normalize_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    monkeypatch.setattr(bs, "URL_OVERRIDE", None)
    monkeypatch.setenv("ALB_DNS", "my-alb.us-east-1.elb.amazonaws.com")
    assert bs.base_url() == "http://my-alb.us-east-1.elb.amazonaws.com"
    monkeypatch.setattr(bs, "URL_OVERRIDE", "http://127.0.0.1:8080")
    assert bs.base_url() == "http://127.0.0.1:8080"


def test_measure_default_url():
    assert mt.default_url({}) == "http://localhost:8000"
    assert mt.default_url({"ALB_DNS": "abc.elb.amazonaws.com"}) == "http://abc.elb.amazonaws.com"
    assert mt.default_url({"ALB_DNS": "http://127.0.0.1:8080/"}) == "http://127.0.0.1:8080"


def test_auth_headers_from_api_key(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    assert bs.auth_headers() == {}
    monkeypatch.setenv("API_KEY", "inf_x")
    assert bs.auth_headers() == {"Authorization": "Bearer inf_x"}


def test_measure_auth_headers():
    assert mt.auth_headers({}) == {}
    assert mt.auth_headers({"API_KEY": " k "}) == {"Authorization": "Bearer k"}


def test_g_and_h_have_before_and_after():
    g, h = bs.SCENARIOS["G"], bs.SCENARIOS["H"]
    assert g["context"] == {"auth_mode": "none", "anonymous_tier": "free"}
    assert g["after"] == {"auth_mode": "api_key"}
    assert h["context"] == {"admission_counter": "redis_incr"}
    assert h["after"] == {"admission_counter": "redis_lease"}
    assert bs.scenario_context("H", True) == ({"admission_counter": "redis_lease"}, "scenario H after")
    assert bs.local_env(h["context"]) == {"ADMISSION_COUNTER": "redis_incr"}


def test_after_only_for_g_and_h():
    import pytest

    with pytest.raises(SystemExit):
        bs.scenario_context("A", True)


def test_outcome_names_the_limit():
    assert bs.outcome(429, {"error": "rate_limited", "limit": "otpm"}) == "429:otpm"
    assert bs.outcome(429, {"error": "overloaded", "limit": "overloaded"}) == "429:overloaded"
    assert bs.outcome(429, {"error": "overloaded"}) == "429:overloaded"  # 3a gateways
    assert bs.outcome(200, {}) == "200"
    assert bs.tally([{"outcome": "200"}, {"outcome": "200"}, {"outcome": "429:otpm"}]) == {"200": 2, "429:otpm": 1}
