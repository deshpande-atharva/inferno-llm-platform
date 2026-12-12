"""Strategy: safety filtering (professor's core, unchanged in Phase 3a;
the layered pipeline arrives in Phase 3c)."""


class SafetyFilter:
    def check_input(self, messages: list[dict]) -> str | None:
        """Return a reason string to block, or None to allow."""
        raise NotImplementedError

    def check_output(self, text_so_far: str) -> str | None:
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
                    return "input matched blocked phrase"
        return None

    def check_output(self, text_so_far):
        if self.check_outputs and self.secret in text_so_far.lower():
            return "output contained protected secret"
        return None


def make_safety_filter(mode: str, secret: str) -> SafetyFilter:
    if mode == "off":
        return NoopSafetyFilter()
    if mode == "input":
        return KeywordSafetyFilter(secret, check_outputs=False)
    if mode == "input_output":
        return KeywordSafetyFilter(secret, check_outputs=True)
    raise ValueError("Unknown SAFETY_MODE: {}".format(mode))
