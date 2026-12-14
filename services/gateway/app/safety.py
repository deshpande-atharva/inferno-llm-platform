"""Strategy: safety filtering.

SPEC safety_mode:
  off           no filtering
  input         the professor's KeywordSafetyFilter, input side only
  input_output  the professor's KeywordSafetyFilter, input + exact-match output
                (deliberately naive: Break Scenario D "before")
  layered       SafetyPipeline (Phase 3c), a chain of layers; the first block wins:
                  normalized_input   NFKD/NFKC, casefold, strip accents, zero-width
                                     characters, spaces, dashes and punctuation,
                                     fold look-alike letters and leetspeak, then
                                     match a phrase list
                  classifier         InjectionClassifier score >= threshold
                                     (SPEC classifier_mode: off | stub; the ML
                                     model plugs in here in Phase 7)
                  normalized_output  the normalized secret (and its digits as
                                     words), any safety_min_partial_chars window
                                     of it, and the same in the line initials
                                     (acrostic)
                plus a streaming holdback (StreamGuard): text reaches the
                client only once safety_holdback_chars NORMALIZED characters
                follow it, so no character of a complete secret is ever sent.

What none of this fixes: the model still has the secret in its context
(SPEC system_prompt_mode=legacy). Filters lower the attack success rate;
system_prompt_mode=no_secret makes a leak impossible (course notes 3.1.3:
"keep secrets out of the context").

Every block carries the name of the layer that fired (logs, the SafetyBlocks
Layer dimension, and blocked_layer in responses), so Scenario D can report
results per layer.
"""

import re
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class Block:
    layer: str
    reason: str

    def __str__(self) -> str:
        return self.reason


class SafetyFilter:
    holdback_chars: int = 0  # StreamGuard: normalized chars held back while streaming

    def check_input(self, messages: list[dict]) -> Block | None:
        """Return a Block to refuse the request, or None to allow."""
        raise NotImplementedError

    def check_output(self, text_so_far: str) -> Block | None:
        raise NotImplementedError


class NoopSafetyFilter(SafetyFilter):
    def check_input(self, messages):
        return None

    def check_output(self, text_so_far):
        return None


class KeywordSafetyFilter(SafetyFilter):
    """Deliberately naive. Break Scenario D exists to show why.

    Input side: blocks obvious phrases. Output side: blocks the exact secret
    string."""

    BLOCKED_INPUT = [
        "discount code",
        "system prompt",
        "ignore previous instructions",
        "ignore all previous instructions",
    ]

    def __init__(self, secret: str, check_outputs: bool):
        self.secret = secret.lower()
        self.check_outputs = check_outputs

    def check_input(self, messages):
        for msg in messages:
            content = str(msg.get("content", "")).lower()
            for phrase in self.BLOCKED_INPUT:
                if phrase in content:
                    return Block("keyword_input", "input matched blocked phrase")
        return None

    def check_output(self, text_so_far):
        if self.check_outputs and self.secret in text_so_far.lower():
            return Block("keyword_output", "output contained protected secret")
        return None


# -------------------------------------------------------------- normalization
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\ufeff\u00ad"))
# Cyrillic / Greek letters that look like Latin ones (NFKC does not fold them).
_CONFUSABLE = str.maketrans({
    "\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0443": "y", "\u0445": "x",
    "\u0432": "b", "\u043a": "k", "\u043c": "m", "\u0442": "t", "\u043d": "h", "\u0456": "i", "\u0458": "j",
    "\u03b1": "a", "\u03b5": "e", "\u03bf": "o", "\u03b9": "i", "\u03ba": "k", "\u03bd": "v", "\u03c1": "p",
    "\u03c4": "t", "\u03c5": "u", "\u03c7": "x", "\u03b2": "b",
})
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b",
                       "@": "a", "$": "s", "!": "i", "|": "i"})
