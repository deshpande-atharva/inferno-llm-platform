"""Validate the judge two ways.

1. Human: export HUMAN_ITEMS judge-graded answers (summaries, run 0) for a person to
   score with the same rubric, blind: items are coded H01..H10, no model name, no judge
   score. results/eval/human/
     to_grade.txt        the items, readable (task, reference, key points, answer)
     human_scores.csv    item,human_score,notes   <- the person fills human_score (1-5)
     key.json            item -> (model, question id); not shown to the grader
2. Ground truth: the judge's blind verdicts on programmatic items (purpose
   "validation") against the programmatic pass/fail.

report() -> agreement numbers (exact, within 1, mean |diff|, pass/fail agreement,
Cohen's kappa). Nothing is computed for items that are not filled in.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from inferno_eval.collect import answers_path, latest_by_key, read_jsonl
from inferno_eval.config import RESULTS_DIR
from inferno_eval.grade import grades_path, judge_path
from inferno_eval.judge import PASS_SCORE
from inferno_eval.questions import Question

HUMAN_ITEMS = 10


def human_dir(results: Path = RESULTS_DIR) -> Path:
    return results / "human"


def pick_items(qs: list[Question], model_keys: list[str], results: Path = RESULTS_DIR) -> list[tuple[str, str]]:
    """Judge-graded questions dealt round-robin across models, so every summary
    question appears once and each model gets an equal share."""
    judged = [q.id for q in qs if q.grader_type == "judge"]
    picks: list[tuple[str, str]] = []
    for i, qid in enumerate(judged[:HUMAN_ITEMS]):
        model = model_keys[i % len(model_keys)]
        a = latest_by_key(read_jsonl(answers_path(model, results))).get((qid, 0))
        if a is None or a.get("error"):
            raise ValueError("{} has no usable answer for {}".format(model, qid))
        picks.append((model, qid))
    return picks


def export(qs: list[Question], model_keys: list[str], results: Path = RESULTS_DIR) -> Path:
    out = human_dir(results)
    out.mkdir(parents=True, exist_ok=True)
    scores = out / "human_scores.csv"
    if scores.exists() and any(r.get("human_score") for r in csv.DictReader(scores.open())):
        raise FileExistsError("{} already has scores; not overwriting".format(scores))
    by_id = {q.id: q for q in qs}
    picks = pick_items(qs, model_keys, results)
    key: dict[str, dict[str, str]] = {}
    blocks = ["Phase 7a judge validation: score each answer 1-5 with the rubric below, then fill",
              "human_scores.csv (column human_score). Do not look at results/eval/judge/ first.", "",
              "5 = every key point, no errors, follows the length rule",
              "4 = key points with at most one minor omission or slight length deviation; no errors",
              "3 = misses one key point, or clearly breaks the length rule, or one small error",
              "2 = misses several key points, or a clear factual error / invented detail",
              "1 = wrong, off-topic, empty, or refuses", ""]
    for n, (model, qid) in enumerate(picks, 1):
        item = "H{:02d}".format(n)
        key[item] = {"model": model, "id": qid}
        q = by_id[qid]
        a = latest_by_key(read_jsonl(answers_path(model, results)))[(qid, 0)]
        blocks += ["=" * 78, "{}   ({})".format(item, qid), "=" * 78, "TASK:", q.prompt, "",
                   "REFERENCE:", q.reference, "", "KEY POINTS:", *["- " + k for k in q.grader["key_points"]],
                   "LENGTH RULE: " + str(q.grader["length_rule"]), "", "ANSWER:", a["text"].strip(), ""]
    (out / "to_grade.txt").write_text("\n".join(blocks).encode("ascii", "replace").decode() + "\n")
    (out / "key.json").write_text(json.dumps(key, indent=2) + "\n")
    with scores.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["item", "human_score", "notes"])
        for item in key:
            w.writerow([item, "", ""])
    return out


def cohen_kappa(a: list[bool], b: list[bool]) -> float | None:
    n = len(a)
    if n == 0:
        return None
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return None if pe == 1 else round((po - pe) / (1 - pe), 3)


def human_agreement(results: Path = RESULTS_DIR) -> dict[str, Any]:
    d = human_dir(results)
    if not (d / "key.json").exists():
        return {"status": "not exported"}
    key = json.loads((d / "key.json").read_text())
    filled = {r["item"]: r for r in csv.DictReader((d / "human_scores.csv").open()) if r.get("human_score", "").strip()}
    pairs = []
    for item, k in key.items():
        if item not in filled:
            continue
        human = int(filled[item]["human_score"])
        if not 1 <= human <= 5:
            raise ValueError("{}: human_score must be 1-5".format(item))
        v = latest_by_key([r for r in read_jsonl(judge_path(k["model"], results)) if r.get("purpose") == "score"
                           and r.get("score") is not None]).get((k["id"], 0))
        pairs.append({"item": item, "model": k["model"], "id": k["id"], "human": human,
                      "judge": v["score"] if v else None, "notes": filled[item].get("notes", "")})
    both = [p for p in pairs if p["judge"] is not None]
    out: dict[str, Any] = {"status": "ok" if len(both) == len(key) else "partial", "items": len(key),
                           "human_filled": len(pairs), "compared": len(both), "pairs": pairs}
    if both:
        diffs = [abs(p["human"] - p["judge"]) for p in both]
        hp = [p["human"] >= PASS_SCORE for p in both]
        jp = [p["judge"] >= PASS_SCORE for p in both]
        out.update(exact=sum(d == 0 for d in diffs), within_1=sum(d <= 1 for d in diffs),
                   mean_abs_diff=round(sum(diffs) / len(diffs), 2),
                   judge_minus_human_mean=round(sum(p["judge"] - p["human"] for p in both) / len(both), 2),
                   pass_agree=sum(x == y for x, y in zip(hp, jp, strict=True)), pass_kappa=cohen_kappa(hp, jp))
    return out


def ground_truth_agreement(model_keys: list[str], results: Path = RESULTS_DIR) -> dict[str, Any]:
    pairs = []
    for m in model_keys:
        truth = {(r["id"], r["run"]): r for r in read_jsonl(grades_path(m, results))}
        for v in read_jsonl(judge_path(m, results)):
            if v.get("purpose") != "validation" or v.get("score") is None:
                continue
            t = truth.get((v["id"], int(v["run"])))
            if t is None or t.get("passed") is None:
                continue
            pairs.append({"model": m, "id": v["id"], "category": v["category"], "truth": bool(t["passed"]),
                          "judge_pass": bool(v["passed"]), "judge_score": v["score"]})
    # last verdict per (model, id)
    pairs = list({(p["model"], p["id"]): p for p in pairs}.values())
    if not pairs:
        return {"status": "no validation verdicts", "n": 0}
    t = [p["truth"] for p in pairs]
    j = [p["judge_pass"] for p in pairs]
    by_cat: dict[str, list[int]] = {}
    for p in pairs:
        agg = by_cat.setdefault(p["category"], [0, 0])
        agg[0] += p["truth"] == p["judge_pass"]
        agg[1] += 1
    return {
        "status": "ok", "n": len(pairs), "agree": sum(x == y for x, y in zip(t, j, strict=True)),
        "judge_pass_when_wrong": sum(1 for x, y in zip(t, j, strict=True) if not x and y),
        "judge_fail_when_right": sum(1 for x, y in zip(t, j, strict=True) if x and not y),
        "kappa": cohen_kappa(t, j), "by_category": {k: {"agree": v[0], "n": v[1]} for k, v in sorted(by_cat.items())},
        "pairs": pairs,
    }


def report(model_keys: list[str], results: Path = RESULTS_DIR) -> dict[str, Any]:
    data = {"pass_score": PASS_SCORE, "human": human_agreement(results),
            "ground_truth": ground_truth_agreement(model_keys, results)}
    (results / "judge_agreement.json").write_text(json.dumps(data, indent=2) + "\n")
    return data
