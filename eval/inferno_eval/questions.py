"""eval/questions.jsonl: load and validate the question set.

One JSON object per line:
  id, category, prompt, max_tokens, grader, reference, source
grader.type decides how the answer is scored (inferno_eval/graders.py):
  number       {answer, tol, extract?: answer_line|first|last}
  exact        {accept: [...], extract?: answer_line}
  choice       {answer: "A".."E"}
  regex        {pattern, flags?: "i"}
  contains     {any: [...], none?: [...]}          (case-insensitive)
  code         {entry, tests, forbid?: [...]}       (tests run in a sandbox)
  constraints  {checks: [{kind, ...}, ...]}         (instruction following)
  judge        {key_points: [...], length_rule}     (LLM judge, 1-5)
reference is a correct answer: the judge sees it, and the self-test checks that
every programmatic grader passes its own reference.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inferno_eval.config import EVAL_DIR

QUESTIONS_PATH = EVAL_DIR / "questions.jsonl"
CATEGORIES = ("reasoning", "math", "coding", "factual", "instruction_following", "summarization")
# The gateway's max_output_tokens (cdk/stack.py DEFAULTS): a bigger request is a 400.
MAX_TOKENS_LIMIT = 512
EXTRACT_MODES = ("answer_line", "first", "last")
CHECK_KINDS = {
    "bullet_count": ("n",), "only_bullets": (), "max_words_per_bullet": ("n",),
    "json_object": ("keys",), "regex": ("pattern",), "line_count": ("n",), "no_list_markers": (),
    "max_words_per_line": ("n",), "max_words": ("n",), "min_words": ("n",), "starts_with": ("text",),
    "ends_with_word": ("word",), "forbidden_words": ("words",), "each_line_regex": ("pattern",),
    "contains_all": ("texts",), "equals": ("text",), "numbered_lines": ("n",),
}
GRADER_FIELDS: dict[str, tuple[str, ...]] = {
    "number": ("answer", "tol"), "exact": ("accept",), "choice": ("answer",), "regex": ("pattern",),
    "contains": ("any",), "code": ("entry", "tests"), "constraints": ("checks",),
    "judge": ("key_points", "length_rule"),
}
PROGRAMMATIC = tuple(t for t in GRADER_FIELDS if t != "judge")


class QuestionError(ValueError):
    """questions.jsonl is invalid."""


@dataclass(frozen=True)
class Question:
    id: str
    category: str
    prompt: str
    max_tokens: int
    grader: dict[str, Any]
    reference: str
    source: str = "inferno"

    @property
    def grader_type(self) -> str:
        return str(self.grader["type"])

    @property
    def programmatic(self) -> bool:
        return self.grader_type in PROGRAMMATIC


def _check_grader(qid: str, g: Any) -> None:
    if not isinstance(g, dict) or g.get("type") not in GRADER_FIELDS:
        raise QuestionError("{}: grader.type must be one of {}".format(qid, sorted(GRADER_FIELDS)))
    for field in GRADER_FIELDS[g["type"]]:
        if field not in g:
            raise QuestionError("{}: {} grader needs {!r}".format(qid, g["type"], field))
    if g.get("extract", "answer_line") not in EXTRACT_MODES:
        raise QuestionError("{}: extract must be one of {}".format(qid, EXTRACT_MODES))
    for field in ("pattern",):
        if field in g:
            try:
                re.compile(g[field])
            except re.error as exc:
                raise QuestionError("{}: bad regex: {}".format(qid, exc)) from exc
    if g["type"] == "constraints":
        if not g["checks"]:
            raise QuestionError("{}: constraints grader needs at least one check".format(qid))
        for check in g["checks"]:
            kind = check.get("kind")
            if kind not in CHECK_KINDS:
                raise QuestionError("{}: unknown check kind {!r}".format(qid, kind))
            for field in CHECK_KINDS[kind]:
                if field not in check:
                    raise QuestionError("{}: check {} needs {!r}".format(qid, kind, field))
    if g["type"] == "judge" and not g["key_points"]:
        raise QuestionError("{}: judge grader needs key points".format(qid))


def parse(lines: list[str]) -> list[Question]:
    out: list[Question] = []
    seen: set[str] = set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if not line.isascii():
            raise QuestionError("line {}: non-ASCII text (repo rule)".format(n))
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise QuestionError("line {}: {}".format(n, exc)) from exc
        for field in ("id", "category", "prompt", "max_tokens", "grader", "reference"):
            if raw.get(field) in (None, ""):
                raise QuestionError("line {}: missing {!r}".format(n, field))
        qid = raw["id"]
        if qid in seen:
            raise QuestionError("duplicate id {}".format(qid))
        seen.add(qid)
        if raw["category"] not in CATEGORIES:
            raise QuestionError("{}: category must be one of {}".format(qid, CATEGORIES))
        if not isinstance(raw["max_tokens"], int) or not 1 <= raw["max_tokens"] <= MAX_TOKENS_LIMIT:
            raise QuestionError("{}: max_tokens must be 1..{}".format(qid, MAX_TOKENS_LIMIT))
        _check_grader(qid, raw["grader"])
        out.append(Question(
            id=qid, category=raw["category"], prompt=raw["prompt"], max_tokens=raw["max_tokens"],
            grader=raw["grader"], reference=raw["reference"], source=raw.get("source", "inferno"),
        ))
    return out


def load(path: Path | None = None) -> list[Question]:
    return parse((path or QUESTIONS_PATH).read_text().splitlines())
