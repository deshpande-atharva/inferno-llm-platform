"""Inferno evaluation harness CLI (Phase 7a). Run from the repo root:

  python3 eval/cli.py models                       list models, platforms and prices
  python3 eval/cli.py validate                     check eval/questions.jsonl
  (later steps add: collect, grade, judge-validate, speed, cost, report)

The Makefile wraps these as make eval-* targets.
"""

from __future__ import annotations

import argparse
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="list models, platforms and prices").set_defaults(func=cmd_models)
    sub.add_parser("validate", help="check eval/questions.jsonl").set_defaults(func=cmd_validate)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
