"""Inferno evaluation harness CLI (Phase 7a). Run from the repo root:

  python3 eval/cli.py models                       list models, platforms and prices
  python3 eval/cli.py validate                     check eval/questions.jsonl
  python3 eval/cli.py collect --model qwen35-2b    answers -> results/eval/answers/ (API_KEY env if auth is on)
  python3 eval/cli.py grade --model qwen35-2b      programmatic grades (+ judge verdicts) -> results/eval/grades/
  python3 eval/cli.py judge --model qwen35-2b      LLM judge verdicts -> results/eval/judge/ (judge server up)
  python3 eval/cli.py judge-validate export|report  10 blind items for the reference grader; agreement numbers
  python3 eval/cli.py speed --model qwen35-2b --slots 4   measure_throughput -> results/eval/speed/
  python3 eval/cli.py cost                         cost per 1,000 answers -> results/eval/cost.csv
  python3 eval/cli.py report                       CSV + charts + SUMMARY.txt -> results/eval/

The Makefile wraps these as make eval-* targets.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from inferno_eval import config, questions  # noqa: E402


def cmd_models(args: argparse.Namespace) -> int:
    cfg = config.load()
    print("{:<20} {:<9} {:>6} {:<8} {:<18} {:<6} {}".format(
        "model", "family", "params", "quant", "platform", "label", "target"))
    for m in [*cfg.models.values(), cfg.judge]:
        p = cfg.platforms[m.platform]
        target = m.target.kind + (":" + m.target.pool if m.target.pool else "") + " " + m.target.url_template
        extra = " (quality from {})".format(m.quality_from) if m.quality_from else ""
        print("{:<20} {:<9} {:>5}B {:<8} {:<18} {:<6} {}{}".format(
            m.key, m.family, m.params_b, m.quant, m.platform, p.label, target, extra))
    print()
    for p in cfg.platforms.values():
        price, src = cfg.price(p.key)
        shown = "${:.4f}/h".format(price) if price is not None else "not filled in"
        via = " (priced as {})".format(src.key) if src.key != p.key else ""
        print("{:<18} {:<6} {}{}".format(p.key, p.label, shown, via))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    from collections import Counter

    qs = questions.load()
    cats = Counter(q.category for q in qs)
    types = Counter(q.grader_type for q in qs)
    prog = sum(q.programmatic for q in qs)
    print("{} questions OK ({} graded in code, {} by the judge)".format(len(qs), prog, len(qs) - prog))
    print("  categories: " + ", ".join("{} {}".format(k, v) for k, v in sorted(cats.items())))
    print("  graders:    " + ", ".join("{} {}".format(k, v) for k, v in sorted(types.items())))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    import httpx

    from inferno_eval import collect, targets

    cfg = config.load()
    model = cfg.model(args.model)
    if model.quality_from:
        print("{} reuses the answers of {} (quality_from); collect that one instead".format(
            model.key, model.quality_from))
        return 2
    url = (args.url or model.target.url()).rstrip("/")
    if not url.split("://", 1)[-1]:
        print("no URL for {}: set EVAL_URL (or ALB_DNS) or pass --url".format(model.key))
        return 2
    qs_all = qs = questions.load()
    if args.ids:
        wanted = set(args.ids.split(","))
        qs = [q for q in qs if q.id in wanted]
    timeout = httpx.Timeout(connect=10.0, read=args.timeout_s, write=30.0, pool=10.0)
    with httpx.Client(timeout=timeout, headers=api_headers()) as client:
        target = targets.make_target(model.target.kind, client, url, model.target.pool)
        try:
            out = collect.collect(model, target, url, qs, repeats=args.repeats, fresh=args.fresh, qs_all=qs_all)
        except collect.StaleAnswers as exc:
            print(exc)
            return 2
    rows = collect.latest_by_key(collect.read_jsonl(out)).values()
    bad = [r for r in rows if r.get("error")]
    return 1 if bad else 0


def cmd_grade(args: argparse.Namespace) -> int:
    from inferno_eval import grade, graders

    cfg = config.load()
    keys = [args.model] if args.model else [k for k, m in cfg.models.items() if not m.quality_from]
    try:
        runner: graders.CodeRunner | None = graders.DockerRunner()
    except graders.SandboxUnavailable as exc:
        print("code sandbox unavailable ({}): code items stay ungraded".format(exc))
        runner = None
    qs = questions.load()
    for key in keys:
        cfg.model(key)
        try:
            grade.grade_model(key, qs, runner)
        except FileNotFoundError as exc:
            print("skip {}: {}".format(key, exc))
    return 0


def judge_serves(client, url: str, gguf: str) -> str | None:
    """None if the server at url reports the judge's GGUF, else what it reports."""
    try:
        data = client.get(url + "/v1/models", timeout=10).json()
    except Exception as exc:  # noqa: BLE001 - any failure means "not the judge"
        return "unreachable ({})".format(exc)
    ids = [str(m.get("id", "")) for m in data.get("data", [])]
    return None if any(i.endswith(gguf) for i in ids) else ", ".join(ids) or "no model"


