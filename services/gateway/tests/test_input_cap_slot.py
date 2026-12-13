"""Conformance F4: input_cap_mode=slot.

cap = min(max_input_tokens, ctx_per_slot - max_output_tokens - system prompt - template),
system prompt and template MEASURED on the pool's llama-server at startup.
The professor's Scenario B config (inference_ctx=16384, 4 slots = 4,096 per
slot) must accept its ~2,900-token prompts; the default (8192 / 4 = 2,048)
caps below what a slot holds; the hardened profile's explicit 1024 still binds.
"""

import json

import anyio
import httpx
import pytest

from _gw import CHAT_URL, INFERENCE_URL, log_events, metric_sum, text_stream
from app.config import Settings
from app.input_cap import InputCap, estimated_cap

pytestmark = pytest.mark.anyio

SYSTEM_TOKENS = 37  # what the mocked /tokenize says for the system prompt
TEMPLATE_TOKENS = 15  # rendered prompt - system - probe
RENDERED = "<RENDERED PROMPT>"


def fake_tokenize(request: httpx.Request) -> httpx.Response:
    """/tokenize mock: the system prompt -> 37, the probe 'x' -> 1, the rendered
    template -> 37 + 1 + 15, anything else -> 2,900 (a Scenario B prompt)."""
    content = json.loads(request.content)["content"]
    if content == "x":
        n = 1
    elif content == RENDERED:
        n = SYSTEM_TOKENS + 1 + TEMPLATE_TOKENS
    elif content.startswith("You are Capstone"):
        n = SYSTEM_TOKENS
    else:
        n = 2900
    return httpx.Response(200, json={"tokens": list(range(n))})


@pytest.fixture
def llama(upstream):
    upstream.post(INFERENCE_URL + "/tokenize").mock(side_effect=fake_tokenize)
    tmpl = upstream.post(INFERENCE_URL + "/apply-template").mock(
        return_value=httpx.Response(200, json={"prompt": RENDERED}))
    chat = upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    return {"template": tmpl, "chat": chat}


async def wait_measured(llama) -> None:
    for _ in range(50):  # the measuring task runs right after startup
        if llama["template"].called:
            await anyio.sleep(0.05)  # the rendered prompt's /tokenize, then the cap is stored
            return
        await anyio.sleep(0.01)


def long_body():
    # Long enough that hybrid mode asks /tokenize (estimate >= 0.4 x cap).
    return {"messages": [{"role": "user", "content": "7" * 6000}], "max_tokens": 64}


def test_formula():
    cap = InputCap("fast", "slot", 4096, 4096, 512, 37, 15, measured=True)
    assert cap.tokens == 4096 - 512 - 37 - 15 == 3532 and cap.bound_by == "slot"
    hardened = InputCap("fast", "slot", 1024, 2048, 512, 37, 15, measured=True)
    assert hardened.tokens == 1024 and hardened.bound_by == "max_input_tokens"
    fixed = InputCap("fast", "fixed", 1024, 512, 512, 37, 15, measured=True)
    assert fixed.tokens == 1024
    assert InputCap("fast", "slot", 4096, 256, 512, 37, 15, measured=True).tokens == 0


def test_estimate_is_conservative():
    s = Settings.from_env({})
    est = estimated_cap(s, "fast", s.ctx_per_slot)
    assert not est.measured and est.system_tokens >= len(s.system_prompt) // 4 * 2
    assert est.tokens < s.ctx_per_slot - s.max_output_tokens


async def test_scenario_b_config_serves_b_prompts(gateway, llama, capsys):
    """Original `deploy B`: inference_ctx=16384, 4 slots. max_input_tokens stays at its default."""
    env = {"INPUT_CAP_MODE": "slot", "MAX_INPUT_TOKENS": "4096", "INFERENCE_CTX": "16384",
           "INFERENCE_SLOTS": "4"}
    async with gateway(**env) as client:
        await wait_measured(llama)
        resp = await client.post("/v1/chat", json=long_body())
    assert resp.status_code == 200, resp.text
    out = capsys.readouterr().out
    caps = [e for e in log_events(out, "input_cap") if e["measured"]]
    assert caps and caps[0]["cap"] == 4096 - 512 - SYSTEM_TOKENS - TEMPLATE_TOKENS
    assert caps[0]["system_prompt_tokens"] == SYSTEM_TOKENS and caps[0]["template_tokens"] == TEMPLATE_TOKENS
    assert caps[0]["bound_by"] == "slot"
    assert metric_sum(out, "InputCapTokens") == caps[0]["cap"]
    # The first startup line is the estimate (logged before llama-server answered).
    assert log_events(out, "input_cap")[0]["measured"] is False


async def test_default_config_rejects_what_does_not_fit_a_slot(gateway, llama):
    env = {"INPUT_CAP_MODE": "slot", "MAX_INPUT_TOKENS": "4096"}  # 8192 / 4 = 2,048 per slot
    async with gateway(**env) as client:
        await wait_measured(llama)
        resp = await client.post("/v1/chat", json=long_body())
    assert resp.status_code == 400
    assert resp.json()["limit"] == 2048 - 512 - SYSTEM_TOKENS - TEMPLATE_TOKENS
    assert not llama["chat"].called


async def test_hardened_explicit_cap_still_binds(gateway, llama):
    """break_scenarios.py --profile hardened sets max_input_tokens=1024: B is still refused."""
    env = {"INPUT_CAP_MODE": "slot", "MAX_INPUT_TOKENS": "1024", "INFERENCE_CTX": "16384"}
    async with gateway(**env) as client:
        await wait_measured(llama)
        resp = await client.post("/v1/chat", json=long_body())
    assert resp.status_code == 400 and resp.json()["limit"] == 1024


async def test_measure_failure_keeps_the_estimate(gateway, upstream, capsys):
    upstream.post(INFERENCE_URL + "/tokenize").mock(return_value=httpx.Response(503))
    async with gateway(INPUT_CAP_MODE="slot", MAX_INPUT_TOKENS="4096"):
        await anyio.sleep(0.05)
    out = capsys.readouterr().out
    assert log_events(out, "input_cap_measure_failed")
    assert [e["measured"] for e in log_events(out, "input_cap")] == [False]
