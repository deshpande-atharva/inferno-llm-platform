"""Phase 9 AWS rehearsal: the ordered incremental deploys on ONE stack (no destroy between).

Every step deploys the grading profile (fixed 1 fast + 1 GPU task, autoscaling off,
admission_queue_buffer 0) plus that step's scenario settings, and sets the PREVIOUS step's
scenario settings back to their DEFAULTS value in the same deploy, so each scenario runs on base + only its own
settings (as the W12L2 notebook does), with no extra deploys.

  python3 scripts/aws_rehearsal.py steps            # the -c list and aws_up.sh command per step
  python3 scripts/aws_rehearsal.py check            # cdk synth every step (no AWS): guards below
  python3 scripts/aws_rehearsal.py command 3        # one step's aws_up.sh command (prints only)

check (free, no AWS calls) verifies for every step's synthesized template:
  - no ECS scalable target, scaling policy or scheduled action (nothing changes task counts),
  - every CloudWatch alarm action is an SNS topic (alarms only notify),
  - no EventBridge rule or schedule,
  - the fast and smart services have DesiredCount 1,
and prints which task definitions / ALB attributes change from the previous step.
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
STACK = "LlmServingStack"

# Original break_scenarios.py SCENARIOS contexts (+ the W12L2 notebook's B flag), in run order.
STEPS: list[dict[str, Any]] = [
    {"step": 0, "scenario": "base", "own": {}, "tests": "S1-S8 L1-L10 G1 G2 G3 G8, originals, Cognito, "
     "acceptance, measure per pool"},
    {"step": 1, "scenario": "D", "own": {"safety_mode": "input_output"}, "tests": "G7, run D"},
    {"step": 2, "scenario": "B", "own": {"inference_slots": "4", "inference_ctx": "16384",
                                         "alb_idle_timeout_s": "180"}, "tests": "G5 (measure, baseline, run B)"},
    {"step": 3, "scenario": "A", "own": {"inference_slots": "1"},
     "tests": "G4, notebook A part 2 (measure --slots 1, containment, collapse)"},
    {"step": 4, "scenario": "F", "own": {"enable_thinking": "true"}, "tests": "G9"},
    {"step": 5, "scenario": "C", "own": {"alb_idle_timeout_s": "15"}, "tests": "G6, run C"},
]


def literal(path: Path, name: str) -> dict[str, Any]:
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise KeyError(name)


def defaults() -> dict[str, str]:
    return {k: str(v) for k, v in literal(REPO / "cdk" / "stack.py", "DEFAULTS").items()}


def grading() -> dict[str, str]:
    sys.path.insert(0, str(REPO / "scripts"))
    import aws_profiles  # noqa: PLC0415

    return aws_profiles.profile_context("grading")


def step_sets(i: int) -> dict[str, str]:
    """The --set values of step i: its own settings + the previous step's settings back to DEFAULTS."""
    d = defaults()
    sets = {k: d[k] for k in (STEPS[i - 1]["own"] if i > 0 else {})}
    sets.update(STEPS[i]["own"])
    return sets


def effective(i: int) -> dict[str, str]:
    """The stack's settings after step i (each deploy passes its full -c list; cdk falls back to DEFAULTS)."""
    return {**defaults(), **grading(), **step_sets(i)}


def context(i: int) -> dict[str, str]:
    return {**grading(), **step_sets(i)}


def aws_up_command(i: int) -> str:
    sets = " ".join("--set {}={}".format(k, v) for k, v in step_sets(i).items())
    return "scripts/aws_up.sh deploy --profile grading {}--apply".format(sets + " " if sets else "")


def synth(ctx: dict[str, str]) -> dict[str, Any]:
    cmd = ["cdk", "synth", STACK, "--no-notices", "--json"]
    for k, v in ctx.items():
        cmd += ["-c", "{}={}".format(k, v)]
    proc = subprocess.run(cmd, cwd=REPO / "cdk", capture_output=True, text=True, timeout=900)
    if proc.returncode != 0:
        raise RuntimeError("synth failed: " + (proc.stderr or proc.stdout)[-500:])
    return json.loads(proc.stdout)


def guard_problems(template: dict[str, Any]) -> list[str]:
    res = template.get("Resources", {})
    problems = []
    for lid, r in res.items():
        t = r.get("Type", "")
        if t in ("AWS::ApplicationAutoScaling::ScalableTarget", "AWS::ApplicationAutoScaling::ScalingPolicy"):
            problems.append("{} {}".format(t, lid))
        if t == "AWS::ApplicationAutoScaling::ScalableTarget" and r["Properties"].get("ScheduledActions"):
            problems.append("scheduled actions on {}".format(lid))
        if t in ("AWS::Events::Rule", "AWS::Scheduler::Schedule"):
            problems.append("{} {}".format(t, lid))
        if t == "AWS::CloudWatch::Alarm":
            for action in r["Properties"].get("AlarmActions", []) + r["Properties"].get("OKActions", []):
                ref = action.get("Ref") if isinstance(action, dict) else action
                if not (isinstance(ref, str) and res.get(ref, {}).get("Type") == "AWS::SNS::Topic"):
                    problems.append("alarm {} has a non-SNS action {}".format(lid, action))
        if t == "AWS::ECS::Service":
            count = r["Properties"].get("DesiredCount")
            if count not in (1, None):
                problems.append("service {} DesiredCount {}".format(lid, count))
    return problems


def changes(prev: dict[str, Any], cur: dict[str, Any]) -> list[str]:
    """Task definitions and load balancer attributes that differ (=> task replacement / ALB update)."""
    out = []
    pr, cr = prev.get("Resources", {}), cur.get("Resources", {})
    for lid, r in cr.items():
        if r.get("Type") in ("AWS::ECS::TaskDefinition", "AWS::ElasticLoadBalancingV2::LoadBalancer"):
            if lid in pr and json.dumps(pr[lid].get("Properties"), sort_keys=True) != json.dumps(
                    r.get("Properties"), sort_keys=True):
                out.append(lid)
    return sorted(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("steps")
    sub.add_parser("check")
    p_cmd = sub.add_parser("command")
    p_cmd.add_argument("step", type=int, choices=range(len(STEPS)))
    args = ap.parse_args(argv)
    if args.cmd == "command":
        print(aws_up_command(args.step))
        return 0
    if args.cmd == "steps":
        for s in STEPS:
            i = s["step"]
            print("step {} ({}): {}".format(i, s["scenario"], s["tests"]))
            print("  -c " + " -c ".join("{}={}".format(k, v) for k, v in context(i).items()))
            print("  " + aws_up_command(i))
        return 0
    rc, prev = 0, None
    for s in STEPS:
        i = s["step"]
        tpl = synth(context(i))
        problems = guard_problems(tpl)
        delta = changes(prev, tpl) if prev else ["(first deploy)"]
        print("step {} ({}): synth OK; {}; changes: {}".format(
            i, s["scenario"], "guards OK" if not problems else "GUARD FAIL " + "; ".join(problems),
            ", ".join(delta) or "none"))
        rc |= bool(problems)
        prev = tpl
    return rc


if __name__ == "__main__":
    sys.exit(main())
