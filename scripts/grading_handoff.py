"""Grading day: measure the deployed stack the way the TAs will, then write the submission text.

  python3 scripts/grading_handoff.py --key-file ~/inferno-grader-key.txt     # reads PublicAlbDns
  python3 scripts/grading_handoff.py --alb-dns localhost:8080 --key-file K --out /tmp/x.txt  # local

What the TAs do: their own copies of the two original Artillery files against the bare
PublicAlbDns (POST /v1/chat, max_tokens 200, stream false, timeout 180 s) with ONE change:
an `Authorization: Bearer <grader key>` header (authentication stays on). After collapse
they wait a few minutes and send one normal request. The key: scripts/mint_api_key.py --aws
--table-from-stack --role grader --tier grader --save-to <0600 file>.

Steps:
  1. PublicAlbDns from the stack outputs (or --alb-dns).
  2. The ORIGINAL course-originals/scripts/measure_throughput.py, unmodified, with ALB_DNS set
     and no --url, so it picks the host exactly as the notebook does. The only addition is the
     Authorization header, injected into its httpx client at run time (the key goes to the child
     through the environment, never argv, stdout or a file we write). Fails (exit 1) if its
     "Target:" line is not http://<PublicAlbDns>, or if any request failed (a 401 included).
  3. Max sustainable rate = slots / seconds per request at full load (the script's own Little's
     Law line, recomputed from the printed numbers for more digits). Collapse spec = about 3.5x
     that rate over 60 s; containment = about 0.35x over 240 s (conservative: classmates may be
     on the UI too, though the UI uses only the Smart pool). Durations = the original files'.
  4. Writes the submission text (items 1-6) and the raw measure output to local files.

Read-only on AWS (DescribeStacks). Sends 1 warm-up + 3 + 4 = 8 requests to the stack.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MEASURE = REPO / "course-originals" / "scripts" / "measure_throughput.py"
STACK_NAME = "LlmServingStack"
SLOTS = 4                      # grading profile: inference_slots 4 (aws_up.sh verify checks it)
COLLAPSE_X, COLLAPSE_S = 3.5, 60          # collapse well above capacity: failures must show, 60 s phase
CONTAINMENT_X, CONTAINMENT_S = 0.35, 240  # containment conservative: all 2xx even with jitter, 240 s phase
AUTH_HEADER = "Authorization"
KEY_ENV = "INFERNO_GRADER_KEY"   # child-process only
# Runs the original script unmodified; adds only the Authorization header to its httpx client.
BOOT = """
import os, runpy, sys
import httpx
_init = httpx.AsyncClient.__init__
def _with_key(self, *a, **kw):
    headers = dict(kw.pop("headers", None) or {})
    headers["Authorization"] = "Bearer " + os.environ["INFERNO_GRADER_KEY"]
    _init(self, *a, headers=headers, **kw)
httpx.AsyncClient.__init__ = _with_key
script = sys.argv[1]
sys.argv = [script] + sys.argv[2:]
runpy.run_path(script, run_name="__main__")
"""
# The original files as the TAs run them (course-originals/load-test, unmodified).
ORIGINAL_COLLAPSE = (30, 60)
ORIGINAL_CONTAINMENT = (12, 240)
DEFAULT_OUT = REPO / "docs" / "GRADING_SUBMISSION.txt"   # docs/ is git-ignored: local only


class HandoffError(RuntimeError):
    pass


@dataclass
class Measured:
    target: str
    slots: int
    single_ok: int
    single_failed: int
    full_ok: int
    full_failed: int
    single_s: float
    single_tps: float
    single_ttft_ms: float
    full_s: float
    full_tps: float
    full_ttft_ms: float
    aggregate_tps: float

    @property
    def max_rate(self) -> float:
        return self.slots / self.full_s


def _num(pattern: str, text: str, what: str) -> str:
    m = re.search(pattern, text, re.MULTILINE)
    if not m:
        raise HandoffError("measure output has no {} line".format(what))
    return m.group(1)


def parse_measure(text: str) -> Measured:
    """The original script's printout -> numbers. Raises HandoffError on a failed or partial run."""
    failed = re.search(r"^.*: all \d+ requests failed.*$", text, re.MULTILINE)
    if failed:
        raise HandoffError("measure: every request in a phase failed: " + failed.group(0).strip())
    target = _num(r"^Target: (\S+)", text, "Target:")
    slots = int(_num(r"^Target: \S+\s+slots: (\d+)", text, "slots"))
    p1, sep, p2 = text.partition("Phase 2 -")
    if not sep:
        raise HandoffError("measure output has no Phase 2 (full load) section")

    def phase(block: str, name: str) -> tuple[int, int, float, float, float]:
        ok, failed = _num(r"requests ok / failed\s*: (\d+ / \d+)", block, name + " ok/failed").split(" / ")
        return (int(ok), int(failed),
                float(_num(r"seconds per request \(med\)\s*: ([\d.]+)", block, name + " seconds per request")),
                float(_num(r"tokens/s per request \(med\)\s*: ([\d.]+)", block, name + " tokens/s")),
                float(_num(r"TTFT ms \(median\)\s*: ([\d.]+)", block, name + " TTFT")))

    s_ok, s_failed, s_s, s_tps, s_ttft = phase(p1, "Phase 1")
    f_ok, f_failed, f_s, f_tps, f_ttft = phase(p2, "Phase 2")
    aggregate = float(_num(r"^Aggregate tokens/s at full load\s*: ([\d.]+)", text, "Aggregate tokens/s"))
    return Measured(target, slots, s_ok, s_failed, f_ok, f_failed, s_s, s_tps, s_ttft, f_s, f_tps, f_ttft, aggregate)


