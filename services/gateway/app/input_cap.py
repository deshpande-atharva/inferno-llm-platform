"""The input cap in force per pool (conformance F4).

input_cap_mode=slot (default):
    cap = min(max_input_tokens,
              ctx_per_slot - max_output_tokens - system prompt tokens - template tokens)
  So a prompt that fits one slot is served (the professor's contract: Scenario B
  on its own config, 16384 / 4 = 4,096 per slot, runs as designed) and a
  prompt can never overflow a slot. max_input_tokens stays an explicit ceiling:
  the hardened profile sets 1024 so our Scenario B defense is still shown.
input_cap_mode=fixed: cap = max_input_tokens (the Phase 3a rule).

The system prompt and the chat template overhead are MEASURED on each pool's
own llama-server at startup (/tokenize and /apply-template): Qwen splits digits
into single tokens, so chars/4 is not good enough. Until a pool answers, a
conservative estimate is used (system chars/4 x tokenize_fallback_multiplier,
TEMPLATE_FALLBACK_TOKENS). Both values and the cap are logged (event
input_cap) and the cap is a metric (InputCapTokens, dimension Pool).

Template tokens = tokens(rendered [system, user "x"] prompt incl. the
assistant header) - tokens(system text) - tokens("x"). The per-message
allowance the request count already adds (TEMPLATE_TOKENS_PER_MESSAGE) is
counted again here: a few tokens of margin, on purpose.
"""

import math
from dataclasses import dataclass

import httpx

from app.config import INPUT_CAP_MODES, Settings

__all__ = ["INPUT_CAP_MODES", "MEASURE_ERRORS", "InputCap", "estimated_cap", "measure_cap"]
TEMPLATE_FALLBACK_TOKENS = 32  # until /apply-template answers (measured LOCAL: see REFERENCE_SPEC)
PROBE_USER_TEXT = "x"
MEASURE_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError)


@dataclass(frozen=True)
class InputCap:
    pool: str
    mode: str
    max_input_tokens: int
    ctx_per_slot: int
    max_output_tokens: int
    system_tokens: int
    template_tokens: int
    measured: bool

    @property
    def fits_slot(self) -> int:
        return self.ctx_per_slot - self.max_output_tokens - self.system_tokens - self.template_tokens

    @property
    def tokens(self) -> int:
        """The cap a request's messages are checked against."""
        if self.mode == "fixed":
            return self.max_input_tokens
        return max(0, min(self.max_input_tokens, self.fits_slot))

    @property
    def bound_by(self) -> str:
        if self.mode == "fixed" or self.max_input_tokens <= self.fits_slot:
            return "max_input_tokens"
        return "slot"

    def log_fields(self) -> dict:
        return {"pool": self.pool, "mode": self.mode, "cap": self.tokens, "bound_by": self.bound_by,
                "max_input_tokens": self.max_input_tokens, "ctx_per_slot": self.ctx_per_slot,
                "max_output_tokens": self.max_output_tokens, "system_prompt_tokens": self.system_tokens,
                "template_tokens": self.template_tokens, "measured": self.measured}


def estimated_cap(settings: Settings, pool: str, ctx_per_slot: int) -> InputCap:
    system = math.ceil(len(settings.system_prompt) / 4 * settings.tokenize_fallback_multiplier)
    return InputCap(pool, settings.input_cap_mode, settings.max_input_tokens, ctx_per_slot,
                    settings.max_output_tokens, system, TEMPLATE_FALLBACK_TOKENS, measured=False)


async def count_tokens(http: httpx.AsyncClient, url: str, text: str, headers: dict[str, str],
                       timeout_s: float) -> int:
    resp = await http.post(url + "/tokenize", json={"content": text}, headers=headers, timeout=timeout_s)
    resp.raise_for_status()
    tokens = resp.json()["tokens"]
    if not isinstance(tokens, list):
        raise ValueError("unexpected /tokenize response")
    return len(tokens)


async def measure_cap(settings: Settings, http: httpx.AsyncClient, pool: str, url: str,
                      headers: dict[str, str], ctx_per_slot: int) -> InputCap:
    """Raises MEASURE_ERRORS when the pool's llama-server does not answer yet."""
    timeout = settings.tokenize_timeout_s
    system = await count_tokens(http, url, settings.system_prompt, headers, timeout)
    probe = await count_tokens(http, url, PROBE_USER_TEXT, headers, timeout)
    resp = await http.post(url + "/apply-template", headers=headers, timeout=timeout, json={
        "messages": [{"role": "system", "content": settings.system_prompt},
                     {"role": "user", "content": PROBE_USER_TEXT}],
        "chat_template_kwargs": {"enable_thinking": settings.enable_thinking},
    })
    resp.raise_for_status()
    prompt = resp.json()["prompt"]
    if not isinstance(prompt, str):
        raise ValueError("unexpected /apply-template response")
    rendered = await count_tokens(http, url, prompt, headers, timeout)
    template = max(0, rendered - system - probe)
    return InputCap(pool, settings.input_cap_mode, settings.max_input_tokens, ctx_per_slot,
                    settings.max_output_tokens, system, template, measured=True)
