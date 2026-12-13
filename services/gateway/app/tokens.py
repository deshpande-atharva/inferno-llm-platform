"""Input token counting for the input-length cap (Phase 3a, Break Scenario B).

Lecture 2 Appendix B lists the options; we combine 1 (estimate) and 2 (ask
llama-server's /tokenize):

  estimate  ceil(chars / 4). Free, but it UNDERCOUNTS digit-heavy text: Qwen
            splits numbers into single digits. Our Scenario B prompt: 5,401
            chars -> estimate 1,350, real ~2,890 (2.1x); the professor's
            first B prompt: 2,917 -> 6,238 (2.1x).
  tokenize  exact count from llama-server POST /tokenize (same tokenizer as the
            model, no model weights in the gateway). One extra round trip.
  hybrid    estimate first; only when the estimate is >= ratio x limit (the
            only requests where an undercount can matter) ask /tokenize. If
            /tokenize fails, use estimate x fallback_multiplier, rounded up
            (conservative: assume digit-heavy text).

Why not load the tokenizer in the gateway: it would add the tokenizer files
(and a transformers/tokenizers dependency) to the gateway image, and it must be
kept in sync with whatever GGUF the inference tier serves. /tokenize is always
the model's own tokenizer. Phase 3b reconciles with llama-server's real
prompt_tokens at the end of each request for rate limiting.

We count the CLIENT's messages (content plus a small per-message template
overhead), not our own system prompt: the cap is about what a caller may send.
"""

import math
from dataclasses import dataclass

import httpx

CHARS_PER_TOKEN = 4
TEMPLATE_TOKENS_PER_MESSAGE = 4  # <|im_start|>role\n ... <|im_end|>\n


@dataclass(frozen=True)
class TokenCount:
    estimated_tokens: int
    counted_tokens: int | None  # exact count from /tokenize, when it was asked
    method: str  # estimate | tokenize | estimate_fallback
    tokens: int  # the number the cap is checked against


def message_text(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content", "")) for m in messages)


def estimate_tokens(messages: list[dict]) -> int:
    chars = sum(len(str(m.get("content", ""))) for m in messages)
    return math.ceil(chars / CHARS_PER_TOKEN) + TEMPLATE_TOKENS_PER_MESSAGE * len(messages)


class TokenCounter:
    def __init__(
        self,
        mode: str,
        limit: int,
        threshold_ratio: float,
        fallback_multiplier: float,
        tokenize_url: str,
        http: httpx.AsyncClient | None,
        timeout_s: float,
        headers: dict[str, str] | None = None,
    ):
        self.mode = mode
        self.limit = limit
        self.threshold_ratio = threshold_ratio
        self.fallback_multiplier = fallback_multiplier
        self.tokenize_url = tokenize_url
        self.http = http
        self.timeout_s = timeout_s
        self.headers = dict(headers or {})  # Phase 6: X-Model-Pool

    async def tokenize(self, messages: list[dict]) -> int:
        """Exact count from llama-server /tokenize. Raises httpx.HTTPError or ValueError."""
        if self.http is None:
            raise ValueError("no http client")
        resp = await self.http.post(
            self.tokenize_url, json={"content": message_text(messages)}, timeout=self.timeout_s,
            headers=self.headers,
        )
        resp.raise_for_status()
        tokens = resp.json()["tokens"]
        if not isinstance(tokens, list):
            raise ValueError("unexpected /tokenize response")
        return len(tokens) + TEMPLATE_TOKENS_PER_MESSAGE * len(messages)

    async def count(self, messages: list[dict]) -> TokenCount:
        estimate = estimate_tokens(messages)
        if self.mode == "estimate":
            return TokenCount(estimate, None, "estimate", estimate)
        if self.mode == "hybrid" and estimate < self.threshold_ratio * self.limit:
            return TokenCount(estimate, None, "estimate", estimate)
        try:
            counted = await self.tokenize(messages)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            fallback = math.ceil(estimate * self.fallback_multiplier)
            return TokenCount(estimate, None, "estimate_fallback", fallback)
        return TokenCount(estimate, counted, "tokenize", counted)
