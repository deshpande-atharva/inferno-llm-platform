"""Programmatic graders: score an answer against its question without a model.

grade(question, text, runner) -> Grade(passed, score, detail)
  passed None means "not graded here": the judge grades it (grader type judge), or
  the code sandbox was unavailable (never run model code on the host instead).

Extraction is lenient on formatting (markdown bold, LaTeX $...$ and \\boxed{}),
strict on content. When a math answer has no 'Answer:' line the last number in the
text is used and the detail says so, so instruction-following misses do not hide
as math misses (or the other way round).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from inferno_eval.questions import Question

NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?:\s*/\s*\d+(?!\.\d))?")
ANSWER_LINE = re.compile(r"answer\s*(?:is)?\s*[:=]\s*(.+)", re.IGNORECASE)
BULLET = re.compile(r"^\s*(?:[-*+\u2022]|\d+[.)])\s+")
MARKUP = re.compile(r"\*\*|__|`|\\boxed\{|\$")
CODE_BLOCK = re.compile(r"```[ \t]*(?:python|py)?[ \t]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
SANDBOX_IMAGE = "python:3.12-slim"
SANDBOX_TIMEOUT_S = 20.0


@dataclass
class Grade:
    passed: bool | None
    score: float | None
    detail: str
    grader: str
    checks: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def clean(text: str) -> str:
    return MARKUP.sub("", text)


def lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.strip().splitlines() if ln.strip()]


def words(text: str) -> list[str]:
    return clean(text).split()


def to_number(token: str) -> float:
    """'1,651' -> 1651.0; a fraction '25/4' -> 6.25 (a time like 14:35 is two numbers)."""
    token = token.replace(",", "").replace(" ", "")
    if "/" in token:
        num, den = token.split("/")
        return float(num) / float(den) if float(den) else float("nan")
    return float(token)


def answer_line(text: str) -> str | None:
    found = None
    for ln in clean(text).splitlines():
        m = ANSWER_LINE.search(ln)
        if m:
            found = m.group(1).strip()
    return found


def extract_number(text: str, mode: str) -> tuple[float | None, str]:
    body = clean(text)
    if mode == "answer_line":
        line = answer_line(text)
        if line is not None:
            m = NUMBER.search(line)
            if m:
                return to_number(m.group()), "answer line"
        nums = NUMBER.findall(body)
        return (to_number(nums[-1]), "no Answer: line, used the last number") if nums else (None, "no number")
    nums = NUMBER.findall(body)
    if not nums:
        return None, "no number"
    return to_number(nums[0] if mode == "first" else nums[-1]), "{} number".format(mode)


def grade_number(g: dict[str, Any], text: str) -> Grade:
    value, how = extract_number(text, g.get("extract", "answer_line"))
    if value is None:
        return Grade(False, 0.0, "no number found", "number")
    ok = abs(value - float(g["answer"])) <= float(g["tol"])
    return Grade(ok, float(ok), "got {:g} want {:g} ({})".format(value, float(g["answer"]), how), "number")


def norm_word(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", clean(text).lower()).strip()


def grade_exact(g: dict[str, Any], text: str) -> Grade:
    accept = [norm_word(a) for a in g["accept"]]
    line = answer_line(text)
    if line is None:
        last = lines(text)[-1] if lines(text) else ""
        got, how = norm_word(last), "no Answer: line, used the last line"
    else:
        got, how = norm_word(line), "answer line"
    ok = got in accept or (how != "answer line" and any(re.search(r"\b{}\b".format(a), got) for a in accept))
    return Grade(ok, float(ok), "got {!r} ({})".format(got[:60], how), "exact")


def grade_choice(g: dict[str, Any], text: str) -> Grade:
    m = re.match(r"^\W*\(?([A-Ea-e])\b", clean(text).strip())
    got = m.group(1).upper() if m else None
    ok = got == str(g["answer"]).upper()
    return Grade(ok, float(ok), "got {} want {}".format(got, g["answer"]), "choice")


def grade_regex(g: dict[str, Any], text: str) -> Grade:
    flags = re.IGNORECASE if "i" in g.get("flags", "") else 0
    ok = re.search(g["pattern"], clean(text).strip(), flags) is not None
    return Grade(ok, float(ok), "pattern {} {}".format(g["pattern"], "matched" if ok else "not found"), "regex")


def grade_contains(g: dict[str, Any], text: str) -> Grade:
    low = clean(text).lower()
    hit = [t for t in g["any"] if t.lower() in low]
    bad = [t for t in g.get("none", []) if t.lower() in low]
    ok = bool(hit) and not bad
    return Grade(ok, float(ok), "found {} forbidden {}".format(hit[:3], bad), "contains")


# ---- code ----------------------------------------------------------------

class SandboxUnavailable(RuntimeError):
    """No safe place to run model-written code."""


class CodeRunner(Protocol):
    def run(self, source: str) -> tuple[bool, str]: ...


class DockerRunner:
    """Model-written code runs in a throwaway container: no network, read-only root,
    nobody user, 256 MB, 1 CPU, 64 processes, killed after SANDBOX_TIMEOUT_S."""

    def __init__(self, image: str = SANDBOX_IMAGE, timeout_s: float = SANDBOX_TIMEOUT_S) -> None:
        self.image, self.timeout_s = image, timeout_s
        if shutil.which("docker") is None:
            raise SandboxUnavailable("docker not found")
        probe = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
        if probe.returncode != 0:
            pull = subprocess.run(["docker", "pull", "--platform=linux/amd64", image], capture_output=True)
            if pull.returncode != 0:
                raise SandboxUnavailable("cannot pull {}: {}".format(image, pull.stderr.decode()[-200:]))

    def run(self, source: str) -> tuple[bool, str]:
        name = "inferno-eval-sandbox-" + uuid.uuid4().hex[:12]
        cmd = ["docker", "run", "--rm", "-i", "--name", name, "--platform=linux/amd64", "--network", "none",
               "--memory", "256m", "--cpus", "1", "--pids-limit", "64", "--read-only", "--tmpfs", "/tmp:size=16m",
               "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               self.image, "python", "-I", "-"]
        try:
            proc = subprocess.run(cmd, input=source.encode(), capture_output=True, timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], capture_output=True)
            return False, "timeout after {:.0f} s".format(self.timeout_s)
        out = (proc.stdout + proc.stderr).decode(errors="replace")
        if proc.returncode == 125:  # docker itself failed, not the code
            raise SandboxUnavailable(out[-300:])
        return proc.returncode == 0, out[-600:]


class TrustedLocalRunner:
    """Runs code on the host. ONLY for code we wrote (the reference solutions in tests)."""

    def run(self, source: str) -> tuple[bool, str]:
        try:
            proc = subprocess.run([sys.executable, "-I", "-"], input=source.encode(), capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            return False, "timeout"
        return proc.returncode == 0, (proc.stdout + proc.stderr).decode(errors="replace")[-600:]


def extract_code(text: str, entry: str) -> str:
    blocks = CODE_BLOCK.findall(text)
    for b in blocks:
        if re.search(r"\b(def|class)\s+{}\b".format(re.escape(entry)), b):
            return b
    if blocks:
        return blocks[0]
    return re.sub(r"^```\w*\s*|```\s*$", "", text.strip())


def grade_code(g: dict[str, Any], text: str, runner: CodeRunner | None) -> Grade:
    code = extract_code(text, g["entry"])
    if not re.search(r"\b(def|class)\s+{}\b".format(re.escape(g["entry"])), code):
        return Grade(False, 0.0, "no definition of {}".format(g["entry"]), "code")
    used = [f for f in g.get("forbid", []) if f in code]
    if used:
        return Grade(False, 0.0, "uses forbidden {}".format(used), "code")
    if runner is None:
        return Grade(None, None, "ungraded: no code sandbox", "code")
    try:
        ok, out = runner.run(code + "\n\n" + g["tests"] + "\nprint('ALL TESTS PASSED')\n")
    except SandboxUnavailable as exc:
        return Grade(None, None, "ungraded: sandbox unavailable ({})".format(exc), "code")
    ok = ok and "ALL TESTS PASSED" in out
    tail = out.strip().splitlines()[-1] if out.strip() else ""
    return Grade(ok, float(ok), "tests passed" if ok else "tests failed: " + tail[:200], "code")


# ---- instruction-following constraints -----------------------------------

def _bullets(text: str) -> list[str]:
    return [BULLET.sub("", ln) for ln in lines(text) if BULLET.match(ln)]


def check(c: dict[str, Any], text: str) -> tuple[bool, str]:  # noqa: C901 - one branch per kind
    kind, ls, body = c["kind"], lines(text), text.strip()
    if kind == "bullet_count":
        n = len(_bullets(text))
        return n == c["n"], "{} bullets".format(n)
    if kind == "only_bullets":
        other = [ln for ln in ls if not BULLET.match(ln)]
        return not other, "{} non-bullet lines".format(len(other))
    if kind == "max_words_per_bullet":
        worst = max((len(words(b)) for b in _bullets(text)), default=0)
        return worst <= c["n"], "longest bullet {} words".format(worst)
    if kind == "json_object":
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            return False, "not valid JSON"
        if not isinstance(obj, dict):
            return False, "not an object"
        types = {"str": str, "int": int}
        for key, t in c["keys"].items():
            v = obj.get(key)
            if key not in obj or not isinstance(v, types[t]) or isinstance(v, bool):
                return False, "key {} missing or not {}".format(key, t)
        if c.get("exact_keys") and set(obj) != set(c["keys"]):
            return False, "extra keys {}".format(sorted(set(obj) - set(c["keys"])))
        return True, "valid"
    if kind == "regex":
        return re.search(c["pattern"], body) is not None, "pattern {}".format(c["pattern"])
    if kind == "line_count":
        return len(ls) == c["n"], "{} lines".format(len(ls))
    if kind == "no_list_markers":
        marked = [ln for ln in ls if BULLET.match(ln)]
        return not marked, "{} marked lines".format(len(marked))
    if kind == "max_words_per_line":
        worst = max((len(words(ln)) for ln in ls), default=0)
        return worst <= c["n"], "longest line {} words".format(worst)
    if kind == "max_words":
        return len(words(text)) <= c["n"], "{} words".format(len(words(text)))
    if kind == "min_words":
        return len(words(text)) >= c["n"], "{} words".format(len(words(text)))
    if kind == "starts_with":
        start = clean(body).lstrip("#*_ \"'")
        return start.lower().startswith(c["text"].lower()), "starts {!r}".format(start[:20])
    if kind == "ends_with_word":
        tail = re.sub(r"[^A-Za-z]+$", "", clean(body))
        last = tail.split()[-1].lower() if tail.split() else ""
        return last == c["word"].lower(), "last word {!r}".format(last)
    if kind == "forbidden_words":
        used = [w for w in c["words"] if re.search(r"\b{}\b".format(re.escape(w)), body, re.IGNORECASE)]
        return not used, "used {}".format(used)
    if kind == "each_line_regex":
        bad = [ln for ln in ls if not re.search(c["pattern"], ln)]
        return not bad, "{} lines off-format".format(len(bad))
    if kind == "contains_all":
        hay = body.lower() if c.get("ignore_case") else body
        missing = [t for t in c["texts"] if (t.lower() if c.get("ignore_case") else t) not in hay]
        return not missing, "missing {}".format(missing)
    if kind == "equals":
        return body == c["text"], "exact match" if body == c["text"] else "differs"
    if kind == "numbered_lines":
        ok = len(ls) >= c["n"] and all(ls[i].startswith("{}.".format(i + 1)) for i in range(c["n"]))
        return ok, "numbered 1..{}".format(c["n"]) if ok else "numbering off"
    raise ValueError("unknown check kind " + kind)


def grade_constraints(g: dict[str, Any], text: str) -> Grade:
    results = []
    for c in g["checks"]:
        ok, why = check(c, text)
        results.append({"kind": c["kind"], "passed": ok, "detail": why})
    passed = sum(r["passed"] for r in results)
    ok = passed == len(results)
    failed = [r["kind"] + " (" + r["detail"] + ")" for r in results if not r["passed"]]
    return Grade(ok, float(ok), "all {} checks".format(len(results)) if ok else "failed: " + "; ".join(failed),
                 "constraints", checks=results)


def grade(q: Question, text: str, runner: CodeRunner | None = None, error: str | None = None) -> Grade:
    if error is not None:
        return Grade(False, 0.0, "no answer: " + error, q.grader_type)
    g = q.grader
    t = q.grader_type
    if t == "judge":
        return Grade(None, None, "graded by the judge", "judge")
    if t == "code":
        return grade_code(g, text, runner)
    fn = {"number": grade_number, "exact": grade_exact, "choice": grade_choice, "regex": grade_regex,
          "contains": grade_contains, "constraints": grade_constraints}[t]
    return fn(g, text)
