"""LLM-as-judge: score answers with a fixed rubric (eval/judge_prompt.txt).

Judge = the strongest model we can run (models.yaml `judge`: Qwen3.5-9B Q4_K_M on
a bare llama-server), temperature 0, fixed seed, thinking off, single-answer
grading (no pairwise comparison, so no position bias), model names never shown.

Two purposes, kept apart in results/eval/judge/<model>.jsonl:
  score       the judge-graded items (summaries): these verdicts ARE the grade.
  validation  a fixed sample of programmatically graded items, judged blind. Agreement
              with the programmatic result measures the judge (judge_validation.py),
              next to 10 blind items scored by a reference grader (a stronger model, not human).
Every verdict stores the prompt's sha256: editing the prompt invalidates old verdicts
(they are re-asked, never mixed).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from inferno_eval.collect import answers_path, latest_by_key, read_jsonl
from inferno_eval.config import EVAL_DIR, RESULTS_DIR, ModelSpec
from inferno_eval.grade import judge_path
from inferno_eval.questions import CATEGORIES, Question
from inferno_eval.targets import Target

PROMPT_PATH = EVAL_DIR / "judge_prompt.txt"
PASS_SCORE = 4
JUDGE_MAX_TOKENS = 200
JUDGE_SAMPLING: dict[str, Any] = {"temperature": 0.0, "top_k": 1}
JUDGE_SEED = 7375
# Validation sample: the first N programmatic items of each category (run 0), N = per_category.
GENERIC_KEY_POINTS = "- The final answer must agree with the reference answer.\n" \
                     "- The answer must follow the format and constraints stated in the task."
GENERIC_LENGTH_RULE = "As stated in the task."


def prompt_template(path: Path = PROMPT_PATH) -> str:
    return path.read_text()


def prompt_sha(template: str) -> str:
    return hashlib.sha256(template.encode()).hexdigest()


def render(template: str, q: Question, answer: str) -> str:
    if q.grader_type == "judge":
        key_points = "\n".join("- " + k for k in q.grader["key_points"])
        length_rule = str(q.grader["length_rule"])
    else:
        key_points, length_rule = GENERIC_KEY_POINTS, GENERIC_LENGTH_RULE
    return template.format(question=q.prompt, reference=q.reference, key_points=key_points,
                           length_rule=length_rule, answer=answer.strip() or "(empty answer)")


VERDICT = re.compile(r"\{[^{}]*\"score\"[^{}]*\}", re.DOTALL)
SCORE_FIRST = re.compile(r"\s*\{\s*\"score\"\s*:\s*([1-5])\s*,")


def parse_verdict(text: str) -> tuple[int | None, str]:
    for m in VERDICT.finditer(text):
        try:
            obj = json.loads(m.group())
        except json.JSONDecodeError:
            continue
        score = obj.get("score")
        if isinstance(score, int | float) and not isinstance(score, bool) and 1 <= score <= 5 \
                and float(score).is_integer():
            return int(score), str(obj.get("reason", ""))[:500]
    # Malformed JSON whose FIRST field is the score (seen once: a reason missing its
    # closing quote). The score is unambiguous; the reason is kept, marked.
    m = SCORE_FIRST.match(text)
    if m:
        return int(m.group(1)), "(regex-parsed, malformed JSON) " + text.strip()[:300]
    return None, "unparseable verdict: " + text.strip()[:200]


def validation_sample(qs: list[Question], per_category: int) -> list[str]:
    out: list[str] = []
    for cat in CATEGORIES:
        out += [q.id for q in qs if q.category == cat and q.programmatic][:per_category]
    return out


def judge_model(model_key: str, qs: list[Question], target: Target, judge: ModelSpec, *,
                validation_per_category: int = 4, results: Path = RESULTS_DIR,
                template: str | None = None, log: Callable[[str], None] = print) -> Path:
    template = template if template is not None else prompt_template()
    sha = prompt_sha(template)
    answers = latest_by_key(read_jsonl(answers_path(model_key, results)))
    if not answers:
        raise FileNotFoundError("no answers for {}".format(model_key))
    out = judge_path(model_key, results)
    out.parent.mkdir(parents=True, exist_ok=True)
    have = {(r["id"], int(r["run"]), r["purpose"]) for r in read_jsonl(out)
            if r.get("prompt_sha256") == sha and r.get("score") is not None}
    by_id = {q.id: q for q in qs}
    sample = set(validation_sample(qs, validation_per_category))
    jobs: list[tuple[Question, int, str, str]] = []
    for (qid, run), a in sorted(answers.items()):
        q = by_id.get(qid)
        if q is None or a.get("error"):
            continue  # an error answer already failed; nothing to judge
        purpose = "score" if q.grader_type == "judge" else ("validation" if qid in sample and run == 0 else "")
        if purpose and (qid, run, purpose) not in have:
            jobs.append((q, run, purpose, a.get("text", "")))
    log("judge {} on {}: {} verdicts to ask -> {}".format(judge.key, model_key, len(jobs), out))
    with out.open("a") as fh:
        for n, (q, run, purpose, text) in enumerate(jobs, 1):
            messages = [{"role": "user", "content": render(template, q, text)}]
            ans = target.ask(messages, JUDGE_MAX_TOKENS)
            score, reason = (None, "judge error: " + str(ans.error)) if not ans.ok else parse_verdict(ans.text)
            if score is None and ans.ok:  # one retry with a nudge, still temperature 0
                messages += [{"role": "assistant", "content": ans.text},
                             {"role": "user", "content": 'Reply with only {"score": <1-5>, "reason": "..."}.'}]
                ans = target.ask(messages, JUDGE_MAX_TOKENS)
                if ans.ok:
                    score, reason = parse_verdict(ans.text)
            row = {"id": q.id, "run": run, "category": q.category, "purpose": purpose, "model": model_key,
                   "score": score, "passed": None if score is None else score >= PASS_SCORE, "reason": reason,
                   "raw": ans.text[:500], "judge": judge.key, "judge_sha256": judge.sha256,
                   "prompt_sha256": sha, "total_ms": ans.total_ms,
                   "at": datetime.now(UTC).isoformat(timespec="seconds")}
            fh.write(json.dumps(row, ensure_ascii=True) + "\n")
            fh.flush()
            log("  [{}/{}] {} run {} ({}): {} in {:.0f} s".format(
                n, len(jobs), q.id, run, purpose, score if score is not None else reason, ans.total_ms / 1000))
    return out
