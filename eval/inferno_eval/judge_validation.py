"""Validate the judge two ways. There is NO human validation in this project.

1. Reference grader (REFERENCE_LABEL): BLIND_ITEMS judge-graded answers (summaries,
   run 0), exported blind (coded H01..H10, no model name, no judge score) to
   results/eval/blind/{to_grade.txt, key.json}. A stronger model scored them with the
   same rubric, before any judge verdict was read, into
   results/eval/reference/reference_scores.csv (item,reference_score,notes).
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

BLIND_ITEMS = 10
# Exact wording for every report and doc (user decision 2026-12-13): never "human".
REFERENCE_LABEL = "reference grader: a stronger reference model (not human)"
LIMITATION = "no human validation; judge checked against ground truth + a stronger model"


def blind_dir(results: Path = RESULTS_DIR) -> Path:
    return results / "blind"


def reference_path(results: Path = RESULTS_DIR) -> Path:
    return results / "reference" / "reference_scores.csv"


def pick_items(qs: list[Question], model_keys: list[str], results: Path = RESULTS_DIR) -> list[tuple[str, str]]:
    """Judge-graded questions dealt round-robin across models, so every summary
    question appears once and each model gets an equal share."""
    judged = [q.id for q in qs if q.grader_type == "judge"]
    picks: list[tuple[str, str]] = []
    for i, qid in enumerate(judged[:BLIND_ITEMS]):
        model = model_keys[i % len(model_keys)]
        a = latest_by_key(read_jsonl(answers_path(model, results))).get((qid, 0))
        if a is None or a.get("error"):
            raise ValueError("{} has no usable answer for {}".format(model, qid))
        picks.append((model, qid))
    return picks


def export(qs: list[Question], model_keys: list[str], results: Path = RESULTS_DIR) -> Path:
    out = blind_dir(results)
    out.mkdir(parents=True, exist_ok=True)
    if reference_path(results).exists():
        raise FileExistsError("{} exists: the blind items were already graded; not re-exporting".format(
            reference_path(results)))
    by_id = {q.id: q for q in qs}
    picks = pick_items(qs, model_keys, results)
    key: dict[str, dict[str, str]] = {}
    blocks = ["Phase 7a judge validation: score each answer 1-5 with the rubric below into",
              "results/eval/reference/reference_scores.csv (item,reference_score,notes).",
              "Do not look at results/eval/judge/ or key.json first.", "",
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
    return out


def cohen_kappa(a: list[bool], b: list[bool]) -> float | None:
    n = len(a)
    if n == 0:
        return None
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return None if pe == 1 else round((po - pe) / (1 - pe), 3)


def reference_agreement(results: Path = RESULTS_DIR) -> dict[str, Any]:
    d = blind_dir(results)
    if not (d / "key.json").exists():
        return {"label": REFERENCE_LABEL, "status": "not exported"}
    if not reference_path(results).exists():
        return {"label": REFERENCE_LABEL, "status": "not graded"}
    key = json.loads((d / "key.json").read_text())
    filled = {r["item"]: r for r in csv.DictReader(reference_path(results).open())
              if r.get("reference_score", "").strip()}
    pairs = []
    for item, k in key.items():
        if item not in filled:
            continue
        ref = int(filled[item]["reference_score"])
        if not 1 <= ref <= 5:
            raise ValueError("{}: reference_score must be 1-5".format(item))
        v = latest_by_key([r for r in read_jsonl(judge_path(k["model"], results)) if r.get("purpose") == "score"
                           and r.get("score") is not None]).get((k["id"], 0))
        pairs.append({"item": item, "model": k["model"], "id": k["id"], "reference": ref,
                      "judge": v["score"] if v else None, "notes": filled[item].get("notes", "")})
    both = [p for p in pairs if p["judge"] is not None]
    out: dict[str, Any] = {"label": REFERENCE_LABEL, "status": "ok" if len(both) == len(key) else "partial",
                           "items": len(key), "reference_filled": len(pairs), "compared": len(both),
                           "pairs": pairs}
    if both:
        diffs = [abs(p["reference"] - p["judge"]) for p in both]
        hp = [p["reference"] >= PASS_SCORE for p in both]
        jp = [p["judge"] >= PASS_SCORE for p in both]
        out.update(exact=sum(d == 0 for d in diffs), within_1=sum(d <= 1 for d in diffs),
                   mean_abs_diff=round(sum(diffs) / len(diffs), 2),
                   judge_minus_reference_mean=round(sum(p["judge"] - p["reference"] for p in both) / len(both), 2),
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
    data = {"pass_score": PASS_SCORE, "limitation": LIMITATION,
            "reference_grader": reference_agreement(results),
            "ground_truth": ground_truth_agreement(model_keys, results)}
    (results / "judge_agreement.json").write_text(json.dumps(data, indent=2) + "\n")
    return data
