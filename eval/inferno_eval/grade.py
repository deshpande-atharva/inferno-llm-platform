"""Grade saved answers. Cheap and deterministic, so it is recomputed from scratch.

results/eval/grades/<model>.jsonl  one line per (question, run): the programmatic
grade, or for judge items the judge's verdict (read from results/eval/judge/, which
the expensive judge stage fills; see judge.py). A judge item with no verdict yet
stays passed=None ("pending").
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from inferno_eval.collect import answers_path, latest_by_key, read_jsonl
from inferno_eval.config import RESULTS_DIR
from inferno_eval.graders import CodeRunner, grade
from inferno_eval.questions import Question


def grades_path(model_key: str, results: Path = RESULTS_DIR) -> Path:
    return results / "grades" / "{}.jsonl".format(model_key)


def judge_path(model_key: str, results: Path = RESULTS_DIR) -> Path:
    return results / "judge" / "{}.jsonl".format(model_key)


def grade_model(model_key: str, qs: list[Question], runner: CodeRunner | None, *,
                results: Path = RESULTS_DIR, log: Callable[[str], None] = print) -> list[dict[str, Any]]:
    answers = latest_by_key(read_jsonl(answers_path(model_key, results)))
    if not answers:
        raise FileNotFoundError("no answers for {} in {}".format(model_key, answers_path(model_key, results)))
    verdicts = latest_by_key([v for v in read_jsonl(judge_path(model_key, results)) if v.get("purpose") == "score"])
    by_id = {q.id: q for q in qs}
    rows: list[dict[str, Any]] = []
    for (qid, run), a in sorted(answers.items()):
        q = by_id.get(qid)
        if q is None:
            continue  # a question removed from the set since this answer was collected
        g = grade(q, a.get("text", ""), runner, a.get("error"))
        row: dict[str, Any] = {"id": qid, "run": run, "category": q.category, "model": model_key,
                               "grader": q.grader_type, **g.to_dict(),
                               "output_tokens": a.get("output_tokens"), "finish": a.get("finish"),
                               "answer_error": a.get("error")}
        if q.grader_type == "judge" and a.get("error") is None:
            v = verdicts.get((qid, run))
            if v and v.get("score") is not None:
                row.update(passed=v["passed"], score=float(bool(v["passed"])), judge_score=v["score"],
                           detail="judge {}/5: {}".format(v["score"], v.get("reason", "")[:200]))
            else:
                row.update(passed=None, score=None, detail="pending: no judge verdict yet")
        rows.append(row)
    out = grades_path(model_key, results)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows))
    main = [r for r in rows if r["run"] == 0]
    graded = [r for r in main if r["passed"] is not None]
    log("{}: {} graded of {} (run 0), {} passed, {} pending/ungraded -> {}".format(
        model_key, len(graded), len(main), sum(bool(r["passed"]) for r in graded), len(main) - len(graded), out))
    return rows
