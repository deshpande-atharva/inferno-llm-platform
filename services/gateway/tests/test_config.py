"""Settings: SPEC values from the environment, defaults match cdk/stack.py DEFAULTS."""

import pytest

from app.config import Settings


def test_defaults():
    s = Settings.from_env({})
    assert s.max_output_tokens == 512
    assert s.max_tokens_policy == "reject"
    assert s.max_input_tokens == 1024
    assert s.token_count_mode == "hybrid"
    assert s.tokenize_threshold_ratio == 0.4
    assert s.tokenize_fallback_multiplier == 2.5
    assert s.admission_limit == 4 * 1 + 2
    assert s.admission_retry_after_s == 20
    assert s.auth_mode == "none"
    assert s.expose_debug is False
    assert s.disconnect_poll_s == 1.0


@pytest.mark.parametrize(
    "name,value",
    [("AUTH_MODE", "jwt"), ("MAX_TOKENS_POLICY", "truncate"), ("TOKEN_COUNT_MODE", "magic")],
)
def test_bad_enum_fails_at_startup(name, value):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: value})


def test_enum_case_insensitive():
    assert Settings.from_env({"AUTH_MODE": "API_KEY"}).auth_mode == "api_key"