def check_measure(m: Measured, alb_dns: str, slots: int = SLOTS) -> list[str]:
    problems = []
    want = "http://" + alb_dns
    if m.target != want:
        problems.append("Target is {} but must be the bare ALB {} (ALB_DNS not picked up?)".format(m.target, want))
    if m.slots != slots:
        problems.append("measured with --slots {}, grading deploys {}".format(m.slots, slots))
    if m.single_failed or m.full_failed:
        problems.append("failed requests: phase 1 {}, phase 2 {} (all must be 200)".format(
            m.single_failed, m.full_failed))
    return problems


@dataclass
class Spec:
    name: str
    arrivals: int
    duration_s: int
    rate: float
    times_capacity: float
    slots_needed: float


def spec(name: str, max_rate: float, factor: float, duration_s: int, full_s: float) -> Spec:
    arrivals = max(1, round(factor * max_rate * duration_s))
    rate = arrivals / duration_s
    return Spec(name, arrivals, duration_s, rate, rate / max_rate, rate * full_s)


def original_spec(name: str, arrivals: int, duration_s: int, max_rate: float, full_s: float) -> Spec:
    rate = arrivals / duration_s
    return Spec(name, arrivals, duration_s, rate, rate / max_rate, rate * full_s)


def collapse_expectation(m: Measured, s: Spec) -> str:
    # At most `slots` run at once (admission_queue_buffer 0); in the phase each slot finishes about
    # duration / full_s requests, plus the ones that arrive when a slot is free.
    served = min(s.arrivals, m.slots * math.ceil(s.duration_s / m.full_s))
    return "about {} x 200 and {} x 429 (Retry-After), 0 x 5xx".format(served, s.arrivals - served)


def submission_text(alb_dns: str, m: Measured, collapse: Spec, containment: Spec,
                    orig_collapse: Spec, orig_containment: Spec, measured_at: str) -> str:
    def spec_line(s: Spec) -> str:
        return ("arrivalCount {} over {} s = {:.3f} requests/s = {:.2f}x the max sustainable rate "
                "(Little's Law: {:.1f} slots needed, {} exist)".format(
                    s.arrivals, s.duration_s, s.rate, s.times_capacity, s.slots_needed, m.slots))

    lines = [
        "Inferno - grading submission (measured {})".format(measured_at),
        "",
        "1. Endpoint and authentication",
        "   export ALB_DNS={}".format(alb_dns),
        "   Every graded request: POST http://$ALB_DNS/v1/chat with the header",
        "     {}: Bearer <grader API key, sent separately>".format(AUTH_HEADER),
        "   Authentication is on: no header (or a wrong key) answers 401. The key is grader tier",
        "   (1,200 rpm, so the load tests measure admission control, not a per-user limit).",
        "   In the Artillery files add, under the post step:",
        "     headers:",
        "       {}: \"Bearer {{{{ $processEnvironment.API_KEY }}}}\"".format(AUTH_HEADER),
        "",
        "2. What serves /v1/chat",
        "   The CPU pool: 1 Fargate task, 4 vCPU, Qwen3.5-2B Q4_K_M, llama-server --parallel {} (4 slots),".format(
            m.slots),
        "   autoscaling off (fixed capacity for the whole window), admission_queue_buffer 0, so at most",
        "   4 requests are in flight. The GPU g4dn.xlarge (Qwen3.5-9B) serves the chat UI, which offers",
        "   Smart only with no overflow to the CPU pool, so classmates on the UI never take a CPU slot.",
        "",
        "3. Measured (original scripts/measure_throughput.py --slots {}, ALB_DNS set, grader key)".format(m.slots),
        "   Target: {}".format(m.target),
        "   one at a time : {:.1f} s per request, {:.1f} tokens/s, TTFT {:.0f} ms".format(
            m.single_s, m.single_tps, m.single_ttft_ms),
        "   4 at once     : {:.1f} s per request, {:.1f} tokens/s each, TTFT {:.0f} ms".format(
            m.full_s, m.full_tps, m.full_ttft_ms),
        "   aggregate     : {:.1f} tokens/s at full load".format(m.aggregate_tps),
        "",
        "4. Max sustainable rate (Little's Law)",
        "   {} slots / {:.1f} s = {:.3f} requests/s".format(m.slots, m.full_s, m.max_rate),
        "",
        "5. Collapse test (about {:.1f}x capacity)".format(COLLAPSE_X),
        "   spec from our numbers : " + spec_line(collapse),
        "   the original file     : " + spec_line(orig_collapse),
        "   expected (our spec): {}. Requests over the 4 slots are refused at once with".format(
            collapse_expectation(m, collapse)),
        "   429 + Retry-After by design (admission control), instead of queueing past the 180 s timeout.",
        "   After the test: the 4 in-flight requests finish within about {:.0f} s; a normal request a".format(
            m.full_s),
        "   few minutes later returns 200 (nothing is queued behind it).",
        "",
        "6. Containment test (about {:.2f}x capacity)".format(CONTAINMENT_X),
        "   spec from our numbers : " + spec_line(containment),
        "   the original file     : " + spec_line(orig_containment),
        "   expected: every request 200, 0 x 429, 0 x 5xx (the in-flight count stays under 4).",
        "",
    ]
    return "\n".join(lines)