def cmd_judge(args: argparse.Namespace) -> int:
    import httpx

    from inferno_eval import judge, targets

    cfg = config.load()
    keys = [args.model] if args.model else [k for k, m in cfg.models.items() if not m.quality_from]
    url = cfg.judge.target.url()
    qs = questions.load()
    with httpx.Client(timeout=httpx.Timeout(connect=10.0, read=args.timeout_s, write=30.0, pool=10.0)) as client:
        wrong = judge_serves(client, url, cfg.judge.gguf)
        if wrong:
            print("the judge at {} does not serve {}: {}. Start it: make eval-judge-server".format(
                url, cfg.judge.gguf, wrong))
            return 2
        target = targets.OpenAITarget(client, url, sampling=judge.JUDGE_SAMPLING, seed=judge.JUDGE_SEED)
        for key in keys:
            cfg.model(key)
            try:
                judge.judge_model(key, qs, target, cfg.judge, validation_per_category=args.validation_per_category)
            except FileNotFoundError as exc:
                print("skip {}: {}".format(key, exc))
    return 0


def cmd_judge_validate(args: argparse.Namespace) -> int:
    from inferno_eval import judge_validation as jv

    cfg = config.load()
    keys = args.models.split(",") if args.models else [k for k, m in cfg.models.items()
                                                        if not m.quality_from and m.platform == "local-cpu"]
    for k in keys:
        cfg.model(k)
    if args.action == "export":
        out = jv.export(questions.load(), keys)
        print("blind items in {}/to_grade.txt; scores go to {} (item,reference_score,notes), then: "
              "python3 eval/cli.py judge-validate report".format(out, jv.reference_path()))
        return 0
    data = jv.report(keys)
    h, g = data["reference_grader"], data["ground_truth"]
    print("judge vs {}: {} of {} items compared".format(h["label"], h.get("compared", 0), h.get("items", 0)),
          end="")
    if h.get("compared"):
        print(": exact {exact}, within 1 {within_1}, mean |diff| {mean_abs_diff}, judge-reference "
              "{judge_minus_reference_mean:+}, pass/fail agree {pass_agree}, kappa {pass_kappa}".format(**h))
    else:
        print(" ({})".format(h.get("status")))
    if g.get("n"):
        print("judge vs programmatic truth: {agree}/{n} agree, kappa {kappa}, passed wrong answers "
              "{judge_pass_when_wrong}, failed right answers {judge_fail_when_right}".format(**g))
    else:
        print("judge vs programmatic truth: {}".format(g.get("status")))
    return 0


def api_headers() -> dict[str, str]:
    key = (os.environ.get("API_KEY") or "").strip()
    return {"Authorization": "Bearer " + key} if key else {}


