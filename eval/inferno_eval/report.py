"""Report: CSVs, charts and SUMMARY.txt from saved files only (no model needed).

results/eval/
  eval.csv          one row per (model, question), run 0: grade + per-answer timings
  summary.csv       one row per model: pass rate (+ Wilson 95% CI), per category,
                    truncation, answer-level TTFT p50/p99 and tok/s, cost
  pairs.csv         paired comparison of every two models on the same questions
  variance.csv      the 12-item subset asked 3 times: pass rate per run, flips
  charts/*.png      quality by category, quality vs cost, speed
  SUMMARY.txt       the numbers above in plain text (ASCII)
"""

from __future__ import annotations

import csv
import json
import math
import statistics
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from inferno_eval.collect import answers_path, latest_by_key, read_jsonl
from inferno_eval.config import RESULTS_DIR, EvalConfig
from inferno_eval.cost import CostRow, cost_rows
from inferno_eval.grade import grades_path
from inferno_eval.questions import CATEGORIES, Question
from inferno_eval.speed import load_speed

CAT_SHORT = {"reasoning": "reason", "math": "math", "coding": "code", "factual": "fact",
             "instruction_following": "instr", "summarization": "summ"}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def nearest_rank(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def binom_two_sided(k: int, n: int) -> float:
    """Exact two-sided sign test p-value (McNemar exact) for k of n discordant pairs."""
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(0, min(k, n - k) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def quality_models(cfg: EvalConfig, results: Path) -> list[str]:
    """Models with their own grades (quality_from rows share another model's)."""
    return [k for k, m in cfg.models.items() if not m.quality_from and grades_path(k, results).exists()]


def model_summary(key: str, qs: list[Question], results: Path) -> dict[str, Any]:
    grades = {(r["id"], r["run"]): r for r in read_jsonl(grades_path(key, results))}
    answers = latest_by_key(read_jsonl(answers_path(key, results)))
    main = [grades[(q.id, 0)] for q in qs if (q.id, 0) in grades]
    graded = [r for r in main if r["passed"] is not None]
    k = sum(bool(r["passed"]) for r in graded)
    lo, hi = wilson(k, len(graded))
    out: dict[str, Any] = {"model": key, "questions": len(main), "graded": len(graded), "passed": k,
                           "pass_rate": round(k / len(graded), 3) if graded else None,
                           "ci95_low": round(lo, 3), "ci95_high": round(hi, 3),
                           "pending_or_ungraded": len(main) - len(graded),
                           "answer_errors": sum(1 for r in main if r.get("answer_error")),
                           "truncated": sum(1 for r in main if r.get("finish") == "length")}
    for cat in CATEGORIES:
        rows = [r for r in graded if r["category"] == cat]
        out["pass_" + CAT_SHORT[cat]] = round(sum(bool(r["passed"]) for r in rows) / len(rows), 2) if rows else None
    judged = [r["judge_score"] for r in main if r.get("judge_score") is not None]
    out["judge_mean_1to5"] = round(statistics.mean(judged), 2) if judged else None
    run0 = [a for (_, run), a in answers.items() if run == 0 and a.get("error") is None]
    ttft = [a["client_ttft_ms"] for a in run0 if a.get("client_ttft_ms") is not None]
    tps = [a["tokens_per_second"] for a in run0 if a.get("tokens_per_second")]
    out.update(answer_ttft_p50_ms=nearest_rank(ttft, 50), answer_ttft_p99_ms=nearest_rank(ttft, 99),
               answer_tps_median=round(statistics.median(tps), 2) if tps else None,
               mean_output_tokens=round(statistics.mean(a["output_tokens"] for a in run0), 1) if run0 else None,
               answer_seconds_median=round(statistics.median(a["total_ms"] for a in run0) / 1000, 2) if run0 else None)
    return out


def pairs(keys: list[str], qs: list[Question], results: Path) -> list[dict[str, Any]]:
    passed = {k: {r["id"]: r["passed"] for r in read_jsonl(grades_path(k, results)) if r["run"] == 0}
              for k in keys}
    out = []
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            common = [q.id for q in qs if passed[a].get(q.id) is not None and passed[b].get(q.id) is not None]
            a_only = [x for x in common if passed[a][x] and not passed[b][x]]
            b_only = [x for x in common if passed[b][x] and not passed[a][x]]
            # The same test on the code-graded items only: does the difference survive
            # without the judge's verdicts?
            prog = {q.id for q in qs if q.programmatic}
            pa, pb = [x for x in a_only if x in prog], [x for x in b_only if x in prog]
            out.append({"a": a, "b": b, "common": len(common), "a_only": len(a_only), "b_only": len(b_only),
                        "both": sum(1 for x in common if passed[a][x] and passed[b][x]),
                        "neither": sum(1 for x in common if not passed[a][x] and not passed[b][x]),
                        "mcnemar_exact_p": round(binom_two_sided(len(a_only), len(a_only) + len(b_only)), 4),
                        "programmatic_common": sum(1 for x in common if x in prog),
                        "programmatic_a_only": len(pa), "programmatic_b_only": len(pb),
                        "programmatic_mcnemar_exact_p": round(binom_two_sided(len(pa), len(pa) + len(pb)), 4),
                        "a_only_ids": " ".join(a_only), "b_only_ids": " ".join(b_only)})
    return out


def variance(keys: list[str], results: Path) -> list[dict[str, Any]]:
    out = []
    for k in keys:
        rows = read_jsonl(grades_path(k, results))
        runs = sorted({r["run"] for r in rows})
        if len(runs) < 2:
            continue
        subset = {r["id"] for r in rows if r["run"] > 0}
        per_run = {}
        for run in runs:
            rr = [r for r in rows if r["run"] == run and r["id"] in subset and r["passed"] is not None]
            per_run[run] = (sum(bool(r["passed"]) for r in rr), len(rr))
        flips = []
        for qid in sorted(subset):
            vals = {r["passed"] for r in rows if r["id"] == qid and r["passed"] is not None}
            if len(vals) > 1:
                flips.append(qid)
        out.append({"model": k, "items": len(subset), "runs": len(runs),
                    "pass_per_run": " ".join("{}/{}".format(*per_run[r]) for r in runs),
                    "items_that_flip": len(flips), "flip_ids": " ".join(flips)})
    return out


def write_csv(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    rows = list(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        if not rows:
            return
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        for r in rows:
            w.writerow({k: "" if v is None else v for k, v in r.items()})


def eval_rows(keys: list[str], results: Path) -> list[dict[str, Any]]:
    out = []
    for k in keys:
        answers = latest_by_key(read_jsonl(answers_path(k, results)))
        for r in read_jsonl(grades_path(k, results)):
            if r["run"] != 0:
                continue
            a = answers.get((r["id"], 0), {})
            out.append({"model": k, "id": r["id"], "category": r["category"], "grader": r["grader"],
                        "passed": r["passed"], "judge_score": r.get("judge_score"), "detail": r["detail"][:160],
                        "output_tokens": a.get("output_tokens"), "finish": a.get("finish"),
                        "client_ttft_ms": a.get("client_ttft_ms"), "total_ms": a.get("total_ms"),
                        "tokens_per_second": a.get("tokens_per_second")})
    return out


def charts(summaries: list[dict[str, Any]], costs: list[CostRow], speeds: dict[str, dict[str, Any] | None],
           out: Path, quality_of: dict[str, str]) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out.mkdir(parents=True, exist_ok=True)
    made = []
    # 1. quality by category
    fig, ax = plt.subplots(figsize=(9, 4.5))
    width = 0.8 / max(1, len(summaries))
    for i, s in enumerate(summaries):
        vals = [(s["pass_" + CAT_SHORT[c]] or 0) * 100 for c in CATEGORIES]
        xs = [j + i * width for j in range(len(CATEGORIES))]
        ax.bar(xs, vals, width, label="{} (overall {:.0f}%)".format(s["model"], (s["pass_rate"] or 0) * 100))
    ax.set_xticks([j + width * (len(summaries) - 1) / 2 for j in range(len(CATEGORIES))])
    ax.set_xticklabels([c.replace("_", "\n") for c in CATEGORIES])
    ax.set_ylabel("pass rate (%)")
    ax.set_ylim(0, 105)
    ax.set_title("Quality by category (10 questions each, run 0)")
    ax.legend(loc="lower left", fontsize=8)
    fig.tight_layout()
    made.append(out / "quality_by_category.png")
    fig.savefig(made[-1], dpi=120)
    plt.close(fig)
    # 2. quality vs cost ($ per 1M output tokens: no answer-length assumption)
    by_model = {s["model"]: s for s in summaries}
    fig, ax = plt.subplots(figsize=(7, 4.5))
    for c in costs:
        model_q = by_model.get(quality_of.get(c.model, c.model))
        if c.usd_per_1m_output_tokens is None or model_q is None or model_q["pass_rate"] is None:
            continue
        y = model_q["pass_rate"] * 100
        err = [[y - model_q["ci95_low"] * 100], [model_q["ci95_high"] * 100 - y]]
        ax.errorbar(c.usd_per_1m_output_tokens, y, yerr=err, fmt="o", capsize=4)
        ax.annotate("{} [{}]".format(c.model, c.label), (c.usd_per_1m_output_tokens, y),
                    textcoords="offset points", xytext=(6, 6), fontsize=8)
    ax.set_xlabel("$ per 1M output tokens at full load (compute only)")
    ax.set_ylabel("pass rate (%), 95% CI")
    ax.set_title("Quality vs cost")
    ax.set_xlim(left=0)
    ax.set_ylim(0, 105)
    fig.tight_layout()
    made.append(out / "quality_vs_cost.png")
    fig.savefig(made[-1], dpi=120)
    plt.close(fig)
    # 3. speed (measure_throughput numbers)
    rows = [(k, s) for k, s in speeds.items() if s]
    if rows:
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(10, 4))
        names = ["{}\n[{}]".format(k, s["label"]) for k, s in rows]
        a1.bar(names, [s["single"]["ttft_ms"] for _, s in rows])
        a1.set_ylabel("TTFT ms (median, one request)")
        a1.set_title("Time to first token")
        a2.bar([n + "\nsingle" for n in names], [s["single_tps"] for _, s in rows], label="single request")
        a2.bar([n + "\nfull load" for n in names], [s["aggregate_tps"] for _, s in rows], label="aggregate, all slots")
        a2.set_ylabel("output tokens/s")
        a2.set_title("Throughput (200-token answers)")
        a2.legend(fontsize=8)
        for ax in (a1, a2):
            ax.tick_params(axis="x", labelsize=7)
        fig.tight_layout()
        made.append(out / "speed.png")
        fig.savefig(made[-1], dpi=120)
        plt.close(fig)
    return made


def fmt(v: Any, spec: str = "", none: str = "-") -> str:
    return none if v is None else format(v, spec)


def summary_text(cfg: EvalConfig, summaries: list[dict[str, Any]], prs: list[dict[str, Any]],
                 var: list[dict[str, Any]], costs: list[CostRow], speeds: dict[str, dict[str, Any] | None],
                 agreement: dict[str, Any] | None, meta: dict[str, Any]) -> str:
    L = ["Phase 7a evaluation - SUMMARY (generated by eval/cli.py report; do not edit by hand)",
         "Question set: eval/questions.jsonl, 60 items (10 per category), sha256 {}...".format(
             str(meta.get("questions_sha256", "?"))[:12]),
         "Candidates: production settings through the gateway (temperature 0.7, thinking off), run 0 = every",
         "question once; a 12-item subset was asked 3 times for variance. Judge: {} (temperature 0).".format(
             cfg.judge.key), ""]
    L += ["1. Quality (pass rate on graded items, Wilson 95% CI)", ""]
    L.append("  {:<14} {:>6} {:>13} {:>6} {:>6} {:>6} {:>6} {:>6} {:>6} {:>5} {:>5}".format(
        "model", "pass", "95% CI", "reason", "math", "code", "fact", "instr", "summ", "trunc", "pend"))
    for s in summaries:
        L.append("  {:<14} {:>5}% {:>13} {:>6} {:>6} {:>6} {:>6} {:>6} {:>6} {:>5} {:>5}".format(
            s["model"], fmt(None if s["pass_rate"] is None else round(s["pass_rate"] * 100)),
            "{:.0f}-{:.0f}%".format(s["ci95_low"] * 100, s["ci95_high"] * 100),
            *[fmt(s["pass_" + CAT_SHORT[c]], ".1f") for c in CATEGORIES], s["truncated"], s["pending_or_ungraded"]))
    L += ["  (category columns: fraction of 10; trunc = answers that hit max_tokens; pend = not graded yet)", ""]
    for p in prs:
        L.append("  Paired, same {} questions: only {} right {}, only {} right {}, both {}, neither {}; "
                 "McNemar exact p = {}".format(p["common"], p["a"], p["a_only"], p["b"], p["b_only"], p["both"],
                                               p["neither"], p["mcnemar_exact_p"]))
        L.append("  Code-graded items only ({}, no judge): only {} right {}, only {} right {}; McNemar exact p = {}"
                 .format(p["programmatic_common"], p["a"], p["programmatic_a_only"], p["b"],
                         p["programmatic_b_only"], p["programmatic_mcnemar_exact_p"]))
        L.append("    only {}: {}".format(p["a"], p["a_only_ids"] or "-"))
        L.append("    only {}: {}".format(p["b"], p["b_only_ids"] or "-"))
    for v in var:
        L.append("  Variance ({}): {} items x {} runs, passed per run {}, {} items flip ({})".format(
            v["model"], v["items"], v["runs"], v["pass_per_run"], v["items_that_flip"], v["flip_ids"] or "-"))
    L += ["", "2. Judge validation", ""]
    if agreement:
        h, g = agreement.get("reference_grader", {}), agreement.get("ground_truth", {})
        if g.get("n"):
            L.append("  (1) Judge vs programmatic ground truth ({} items, blind): agree {}, kappa {}, false passes {}, "
                     "false fails {}".format(g["n"], g["agree"], g["kappa"], g["judge_pass_when_wrong"],
                                             g["judge_fail_when_right"]))
            L.append("    by category: " + ", ".join("{} {}/{}".format(k, v["agree"], v["n"])
                                                     for k, v in g["by_category"].items()))
        else:
            L.append("  (1) Judge vs programmatic ground truth: {}".format(g.get("status", "not done")))
        label = h.get("label", "reference grader")
        if h.get("compared"):
            L.append("  (2) Judge vs {} ({} summaries, blind): exact {}, within 1: {}, mean |diff| {}, "
                     "judge - reference {:+}, pass/fail agree {}/{}, kappa {}".format(
                         label, h["compared"], h["exact"], h["within_1"], h["mean_abs_diff"],
                         h["judge_minus_reference_mean"], h["pass_agree"], h["compared"], h["pass_kappa"]))
        else:
            L.append("  (2) Judge vs {}: {}".format(label, h.get("status", "not done")))
        if agreement.get("limitation"):
            L.append("  Limitation: {}.".format(agreement["limitation"]))
    else:
        L.append("  not run")
    L += ["", "3. Speed", "", "  measure_throughput (200-token answers; TTFT/tok-s medians):"]
    L.append("  {:<20} {:<6} {:>5} {:>9} {:>9} {:>9} {:>9}  {}".format(
        "model", "label", "slots", "TTFT ms", "single", "agg t/s", "s/req@4", "source"))
    for k, s in speeds.items():
        if s:
            L.append("  {:<20} {:<6} {:>5} {:>9} {:>9} {:>9} {:>9}  {}".format(
                k, s["label"], s["slots"], fmt(s["single"]["ttft_ms"], ".0f"), fmt(s["single_tps"], ".1f"),
                fmt(s["aggregate_tps"], ".1f"), fmt(s["seconds_per_request_full_load"], ".1f"), s["source"]))
        else:
            L.append("  {:<20} not measured".format(k))
    L += ["", "  Per answer, eval questions (one at a time; client TTFT includes the gateway):"]
    for s in summaries:
        L.append("  {:<14} TTFT p50 {} ms, p99 {} ms (n={}, p99 ~ max), {} tok/s median, {} tokens and {} s "
                 "per answer".format(s["model"], fmt(s["answer_ttft_p50_ms"], ".0f"),
                                     fmt(s["answer_ttft_p99_ms"], ".0f"), s["questions"],
                                     fmt(s["answer_tps_median"], ".1f"), fmt(s["mean_output_tokens"], ".0f"),
                                     fmt(s["answer_seconds_median"], ".1f")))
    L += ["", "4. Cost (compute only; server kept at full load; prices eval/cost.yaml, AWS Price List 2026-12-13)", ""]
    L.append("  {:<20} {:<6} {:>8} {:>8} {:>8} {:>10} {:>9}  {}".format(
        "model", "label", "$/hour", "agg t/s", "tok/ans", "$/1k ans", "$/1M tok", "answer-length basis"))
    for c in costs:
        L.append("  {:<20} {:<6} {:>8} {:>8} {:>8} {:>10} {:>9}  {}".format(
            c.model, c.label, fmt(c.usd_per_hour, ".4f"), fmt(c.aggregate_tps, ".1f"),
            fmt(c.mean_output_tokens, ".0f"), fmt(c.usd_per_1000_answers, ".4f"),
            fmt(c.usd_per_1m_output_tokens, ".2f"), c.tokens_basis))
    L += ["  LOCAL rows: speed measured on the laptop (i7-1165G7, Docker/WSL2), priced as a Fargate 4 vCPU / 8 GB "
          "task.",
          "", "Limitations: single run per question at temperature 0.7 (see variance); 10 items per category",
          "(one question moves a category by 10 points); the judge is the same family as the candidates",
          "(Qwen3.5) and may share their blind spots or prefer their style; a 9B judge grading 2B/4B answers;",
          "summaries are the only judge-scored category. Graders and answers: results/eval/."]
    return "\n".join(L).encode("ascii", "replace").decode() + "\n"


def build(cfg: EvalConfig, qs: list[Question], results: Path = RESULTS_DIR) -> dict[str, Any]:
    keys = quality_models(cfg, results)
    summaries = [model_summary(k, qs, results) for k in keys]
    prs = pairs(keys, qs, results)
    var = variance(keys, results)
    costs = cost_rows(cfg, results)
    speeds = {k: load_speed(cfg, m, results) for k, m in cfg.models.items()}
    agreement_path = results / "judge_agreement.json"
    agreement = json.loads(agreement_path.read_text()) if agreement_path.exists() else None
    meta_path = answers_path(keys[0], results).with_suffix(".meta.json") if keys else None
    meta = json.loads(meta_path.read_text()) if meta_path and meta_path.exists() else {}
    cost_by = {c.model: c for c in costs}
    for s in summaries:
        c = cost_by.get(s["model"])
        s.update(label=c.label if c else None, usd_per_1000_answers=c.usd_per_1000_answers if c else None,
                 usd_per_1m_output_tokens=c.usd_per_1m_output_tokens if c else None)
    write_csv(results / "eval.csv", eval_rows(keys, results))
    write_csv(results / "summary.csv", summaries)
    write_csv(results / "pairs.csv", prs)
    write_csv(results / "variance.csv", var)
    made = charts(summaries, costs, speeds, results / "charts", {k: m.quality_key for k, m in cfg.models.items()})
    text = summary_text(cfg, summaries, prs, var, costs, speeds, agreement, meta)
    (results / "SUMMARY.txt").write_text(text)
    return {"summaries": summaries, "pairs": prs, "charts": made, "text": text}