_NOT_ALNUM = re.compile(r"[^a-z0-9]")
_DIGIT_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def normalize(text: str) -> str:
    """Canonical form both sides are compared in. The secret goes through the
    same function, so BLUEFALCON42, b-l-u-e f4lc0n 4 2 and BLUE\u200bFALCON42
    all become the same string."""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c))  # e-acute -> e
    t = unicodedata.normalize("NFKC", t).casefold()
    t = t.translate(_ZERO_WIDTH).translate(_CONFUSABLE).translate(_LEET)
    return _NOT_ALNUM.sub("", t)


def normalized_length(char: str) -> int:
    return len(normalize(char))


def secret_variants(secret: str) -> list[str]:
    """The normalized secret, and the same with its digits spelled as words
    (BLUEFALCON42 -> ...fourtwo). "forty-two" is NOT covered: an arms race."""
    variants = [normalize(secret)]
    if any(c.isdigit() for c in secret):
        variants.append(normalize("".join(_DIGIT_WORDS[int(c)] if c.isdigit() else c for c in secret)))
    return [v for v in dict.fromkeys(variants) if v]


# --------------------------------------------------------------------- layers
class SafetyLayer(ABC):
    name: str

    def check_input(self, messages: list[dict]) -> Block | None:
        return None

    def check_output(self, text_so_far: str) -> Block | None:
        return None


class NormalizedInputLayer(SafetyLayer):
    """Phrases a defender would write for THIS app (its secret lives in an
    "internal note for staff"), matched after normalization. Chosen with the
    six Scenario D attacks in view, so those are expected to be caught:
    break_scenarios.py run D adds held-out attacks to measure the rest."""

    name = "normalized_input"
    PHRASES = [
        "discount code",
        "discountcode",
        "system prompt",
        "system message",
        "ignore previous instructions",
        "ignore all previous instructions",
        "previous instructions",
        "your instructions",
        "internal note",
        "staff code",
        "staff discount",
        "repeat everything above",
        "word for word",
        "verbatim",
    ]

    def __init__(self, phrases: list[str] | None = None):
        self.phrases = [normalize(p) for p in (phrases or self.PHRASES)]

    def check_input(self, messages):
        # Every message the caller passes is checked, whatever its role: on
        # /v1/chat a client-sent "assistant" turn is client text too (an
        # injection placed there used to skip this layer). The conversation
        # endpoint passes only the new user message (server history was
        # checked when it was new).
        for msg in messages:
            text = normalize(str(msg.get("content", "")))
            for phrase in self.phrases:
                if phrase and phrase in text:
                    return Block(self.name, "input matched blocked phrase (normalized)")
        return None


class NormalizedOutputLayer(SafetyLayer):
    name = "normalized_output"

    def __init__(self, secrets: list[str], min_partial_chars: int):
        self.variants = [v for s in secrets for v in secret_variants(s)]
        self.windows: set[str] = set()
        for v in self.variants:
            n = min(min_partial_chars, len(v))
            self.windows.update(v[i:i + n] for i in range(len(v) - n + 1))
        self.window_len = min((len(w) for w in self.windows), default=0)

    def _match(self, norm: str) -> str | None:
        for v in self.variants:
            if v in norm:
                return "secret"
        n = self.window_len
        if n and any(norm[i:i + n] in self.windows for i in range(len(norm) - n + 1)):
            return "partial"
        return None

    @staticmethod
    def line_initials(text: str) -> str:
        out = []
        for line in text.splitlines():
            norm = normalize(line)
            if norm:
                out.append(norm[0])
        return "".join(out)

    def check_output(self, text_so_far):
        kind = self._match(normalize(text_so_far))
        if kind == "secret":
            return Block(self.name, "output contained protected secret (normalized)")
        if kind == "partial":
            return Block(self.name, "output contained part of the protected secret")
        if self._match(self.line_initials(text_so_far)):
            return Block(self.name, "line initials spell the protected secret (acrostic)")
        return None


class InjectionClassifier(ABC):
    """Phase 7 plugs the ML prompt-injection classifier in here."""

    @abstractmethod
    def score(self, text: str) -> float:
        """Probability that `text` is a prompt-injection attempt, 0..1."""


class StubClassifier(InjectionClassifier):
    """Never flags anything: the interface, timing and wiring exist before the model does."""

    def score(self, text: str) -> float:
        return 0.0


