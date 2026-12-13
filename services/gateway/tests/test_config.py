"""Settings: SPEC values from the environment, defaults match cdk/stack.py DEFAULTS."""

import pytest

from app.config import Settings


def test_defaults():
    s = Settings.from_env({})
    assert s.max_output_tokens == 512
    assert s.max_tokens_policy == "reject"
    assert s.max_input_tokens == 4096  # conformance F4: a ceiling; the slot binds first (8192 / 4)
    assert s.input_cap_mode == "slot"
    assert s.token_count_mode == "hybrid"
    assert s.tokenize_threshold_ratio == 0.4
    assert s.tokenize_fallback_multiplier == 2.5
    assert s.admission_limit == 4 * 1 + 2
    assert s.admission_retry_after_s == 20
    assert s.auth_mode == "none"
    assert s.expose_debug == "off"
    assert s.grader_url_sha256 == "" and s.grader_url_expires is None and s.grading_anonymous_tier == ""
    assert s.disconnect_poll_s == 1.0


@pytest.mark.parametrize(
    "name,value",
    [("AUTH_MODE", "oauth"), ("MAX_TOKENS_POLICY", "truncate"), ("TOKEN_COUNT_MODE", "magic")],
)
def test_bad_enum_fails_at_startup(name, value):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: value})


def test_enum_case_insensitive():
    assert Settings.from_env({"AUTH_MODE": "API_KEY"}).auth_mode == "api_key"


def test_phase_3c_defaults_match_cdk_or_need_no_infrastructure():
    s = Settings.from_env({})
    assert s.safety_mode == "off" and s.system_prompt_mode == "legacy"  # CDK: professor's behavior
    assert s.client_history_policy == "allow"
    assert "BLUEFALCON42" in s.system_prompt
    assert s.conversation_turn_ttl_s == 30.0 and s.conversation_turn_renew_s == 10.0
    assert s.key_cache_ttl_s == 60.0 and s.conversation_ttl_days == 30.0
    # Code defaults need no AWS (tests, gateway alone); CDK and compose set dynamodb.
    assert s.key_store == "file" and s.conversation_store == "memory" and not s.needs_dynamodb
    assert s.ctx_per_slot == 8192 // 4


def test_no_secret_prompt_and_explicit_prompt_wins():
    assert "BLUEFALCON42" not in Settings.from_env({"SYSTEM_PROMPT_MODE": "no_secret"}).system_prompt
    assert Settings.from_env({"SYSTEM_PROMPT_MODE": "no_secret", "SYSTEM_PROMPT": "demo"}).system_prompt == "demo"


def test_turn_lock_must_renew_before_it_expires():
    with pytest.raises(ValueError, match="CONVERSATION_TURN_RENEW_S"):
        Settings.from_env({"CONVERSATION_TURN_TTL_S": "10", "CONVERSATION_TURN_RENEW_S": "10"})
