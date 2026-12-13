"""LOCAL stand-in for the CloudWatch dashboard (make dash).

Follows the local stack's logs and prints a terminal dashboard every few seconds:
  - gateway EMF lines (the same lines CloudWatch turns into metrics on AWS):
    TTFTms, OutputTokensPerSecond, SlotsBusy, RequestsQueued, SafetyBlocks,
    UpstreamErrors, and the Phase 3a counters (AdmissionRejected, AuthFailures,
    MaxTokensRejected, InputTooLong, TokenizeFallbacks, ClientDisconnects) and
    Phase 3b: RateLimited429 by LimitType, InFlight (what the admission counter
    believes is running; it stays up after a gateway dies with the naive
    counter, Scenario H), AdmissionLeasesExpired, RateLimiterDegraded;
    Phase 3c: ClientHistoryRejected and the conversation-store counters;
    Phase 6: the Pool dimension. Gauges (SlotsBusy, RequestsQueued, InFlight)
    in the main rows are the FAST pool's (each pool is its own server); once
    another pool shows up, per-pool rows follow, plus PoolFallbacks
  - gateway request_complete log events (status as the GATEWAY saw it)
  - "alb" / "internal-alb" nginx JSON access logs (status as the CLIENT saw it):
    2xx, 429, 5xx, 504. ALB 504s never appear in the gateway's own logs, which
    is exactly the Scenario C lesson: monitor at the edge too.

Window stats cover the last --window seconds (CloudWatch's 1-minute period by
default); totals cover every line read since the dashboard started (including
the --since backfill).

  python3 scripts/local_metrics.py                        # live, Ctrl-C to stop
  python3 scripts/local_metrics.py --duration 30 --no-clear
  python3 scripts/local_metrics.py --file saved.log       # replay a saved log once
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_stack  # noqa: E402

# Phase 3a gateway counters (EMF Count metrics), with their dashboard labels.
COUNTER_METRICS = {
    "AdmissionRejected": "429 overloaded (admission)",
    "MaxTokensRejected": "400 max_tokens too large",
    "InputTooLong": "400 input too long",
    "AuthFailures": "401/403 auth failures",
    "ClientDisconnects": "Client disconnects (cancelled)",
    "TokenizeFallbacks": "/tokenize fallbacks",
    # Phase 3b
    "AdmissionLeasesExpired": "Leases expired (dead task)",
    "RateLimiterDegraded": "Decisions without Redis",
    # Phase 3c
    "ClientHistoryRejected": "400 client assistant turns",
    "ConversationTurns": "Conversation turns saved",
    "HistoryTrimmedMessages": "History messages trimmed",
    "ConversationLockConflicts": "409 conversation busy",
    "ConversationStoreErrors": "Conversation store errors",
}
# RateLimited429 carries a LimitType dimension; shown in this order.
LIMIT_TYPES = ("rpm", "itpm", "otpm", "concurrency", "overloaded")
EMF_METRICS = (
    "TTFTms", "OutputTokensPerSecond", "SlotsBusy", "RequestsQueued", "SafetyBlocks", "UpstreamErrors",
    "RateLimited429", "InFlight", "PoolFallbacks", *COUNTER_METRICS,
)
POOL_GAUGES = ("SlotsBusy", "RequestsQueued", "InFlight")

# Services whose logs the dashboard follows, per machine (mac has no ALB containers).
SERVICES = {
    "windows": ["gateway", "alb", "internal-alb"],
    "mac": ["gateway"],
}


@dataclass
class Event:
    kind: str  # "emf" | "gateway" | "alb"
    ts: float  # seconds since epoch
    data: dict = field(default_factory=dict)


def parse_line(line: str) -> Event | None:
    """One log line -> Event, or None if it is not something the dashboard uses.

    Accepts lines with or without a docker compose "service-1  | " prefix."""
    start = line.find("{")
    if start < 0:
        return None
    try:
        obj = json.loads(line[start:])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    aws = obj.get("_aws")
    if isinstance(aws, dict) and "Timestamp" in aws:
        values = {k: obj[k] for k in EMF_METRICS if isinstance(obj.get(k), (int, float))}
        if not values:
            return None
        if "RateLimited429" in values:
            values["LimitType"] = str(obj.get("LimitType", "unknown"))
        values["Pool"] = str(obj.get("Pool", "fast"))  # Phase 6; older lines = fast
        return Event("emf", aws["Timestamp"] / 1000.0, values)
    component = obj.get("component")
    if component == "gateway" and obj.get("event") == "request_complete":
        return Event("gateway", float(obj.get("ts", 0)), {"status": int(obj.get("status", 0))})
    if component == "alb" and "status" in obj:
        return Event(
            "alb",
            float(obj.get("ts", 0)),
            {
                "alb": obj.get("alb", "public"),
                "status": int(obj["status"]),
                "request_time": float(obj.get("request_time") or 0),
                "uri": obj.get("uri", ""),
            },
        )
    return None


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (CloudWatch-like for small samples)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def summarize(events: list[Event], now: float | None, window_s: float | None) -> dict:
    """Aggregate events. window_s=None means all events (totals)."""
    if window_s is not None and now is not None:
        events = [e for e in events if now - window_s <= e.ts <= now + 1]
    ttft, tps = [], []
    slots, queued, in_flight = [], [], []
    safety = upstream = 0
    counters: Counter = Counter()
    limited: Counter = Counter()
    public, internal, gateway = Counter(), Counter(), Counter()
    pools: dict[str, dict[str, list[float]]] = {}
    fallbacks = 0
    for e in sorted(events, key=lambda ev: ev.ts):
        if e.kind == "emf":
            d = e.data
            pool = d.get("Pool", "fast")
            per = pools.setdefault(pool, {"ttft": [], "tps": [], "slots": [], "queued": [], "in_flight": []})
            for key, name in (("ttft", "TTFTms"), ("tps", "OutputTokensPerSecond"), ("slots", "SlotsBusy"),
                              ("queued", "RequestsQueued"), ("in_flight", "InFlight")):
                if name in d:
                    per[key].append(float(d[name]))
            fallbacks += int(d.get("PoolFallbacks", 0))
            if pool != "fast" and any(name in d for name in POOL_GAUGES):
                continue  # the main gauge rows are the fast pool's
            if "TTFTms" in d:
                ttft.append(float(d["TTFTms"]))
            if "OutputTokensPerSecond" in d:
                tps.append(float(d["OutputTokensPerSecond"]))
            if "SlotsBusy" in d:
                slots.append(float(d["SlotsBusy"]))
            if "RequestsQueued" in d:
                queued.append(float(d["RequestsQueued"]))
            if "InFlight" in d:
                in_flight.append(float(d["InFlight"]))
            if "RateLimited429" in d:
                limited[d.get("LimitType", "unknown")] += int(d["RateLimited429"])
            safety += int(d.get("SafetyBlocks", 0))
            upstream += int(d.get("UpstreamErrors", 0))
            for name in COUNTER_METRICS:
                counters[name] += int(d.get(name, 0))
        elif e.kind == "gateway":
            gateway[status_class(e.data["status"])] += 1
            gateway["all"] += 1
        elif e.kind == "alb":
            # API traffic only: /debug/* probes (make wait, smoke tests) are not requests.
            if not str(e.data.get("uri", "")).startswith("/v1/"):
                continue
            target = internal if e.data["alb"] == "internal" else public
            status = e.data["status"]
            target["all"] += 1
            target[status_class(status)] += 1
            if status in (429, 502, 503, 504):
                target[str(status)] += 1
    return {
        "ttft_p50": percentile(ttft, 50),
        "ttft_p99": percentile(ttft, 99),
        "tps_avg": sum(tps) / len(tps) if tps else None,
        "tps_n": len(tps),
        "slots_now": slots[-1] if slots else None,
        "slots_max": max(slots) if slots else None,
        "queued_now": queued[-1] if queued else None,
        "queued_max": max(queued) if queued else None,
        "safety_blocks": safety,
        "upstream_errors": upstream,
        "counters": {name: counters.get(name, 0) for name in COUNTER_METRICS},
        "limited": {name: limited.get(name, 0) for name in LIMIT_TYPES},
        "in_flight_now": in_flight[-1] if in_flight else None,
        "in_flight_max": max(in_flight) if in_flight else None,
        "public": dict(public),
        "internal": dict(internal),
        "gateway": dict(gateway),
        "pools": {name: pool_summary(per) for name, per in sorted(pools.items())},
        "fallbacks": fallbacks,
    }


def pool_summary(per: dict[str, list[float]]) -> dict:
    return {
        "ttft_p50": percentile(per["ttft"], 50),
        "ttft_p99": percentile(per["ttft"], 99),
        "tps_avg": sum(per["tps"]) / len(per["tps"]) if per["tps"] else None,
        "requests": len(per["ttft"]),
        "slots_now": per["slots"][-1] if per["slots"] else None,
        "queued_now": per["queued"][-1] if per["queued"] else None,
        "in_flight_now": per["in_flight"][-1] if per["in_flight"] else None,
    }


def status_class(status: int) -> str:
    return "{}xx".format(status // 100) if 100 <= status < 600 else "other"


def fmt(value, digits: int = 0) -> str:
    if value is None:
        return "-"
    if digits == 0:
        return "{:.0f}".format(value)
    return "{:.{}f}".format(value, digits)


def render(win: dict, tot: dict, window_s: float, source: str, now: float) -> str:
    rows = [
        ("", "last {:.0f}s".format(window_s), "total"),
        ("Requests at public ALB", win["public"].get("all", 0), tot["public"].get("all", 0)),
        ("  2xx", win["public"].get("2xx", 0), tot["public"].get("2xx", 0)),
        ("  429 (rate limited)", win["public"].get("429", 0), tot["public"].get("429", 0)),
        ("  4xx (all)", win["public"].get("4xx", 0), tot["public"].get("4xx", 0)),
        ("  5xx (all)", win["public"].get("5xx", 0), tot["public"].get("5xx", 0)),
        ("  504 (ALB idle timeout)", win["public"].get("504", 0), tot["public"].get("504", 0)),
        ("  502 (target unreachable)", win["public"].get("502", 0), tot["public"].get("502", 0)),
        ("Internal ALB 504 / 5xx", "{} / {}".format(win["internal"].get("504", 0), win["internal"].get("5xx", 0)),
         "{} / {}".format(tot["internal"].get("504", 0), tot["internal"].get("5xx", 0))),
        ("Gateway completed (2xx/4xx/5xx)", gw_triplet(win["gateway"]), gw_triplet(tot["gateway"])),
        ("TTFT ms p50 / p99", "{} / {}".format(fmt(win["ttft_p50"]), fmt(win["ttft_p99"])),
         "{} / {}".format(fmt(tot["ttft_p50"]), fmt(tot["ttft_p99"]))),
        ("Tokens/s per request (avg)", fmt(win["tps_avg"], 1), fmt(tot["tps_avg"], 1)),
        ("SlotsBusy now / max", "{} / {}".format(fmt(win["slots_now"]), fmt(win["slots_max"])),
         "max {}".format(fmt(tot["slots_max"]))),
        ("RequestsQueued now / max", "{} / {}".format(fmt(win["queued_now"]), fmt(win["queued_max"])),
         "max {}".format(fmt(tot["queued_max"]))),
        ("Safety blocks", win["safety_blocks"], tot["safety_blocks"]),
        ("Upstream errors (gateway)", win["upstream_errors"], tot["upstream_errors"]),
    ]
    rows += [("Gateway: " + label, win["counters"][name], tot["counters"][name])
             for name, label in COUNTER_METRICS.items()]
    rows += [
        ("429 rpm/itpm/otpm/conc/overl", limit_row(win["limited"]), limit_row(tot["limited"])),
        ("InFlight (admission) now / max", "{} / {}".format(fmt(win["in_flight_now"]), fmt(win["in_flight_max"])),
         "max {}".format(fmt(tot["in_flight_max"]))),
    ]
    pools = sorted(set(win.get("pools", {})) | set(tot.get("pools", {})))
    if any(p != "fast" for p in pools):
        empty = pool_summary({"ttft": [], "tps": [], "slots": [], "queued": [], "in_flight": []})
        for name in pools:
            w, t = win["pools"].get(name, empty), tot["pools"].get(name, empty)
            rows += [
                ("[{}] requests / TTFT p50".format(name), "{} / {}".format(w["requests"], fmt(w["ttft_p50"])),
                 "{} / {}".format(t["requests"], fmt(t["ttft_p50"]))),
                ("[{}] tokens/s per request".format(name), fmt(w["tps_avg"], 1), fmt(t["tps_avg"], 1)),
                ("[{}] slots / queued / in-flight".format(name),
                 "{}/{}/{}".format(fmt(w["slots_now"]), fmt(w["queued_now"]), fmt(w["in_flight_now"])), ""),
            ]
        rows.append(("Smart -> fast fallbacks", win["fallbacks"], tot["fallbacks"]))
    header = "Inferno LOCAL dashboard   {}   source: {}".format(time.strftime("%H:%M:%S", time.localtime(now)), source)
    lines = [header, "-" * len(header)]
    for label, w, t in rows:
        lines.append("{:<34} {:>14} {:>14}".format(label, str(w), str(t)))
    edge_5xx = win["public"].get("5xx", 0)
    gw_5xx = win["gateway"].get("5xx", 0)
    if edge_5xx > gw_5xx:
        lines.append("")
        lines.append("! {} 5xx at the ALB vs {} in the gateway: the edge saw failures the app did not.".format(
            edge_5xx, gw_5xx))
    return "\n".join(lines)


def limit_row(c: dict) -> str:
    return "/".join(str(c.get(name, 0)) for name in LIMIT_TYPES)


def gw_triplet(c: dict) -> str:
    return "{}/{}/{}".format(c.get("2xx", 0), c.get("4xx", 0), c.get("5xx", 0))


class LogFollower:
    """Runs `docker compose logs -f` in the background and collects Events."""

    def __init__(self, cmd: list[str]):
        self.cmd = cmd
        self.events: list[Event] = []
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.lines_read = 0

    def start(self) -> None:
        self.proc = subprocess.Popen(
            self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            cwd=local_stack.REPO_ROOT,
        )
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            event = parse_line(line)
            with self.lock:
                self.lines_read += 1
                if event:
                    self.events.append(event)

    def snapshot(self) -> list[Event]:
        with self.lock:
            return list(self.events)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between refreshes (default 5)")
    parser.add_argument("--window", type=float, default=60.0, help="window for rates/percentiles (default 60 s)")
    parser.add_argument("--since", default="5m", help="log backfill passed to docker compose logs (default 5m)")
    parser.add_argument("--duration", type=float, default=0, help="exit after N seconds (0 = run until Ctrl-C)")
    parser.add_argument("--no-clear", action="store_true", help="append frames instead of redrawing the screen")
    parser.add_argument("--file", help="replay a saved log file once instead of following docker compose")
    args = parser.parse_args()

    if args.file:
        events = [e for e in map(parse_line, Path(args.file).read_text().splitlines()) if e]
        now = max((e.ts for e in events), default=time.time())
        print(render(summarize(events, now, args.window), summarize(events, None, None), args.window,
                     args.file, now))
        return 0

    machine = local_stack.detect_machine()
    cmd = local_stack.compose_cmd(machine) + [
        "logs", "-f", "--no-color", "--no-log-prefix", "--since", args.since,
    ] + SERVICES[machine]
    follower = LogFollower(cmd)
    follower.start()
    clear = not args.no_clear and sys.stdout.isatty()
    started = time.time()
    try:
        while True:
            time.sleep(args.interval)
            if follower.proc and follower.proc.poll() not in (None, 0):
                print("docker compose logs exited with code {}: is the stack up? ({})".format(
                    follower.proc.returncode, " ".join(cmd)), file=sys.stderr)
                return 1
            events = follower.snapshot()
            now = time.time()
            frame = render(summarize(events, now, args.window), summarize(events, None, None), args.window,
                           "docker compose logs ({} lines, {} events)".format(follower.lines_read, len(events)), now)
            print(("\033[2J\033[H" if clear else "\n") + frame, flush=True)
            if args.duration and now - started >= args.duration:
                return 0
    except KeyboardInterrupt:
        return 0
    finally:
        follower.stop()


if __name__ == "__main__":
    sys.exit(main())