def public_alb_dns(stack: str, region: str | None) -> str:
    import boto3  # noqa: PLC0415

    region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    outputs = boto3.client("cloudformation", region_name=region).describe_stacks(StackName=stack)["Stacks"][0]
    found = {o["OutputKey"]: o["OutputValue"] for o in outputs.get("Outputs", [])}
    if "PublicAlbDns" not in found:
        raise HandoffError("stack {} has no PublicAlbDns output".format(stack))
    return found["PublicAlbDns"]


def run_measure(alb_dns: str, key: str, slots: int = SLOTS) -> str:
    # No --url: the original script builds the target from ALB_DNS, as the notebook runs it.
    env = {k: v for k, v in os.environ.items() if k not in ("API_KEY", "AUTHORIZATION")}
    env["ALB_DNS"] = alb_dns
    env[KEY_ENV] = key
    proc = subprocess.run([sys.executable, "-c", BOOT, str(MEASURE), "--slots", str(slots)], env=env,
                          capture_output=True, text=True, timeout=1800)
    if proc.returncode != 0:
        raise HandoffError("measure_throughput.py exited {}: {}".format(
            proc.returncode, proc.stderr[-500:].replace(key, "<key>")))
    return proc.stdout.replace(key, "<key>")


def read_key(key_file: str | None) -> str:
    if key_file:
        path = Path(key_file).expanduser()
        if path.stat().st_mode & 0o077:
            raise HandoffError("{} is readable by others: chmod 600 it".format(path))
        key = path.read_text().strip()
    else:
        key = os.environ.get("API_KEY", "").strip()
    if not key:
        raise HandoffError("no grader key: --key-file <0600 file> or export API_KEY")
    return key


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stack", default=STACK_NAME)
    ap.add_argument("--region")
    ap.add_argument("--alb-dns", help="skip CloudFormation (local rehearsal: localhost:8080)")
    ap.add_argument("--key-file", help="the grader API key (mode 0600 file); default: $API_KEY")
    ap.add_argument("--measure-file", help="parse this saved measure output instead of running it")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)

    try:
        alb = args.alb_dns or public_alb_dns(args.stack, args.region)
        if "/" in alb or "://" in alb:
            raise HandoffError("ALB DNS must be a bare host, got {!r}".format(alb))
        text = Path(args.measure_file).read_text() if args.measure_file else run_measure(alb, read_key(args.key_file))
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        raw = out.with_name(out.stem + "-measure.txt")
        if not args.measure_file:
            raw.write_text(text)
        print(text.splitlines()[0] if text else "(empty measure output)")
        m = parse_measure(text)
        problems = check_measure(m, alb)
        if problems:
            for p in problems:
                print("FAIL " + p, file=sys.stderr)
            return 1
    except HandoffError as exc:
        print("FAIL " + str(exc), file=sys.stderr)
        return 1

    rate = m.max_rate
    collapse = spec("collapse", rate, COLLAPSE_X, COLLAPSE_S, m.full_s)
    containment = spec("containment", rate, CONTAINMENT_X, CONTAINMENT_S, m.full_s)
    orig_c = original_spec("collapse", *ORIGINAL_COLLAPSE, rate, m.full_s)
    orig_k = original_spec("containment", *ORIGINAL_CONTAINMENT, rate, m.full_s)
    when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    out.write_text(submission_text(alb, m, collapse, containment, orig_c, orig_k, when))
    os.chmod(out, 0o600)
    print("OK   max sustainable {:.3f} req/s; collapse {} in {} s ({:.1f}x), containment {} in {} s ({:.2f}x)".format(
        rate, collapse.arrivals, collapse.duration_s, collapse.times_capacity,
        containment.arrivals, containment.duration_s, containment.times_capacity))
    print("wrote {}{}".format(out, "" if args.measure_file else " and " + str(raw)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