def cmd_speed(args: argparse.Namespace) -> int:
    from inferno_eval import speed

    cfg = config.load()
    model = cfg.model(args.model)
    if model.speed_source and not args.force:
        print("{} cites {} (speed_source); pass --force to measure anyway".format(model.key, model.speed_source))
        return 2
    url = (args.url or model.target.url()).rstrip("/")
    print("Target: {}  model: {} (pool {})  slots: {}\n".format(url, model.key, model.target.pool, args.slots))
    data = speed.measure_model(cfg, model, url, args.slots, headers=api_headers(), max_tokens=args.max_tokens,
                               repeats=args.repeats)
    if data is None:
        print("measurement failed (see above)")
        return 1
    print("\naggregate {aggregate_tps} tok/s, single {single_tps} tok/s, {seconds_per_request_full_load} s/request "
          "at full load -> {path}".format(path=speed.speed_path(model.key), **data))
    return 0


def cmd_cost(args: argparse.Namespace) -> int:
    from inferno_eval import cost
    from inferno_eval.config import RESULTS_DIR

    rows = cost.cost_rows(config.load())
    path = cost.write_csv(rows, RESULTS_DIR / "cost.csv")
    print("{:<20} {:<6} {:>9} {:>8} {:>9} {:>11} {:>12}".format(
        "model", "label", "$/hour", "agg t/s", "tok/ans", "$/1k ans", "$/1M tok"))
    for r in rows:
        def f(v, spec):
            return format(v, spec) if v is not None else "-"
        print("{:<20} {:<6} {:>9} {:>8} {:>9} {:>11} {:>12}".format(
            r.model, r.label, f(r.usd_per_hour, ".4f"), f(r.aggregate_tps, ".1f"), f(r.mean_output_tokens, ".0f"),
            f(r.usd_per_1000_answers, ".4f"), f(r.usd_per_1m_output_tokens, ".2f")))
    print("-> {}".format(path))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from inferno_eval import report

    out = report.build(config.load(), questions.load())
    print(out["text"])
    for p in out["charts"]:
        print("chart: {}".format(p))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="list models, platforms and prices").set_defaults(func=cmd_models)
    sub.add_parser("validate", help="check eval/questions.jsonl").set_defaults(func=cmd_validate)
    p = sub.add_parser("collect", help="ask every question, save answers (resumable)")
    p.add_argument("--model", required=True, help="a key of eval/models.yaml")
    p.add_argument("--url", default=None, help="override the model's target URL")
    p.add_argument("--repeats", type=int, default=3,
                   help="runs of the 12-item variance subset (run 0 = every question); default 3")
    p.add_argument("--ids", default=None, help="comma-separated question ids (default: all)")
    p.add_argument("--fresh", action="store_true", help="start over if the question set changed")
    p.add_argument("--timeout-s", type=float, default=600.0, help="read timeout per request")
    p.set_defaults(func=cmd_collect)
    p = sub.add_parser("grade", help="grade saved answers (programmatic + saved judge verdicts)")
    p.add_argument("--model", default=None, help="one model (default: every model with answers)")
    p.set_defaults(func=cmd_grade)
    p = sub.add_parser("judge", help="LLM judge verdicts (score + validation sample), resumable")
    p.add_argument("--model", default=None, help="one model (default: every model with answers)")
    p.add_argument("--validation-per-category", type=int, default=4,
                   help="programmatic items per category judged blind to validate the judge (default 4)")
    p.add_argument("--timeout-s", type=float, default=900.0)
    p.set_defaults(func=cmd_judge)
    p = sub.add_parser("judge-validate", help="reference-grader + ground-truth checks of the judge")
    p.add_argument("action", choices=("export", "report"))
    p.add_argument("--models", default=None, help="comma-separated (default: the local models with answers)")
    p.set_defaults(func=cmd_judge_validate)
    p = sub.add_parser("speed", help="measure_throughput against a model's gateway pool")
    p.add_argument("--model", required=True)
    p.add_argument("--slots", type=int, required=True, help="the pool's inference slots")
    p.add_argument("--url", default=None)
    p.add_argument("--max-tokens", type=int, default=200)
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--force", action="store_true", help="measure even if models.yaml cites a speed_source")
    p.set_defaults(func=cmd_speed)
    sub.add_parser("cost", help="cost per 1,000 answers -> results/eval/cost.csv").set_defaults(func=cmd_cost)
    sub.add_parser("report", help="CSV, charts, SUMMARY.txt from saved files").set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
