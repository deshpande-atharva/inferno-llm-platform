"""Artillery --output JSON -> one results table.

  python3 scripts/summarize_artillery.py results/local-baseline/containment.json
  python3 scripts/summarize_artillery.py a.json b.json --out results/local-baseline/summary.txt

Columns: requests, 200s, 429s, 5xx, 504s, timeouts, response time p50/p95/p99
(seconds) over ALL responses, plus p50/p99 of 2xx responses only when Artillery
recorded them. Read both: a run that turns slow requests into 504s has a
"good-looking" 2xx p99 (survivorship bias, lecture 2 section 3). Artillery's
vusers.failed does not count 504s as failures, so the status columns matter.

The table is printed and written (Markdown table syntax, plain-text file, since
only README.md is committed as .md) to --out, default <dir of first file>/summary.txt.
Existing rows for the same run name are replaced, others are kept.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

TIMEOUT_ERRORS = ("errors.ETIMEDOUT", "errors.ESOCKETTIMEDOUT", "errors.ECONNRESET", "errors.ECONNREFUSED")

COLUMNS = ["run", "requests", "200", "429", "5xx", "504", "timeouts/errors", "p50 s", "p95 s", "p99 s",
           "2xx p50 s", "2xx p99 s"]


def load(path: Path) -> dict:
    data = json.loads(path.read_text())
    if "aggregate" not in data:
        raise ValueError("{}: no 'aggregate' key; is this an artillery --output file?".format(path))
    return data["aggregate"]


def summarize(name: str, aggregate: dict) -> dict:
    counters = aggregate.get("counters", {})
    summaries = aggregate.get("summaries", {})
    codes = {int(k.rsplit(".", 1)[1]): v for k, v in counters.items()
             if k.startswith("http.codes.") and k.rsplit(".", 1)[1].isdigit()}
    errors = {k: v for k, v in counters.items() if k.startswith("errors.")}
    timeouts = sum(v for k, v in errors.items() if k in TIMEOUT_ERRORS)

    def secs(summary_key: str, pct: str):
        s = summaries.get(summary_key) or {}
        value = s.get(pct)
        return None if value is None else value / 1000.0

    return {
        "run": name,
        "requests": counters.get("http.requests", 0),
        "responses": counters.get("http.responses", sum(codes.values())),
        "200": codes.get(200, 0),
        "429": codes.get(429, 0),
        "5xx": sum(v for c, v in codes.items() if 500 <= c < 600),
        "504": codes.get(504, 0),
        "timeouts": timeouts,
        "errors": sum(errors.values()),
        "error_detail": errors,
        "codes": codes,
        "p50": secs("http.response_time", "p50"),
        "p95": secs("http.response_time", "p95"),
        "p99": secs("http.response_time", "p99"),
        "ok_p50": secs("http.response_time.2xx", "p50"),
        "ok_p99": secs("http.response_time.2xx", "p99"),
        "vusers_failed": counters.get("vusers.failed", 0),
    }


def _s(v) -> str:
    return "-" if v is None else "{:.1f}".format(v)


def row(s: dict) -> list[str]:
    errs = "{}".format(s["timeouts"])
    if s["errors"] != s["timeouts"]:
        errs += " / {}".format(s["errors"])
    return [s["run"], str(s["requests"]), str(s["200"]), str(s["429"]), str(s["5xx"]), str(s["504"]), errs,
            _s(s["p50"]), _s(s["p95"]), _s(s["p99"]), _s(s["ok_p50"]), _s(s["ok_p99"])]


def table(rows: list[list[str]]) -> str:
    widths = [max(len(COLUMNS[i]), *(len(r[i]) for r in rows)) for i in range(len(COLUMNS))]

    def line(cells):
        return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)) + " |"

    sep = "|" + "|".join("-" * (w + 2) for w in widths) + "|"
    return "\n".join([line(COLUMNS), sep] + [line(r) for r in rows])


def parse_existing(text: str) -> list[list[str]]:
    rows = []
    for ln in text.splitlines():
        if not ln.startswith("|") or ln.startswith("|-"):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) == len(COLUMNS) and cells[0] != COLUMNS[0]:
            rows.append(cells)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+", type=Path, help="artillery --output JSON file(s)")
    parser.add_argument("--name", action="append",
                        help="run name per file (default: file name without .json); repeat per file")
    parser.add_argument("--out", type=Path, help="summary file (default: <dir of first file>/summary.txt)")
    args = parser.parse_args(argv)

    names = args.name or []
    if names and len(names) != len(args.files):
        parser.error("give one --name per file")
    summaries = [summarize(names[i] if names else f.stem, load(f)) for i, f in enumerate(args.files)]
    new_rows = [row(s) for s in summaries]

    out = args.out or args.files[0].parent / "summary.txt"
    kept = []
    if out.exists():
        new_names = {r[0] for r in new_rows}
        kept = [r for r in parse_existing(out.read_text()) if r[0] not in new_names]
    rendered = table(kept + new_rows)

    print(table(new_rows))
    for s in summaries:
        other = {c: v for c, v in s["codes"].items() if c not in (200, 429) and not 500 <= c < 600}
        if other or s["error_detail"]:
            print("{}: other codes {}  errors {}".format(s["run"], other or "{}", s["error_detail"] or "{}"))
        if s["vusers_failed"] == 0 and (s["5xx"] or s["429"]):
            print("{}: note vusers.failed=0 although {} non-2xx responses were received".format(
                s["run"], s["5xx"] + s["429"]))

    header = ("LOCAL load-test summary (scripts/summarize_artillery.py). Times in seconds.\n"
              "timeouts/errors = client-side timeouts (/ all Artillery errors when different).\n\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(header + rendered + "\n")
    print("\nwritten: {}".format(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