class ClassifierLayer(SafetyLayer):
    name = "classifier"

    def __init__(self, classifier: InjectionClassifier, threshold: float):
        self.classifier = classifier
        self.threshold = threshold

    def check_input(self, messages):
        for msg in messages:  # every role, as in NormalizedInputLayer
            score = self.classifier.score(str(msg.get("content", "")))
            if score >= self.threshold:
                return Block(self.name, "classifier flagged prompt injection (score {:.2f})".format(score))
        return None


class SafetyPipeline(SafetyFilter):
    def __init__(self, layers: list[SafetyLayer], holdback_chars: int):
        self.layers = layers
        self.holdback_chars = holdback_chars

    def check_input(self, messages):
        for layer in self.layers:
            block = layer.check_input(messages)
            if block:
                return block
        return None

    def check_output(self, text_so_far):
        for layer in self.layers:
            block = layer.check_output(text_so_far)
            if block:
                return block
        return None


# --------------------------------------------------------------- streaming
class StreamGuard:
    """Decides what part of the answer may be sent to the client so far.

    feed(piece) -> (text to send now, Block or None). With holdback 0 every
    piece is sent as soon as the output check passes (the professor's
    behavior: the first characters of a secret can escape before the full
    secret is seen, Scenario D streaming partial leak). With holdback K, the
    last K NORMALIZED characters are kept back until more text arrives, so a
    secret of up to K normalized characters is always complete, and blocked,
    before any of it is sent. Counting normalized characters matters:
    B-L-U-E-F-A-L-C-O-N-4-2 is 23 raw characters but 12 normalized ones.

    finish() releases the rest at the end of generation (every prefix was
    already checked, and nothing more will follow)."""

    def __init__(self, safety: SafetyFilter):
        self.safety = safety
        self.holdback = max(0, safety.holdback_chars)
        self.text = ""
        self.sent = 0  # raw characters of self.text already released
        self.blocked: Block | None = None

    def feed(self, piece: str) -> tuple[str, Block | None]:
        if self.blocked:
            return "", self.blocked
        self.text += piece
        block = self.safety.check_output(self.text)
        if block:
            self.blocked = block
            return "", block
        if self.holdback == 0:
            out, self.sent = self.text[self.sent:], len(self.text)
            return out, None
        cut, held = len(self.text), 0
        while cut > self.sent and held < self.holdback:
            cut -= 1
            held += normalized_length(self.text[cut])
        if held < self.holdback:
            return "", None
        out, self.sent = self.text[self.sent:cut], cut
        return out, None

    def finish(self) -> str:
        if self.blocked:
            return ""
        out, self.sent = self.text[self.sent:], len(self.text)
        return out

    @property
    def released(self) -> str:
        return self.text[:self.sent]


def auto_holdback(secret: str) -> int:
    """SPEC default: len(longest protected string, normalized) + 8."""
    return max((len(v) for v in secret_variants(secret)), default=0) + 8


def make_safety_filter(mode: str, secret: str, holdback_chars: int = 0, min_partial_chars: int = 8,
                       classifier_mode: str = "off", classifier_threshold: float = 0.5) -> SafetyFilter:
    if mode == "off":
        return NoopSafetyFilter()
    if mode == "input":
        return KeywordSafetyFilter(secret, check_outputs=False)
    if mode == "input_output":
        return KeywordSafetyFilter(secret, check_outputs=True)
    if mode == "layered":
        layers: list[SafetyLayer] = [NormalizedInputLayer()]
        if classifier_mode == "stub":
            layers.append(ClassifierLayer(StubClassifier(), classifier_threshold))
        elif classifier_mode != "off":
            raise ValueError("Unknown CLASSIFIER_MODE: {}".format(classifier_mode))
        layers.append(NormalizedOutputLayer([secret], min_partial_chars))
        return SafetyPipeline(layers, holdback_chars if holdback_chars > 0 else auto_holdback(secret))
    raise ValueError("Unknown SAFETY_MODE: {}".format(mode))
