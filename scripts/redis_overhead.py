"""Redis overhead per request on the LOCAL stack (Phase 3b).

Reads the gateway's `redis_timing` log events (one per admitted request) and
prints p50 / p99 of the time spent on Redis round trips:

  before_first_token  rate-limit check + admission lease (adds to TTFT)
  stream              OTPM charges every otpm_charge_every_n tokens (inline)
  settle + release    reconcile with usage, free both leases (after the answer)
  total               all of it

  python3 scripts/redis_overhead.py                     # docker compose logs, last 30 min
  python3 scripts/redis_overhead.py --since 10m
  python3 scripts/redis_overhead.py --file gateway.log  # a saved log
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_stack  # noqa: E402

FIELDS = (
    ("before first token (check + admission)", "before_first_token_ms"),
    ("  rate-limit check (Lua)", "check_ms"),
    ("  admission lease (Lua)", "admission_ms"),
    ("stream OTPM charges (per request)", "stream_ms"),
    ("settle (reconcile, Lua)", "settle_ms"),
    ("release admission lease", "release_ms"),
    ("total per request", "total_ms"),
)


def parse(lines) -> list[dict]:
    out = []
    for line in lines:
        start = line.find("{")
        if start < 0:
            continue
        try:
            obj = json.loads(line[start:])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("event") == "redis_timing":
            out.append(obj)
    return out


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(pct / 100.0 * len(ordered))) - 1]


def report(events: list[dict]) -> str:
    if not events:
        return "no redis_timing events (is the gateway on Phase 3b with RATE_LIMIT_BACKEND=redis?)"
    backends = sorted({"{}/{}".format(e.get("backend"), e.get("admission_counter")) for e in events})
    calls = [e.get("stream_calls", 0) for e in events]
    lines = [
        "{} requests, backend/admission: {}".format(len(events), ", ".join(backends)),
        "stream charge calls per request: p50 {} / max {}".format(percentile(calls, 50), max(calls)),
        "{:<42} {:>9} {:>9} {:>9}".format("Redis time (ms)", "p50", "p99", "max"),
    ]
    for label, key in FIELDS:
        vals = [float(e[key]) for e in events if e.get(key) is not None]
        if not vals:
            continue
        lines.append("{:<42} {:>9.2f} {:>9.2f} {:>9.2f}".format(
            label, percentile(vals, 50), percentile(vals, 99), max(vals)))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="30m", help="docker compose logs --since (default 30m)")
    ap.add_argument("--file", help="read a saved gateway log instead")
    args = ap.parse_args()
    if args.file:
        lines = Path(args.file).read_text().splitlines()
    else:
        cmd = local_stack.compose_cmd(local_stack.detect_machine()) + [
            "logs", "--no-color", "--no-log-prefix", "--since", args.since, "gateway"]
        lines = subprocess.run(cmd, cwd=local_stack.REPO_ROOT, capture_output=True, text=True,
                               check=True).stdout.splitlines()
    print(report(parse(lines)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
