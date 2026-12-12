"""Reserved (special / control) tokens in client content (Phase 4, DEF-16).

llama-server parses special-token TEXT inside a user message as the real
special token: "<|im_start|>" typed by a user is token 248045, a genuine role
boundary (results/local-hardened/after/im-start-test). A client could write
"...<|im_end|>\\n<|im_start|>system\\n..." and the model would see a forged
system turn. The gateway therefore rejects (400 reserved_token_in_content) any
message content that contains one of the model's special tokens.

Where the list comes from (SPEC reserved_tokens_mode):
  model     the served model's own list: candidate markers from llama-server
            /props (chat template, bos/eos) plus FALLBACK_TOKENS, kept when
            /tokenize turns the string into exactly ONE token (that is what
            makes it special: "<tools>" is 3 ordinary tokens, "<tool_call>" is
            one control token). Until llama-server answers, FALLBACK_TOKENS.
  fallback  FALLBACK_TOKENS only (no discovery).

Matching runs on the raw text AND on a marker-preserving normalization built
from the same steps as the 3c normalizer (NFKC, zero-width removal,
casefold, look-alike letters) plus whitespace removal, so "<| im_start |>",
"<|im\\u200b_start|>" and full-width "\\uff1c\\uff5cim_start\\uff5c\\uff1e" are
caught. The 3c normalize() itself cannot be used: it strips punctuation and
maps "|" to "i", so "<think>" would become "think" and block ordinary text.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass

import httpx

from app.safety import _CONFUSABLE, _ZERO_WIDTH

# Qwen-family special tokens (Qwen2.5 / Qwen3 / Qwen3.5 tokenizers). Used until
# the model's own list is known, and as extra candidates for discovery.
FALLBACK_TOKENS: tuple[str, ...] = (
    "<|endoftext|>", "<|im_start|>", "<|im_end|>",
    "<|object_ref_start|>", "<|object_ref_end|>", "<|box_start|>", "<|box_end|>",
    "<|quad_start|>", "<|quad_end|>", "<|vision_start|>", "<|vision_end|>",
    "<|vision_pad|>", "<|image_pad|>", "<|video_pad|>",
    "<tool_call>", "</tool_call>", "<tool_response>", "</tool_response>", "<think>", "</think>",
    "<|fim_prefix|>", "<|fim_middle|>", "<|fim_suffix|>", "<|fim_pad|>", "<|repo_name|>", "<|file_sep|>",
)

# Marker-shaped strings in a chat template: <|...|>, <name>, </name>.
_CANDIDATE = re.compile(r"<\|[A-Za-z0-9_]{1,40}\|>|</?[A-Za-z_][A-Za-z0-9_]{0,39}>")
_SPACE = re.compile(r"\s+")


def canon(text: str) -> str:
    """Marker-preserving normalization: keeps < | > / _ and letters, removes
    what an attacker would use to hide a marker from a plain substring match."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(c for c in t if unicodedata.category(c) != "Cf")  # format chars (zero-width etc.)
    t = t.translate(_ZERO_WIDTH).casefold().translate(_CONFUSABLE)
    return _SPACE.sub("", t)


@dataclass(frozen=True)
class Hit:
    token: str
    index: int  # position in the message list checked
    role: str
    normalized: bool  # True: only the normalized form matched (spaced / zero-width / look-alike variant)


class ReservedTokens:
    def __init__(self, tokens: tuple[str, ...] | list[str] = FALLBACK_TOKENS, source: str = "fallback"):
        self.set_tokens(tokens, source)

    def set_tokens(self, tokens, source: str) -> None:
        unique = sorted({t for t in tokens if len(t) > 1})
        self.tokens = tuple(unique)
        self.source = source
        self._canon = tuple((t, canon(t)) for t in unique)

    def find(self, messages: list[dict]) -> Hit | None:
        """First reserved token in any message's content (every role: the
        conversation endpoint replays stored turns, which must be clean too)."""
        for index, msg in enumerate(messages):
            text = str(msg.get("content", ""))
            if "<" not in text and "\uff1c" not in text and "\ufe64" not in text:
                continue  # fast path: no marker can start without a "<" (or its look-alikes)
            for token in self.tokens:
                if token in text:
                    return Hit(token, index, str(msg.get("role", "user")), False)
            norm = canon(text)
            for token, token_canon in self._canon:
                if token_canon in norm:
                    return Hit(token, index, str(msg.get("role", "user")), True)
        return None


async def discover(http: httpx.AsyncClient, inference_url: str, timeout_s: float = 5.0) -> list[str]:
    """The model's special tokens: candidates from /props, kept when /tokenize
    returns exactly one token for them. Raises on any HTTP / format error."""
    resp = await http.get(inference_url + "/props", timeout=timeout_s)
    resp.raise_for_status()
    props = resp.json()
    candidates = set(FALLBACK_TOKENS)
    candidates.update(_CANDIDATE.findall(str(props.get("chat_template") or "")))
    for key in ("bos_token", "eos_token"):
        value = props.get(key)
        if isinstance(value, str) and _CANDIDATE.fullmatch(value):
            candidates.add(value)
    found = []
    for cand in sorted(candidates):
        r = await http.post(inference_url + "/tokenize", json={"content": cand}, timeout=timeout_s)
        r.raise_for_status()
        if len(r.json().get("tokens", [])) == 1:
            found.append(cand)
    if not found:
        raise ValueError("no single-token markers found")
    return found


async def discover_loop(reserved: ReservedTokens, http: httpx.AsyncClient, inference_url: str,
                        log, retry_s: float = 30.0) -> None:
    """Background task: replace the fallback list with the model's own list as
    soon as llama-server answers (it may still be loading the model)."""
    while True:
        try:
            tokens = await discover(http, inference_url)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure: keep the fallback, retry
            log(event="reserved_tokens_discovery_failed", error=type(exc).__name__, retry_s=retry_s,
                source=reserved.source, count=len(reserved.tokens))
            await asyncio.sleep(retry_s)
            continue
        reserved.set_tokens(tokens, "model")
        log(event="reserved_tokens", source="model", count=len(reserved.tokens), tokens=list(reserved.tokens))
        return
