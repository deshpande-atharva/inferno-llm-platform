"""Phase 9 deploys go only through here (scripts/aws_up.sh): a profile always
passes its flags, so "forgot -c inference_autoscaling=true" cannot happen.

  scripts/aws_up.sh deploy --profile production            # prints the cdk command
  scripts/aws_up.sh deploy --profile grading --apply       # runs it (PAID: Phase 9 only)
  scripts/aws_up.sh deploy --profile scenario-B --apply
  scripts/aws_up.sh verify --profile production            # reads AWS, exit 1 on a mismatch
  scripts/aws_up.sh unstick [--apply]                       # destroy stuck on an ECS service (aws_teardown.py)

Profiles:
  production   autoscaling ON (fast 1-3 tasks, smart 1-2 + the scale-to-zero schedule), GPU on.
  grading      the TAs' window (the 4-user test): FIXED capacity, 1 fast + 1 smart (GPU) task,
               autoscaling OFF, so no scale-to-zero schedule exists; admission_queue_buffer 0
               (in-flight limit = slots, overload answers 429 instead of 504). Authentication stays ON
               (TAs: "really authenticate"): the TA's Artillery sends a grader-tier API key
               (Authorization: Bearer, scripts/mint_api_key.py --aws --save-to). The UI is Smart only
               (ui_models=smart, gpu_fallback=none): UI users never take a fast-pool slot, the fast
               pool is the TA's Artillery target. --smart-tasks 2 (grading only) runs a second GPU
               task (and host); default 1. Refuses to deploy without an unexpired grader URL token
               (scripts/grader_token.py new; it serves /debug for the TAs).
  scenario-X   our break_scenarios.py SCENARIOS[X] context (A/B: autoscaling off, E: on);
               GPU off (default).

Conformance S8: cdk/stack.py DEFAULTS has inference_autoscaling=false, so the professor's
original break_scenarios.py deploys (no flag) get fixed capacity, like his stack.

--set k=v adds context, but never overrides a key the profile sets (exit 2).
verify uses read-only AWS calls (CloudFormation outputs, ECS services and task
definition, Application Auto Scaling targets and scheduled actions).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
CDK_DIR = REPO / "cdk"
CONTEXT_FILE = CDK_DIR / "cdk.context.json"
STACK_NAME = "LlmServingStack"

BASE_PROFILES: dict[str, dict[str, str]] = {
    "production": {"inference_autoscaling": "true", "gpu_enabled": "true"},
    # admission_queue_buffer 0: local sustained overload gave 5 x 504 with buffer 2 and 0 x 504
    # with buffer 0 (excess requests get a fast 429 instead of waiting past the read timeout).
    "grading": {"inference_autoscaling": "false", "gpu_enabled": "true",
                "inference_count": "1", "inference_count_smart": "1", "admission_queue_buffer": "0",
                # Presentation: classmates use the UI while a TA runs Artillery on /v1/chat (fast pool).
                # Smart only in the UI and no smart -> fast overflow, so the two loads never share slots.
                "gpu_fallback": "none", "ui_models": "smart"},
}
SMART_TASKS = (1, 2)   # grading --smart-tasks: 2 = a second g4dn.xlarge host (see README cost note)
# Grading fallbacks when the GPU pool is in trouble (Smart-only + gpu_fallback=none would leave the
# chat UI with NO working model): ui-fast keeps the GPU service but lets the UI use (and overflow to)
# the fast pool; no-gpu deploys without the GPU service (e.g. no g4dn capacity) and the UI runs on fast.
GRADING_MODES = {
    "smart-only": {},
    "ui-fast": {"ui_models": "fast,smart", "gpu_fallback": "cpu"},
    "no-gpu": {"gpu_enabled": "false", "ui_models": "fast", "gpu_fallback": "cpu"},
}

# verify --profile grading also checks these deployed values (not profile flags: DEFAULTS already set
# them; a stray -c would change what the TAs' measured rates mean).
GRADING_EXPECT = {"INFERENCE_SLOTS": "4", "EXPOSE_DEBUG": "grader"}
GRADING_AUTH_MODES = ("jwt", "api_key")
GRADING_ALB_IDLE_S = 60


def our_scenarios() -> dict[str, Any]:
    tree = ast.parse((REPO / "scripts" / "break_scenarios.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "SCENARIOS" for t in node.targets):
            return ast.literal_eval(node.value)
    raise KeyError("SCENARIOS")


def profile_names() -> list[str]:
    return sorted(BASE_PROFILES) + ["scenario-" + k for k in sorted(our_scenarios())]


def profile_context(profile: str, smart_tasks: int = 1, mode: str = "smart-only") -> dict[str, str]:
    if smart_tasks not in SMART_TASKS:
        raise ValueError("--smart-tasks must be one of {}".format(SMART_TASKS))
    if smart_tasks != 1 and profile != "grading":
        raise ValueError("--smart-tasks is a grading-profile option")
    if mode not in GRADING_MODES:
        raise ValueError("grading mode must be one of {}".format(sorted(GRADING_MODES)))
    if mode != "smart-only" and profile != "grading":
        raise ValueError("--ui-fast / --no-gpu are grading-profile options")
    if mode == "no-gpu" and smart_tasks != 1:
        raise ValueError("--no-gpu runs no GPU task: drop --smart-tasks")
    if profile in BASE_PROFILES:
        ctx = dict(BASE_PROFILES[profile])
        if profile == "grading":
            ctx["inference_count_smart"] = str(smart_tasks)
            ctx.update(GRADING_MODES[mode])
            if mode == "no-gpu":
                ctx.pop("inference_count_smart")
        return ctx
    if profile.startswith("scenario-"):
        scen = our_scenarios().get(profile[len("scenario-"):])
        if scen is not None:
            return {k: str(v) for k, v in scen["context"].items()}
    raise ValueError("unknown profile {!r}; one of {}".format(profile, profile_names()))


def merge_sets(profile: str, sets: list[str], smart_tasks: int = 1, mode: str = "smart-only") -> dict[str, str]:
    ctx = profile_context(profile, smart_tasks, mode)
    for item in sets:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError("--set needs key=value, got {!r}".format(item))
        if key in ctx and ctx[key] != value:
            raise ValueError("--set {} would override profile {} ({}={}); use another profile".format(
                item, profile, key, ctx[key]))
        ctx[key] = value
    return ctx


def grader_token_problems(context_file: Path = CONTEXT_FILE, now: datetime | None = None) -> list[str]:
    doc = json.loads(context_file.read_text()) if context_file.exists() else {}
    if not doc.get("grader_url_sha256"):
        return ["no grader URL token: python3 scripts/grader_token.py new --expires <end of grading>"]
    expires = doc.get("grader_url_expires", "")
    try:
        when = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        return ["grader_url_expires {!r} is not ISO-8601".format(expires)]
    if when <= (now or datetime.now(UTC)):
        return ["the grader URL token expired at {}: rotate (grader_token.py new)".format(expires)]
    return []


def cdk_command(ctx: dict[str, str]) -> list[str]:
    cmd = ["cdk", "deploy", "--require-approval", "never"]
    for key, value in ctx.items():
        cmd += ["-c", "{}={}".format(key, value)]
    return cmd


# --------------------------------------------------------------------------- verify

def evaluate(profile: str, facts: dict[str, Any], now: datetime | None = None,
             smart_tasks: int = 1, mode: str = "smart-only") -> list[str]:
    """Problems with the DEPLOYED stack for this profile (empty = verified).

    facts: fast_target / smart_target (an ECS scalable target exists), smart_service
    (the GPU service exists), fast_desired / smart_desired, scheduled_actions (count),
    gateway_env (the gateway container's environment), alb_idle_timeouts (ALB name -> seconds)."""
    want = profile_context(profile, smart_tasks, mode)
    autoscaling = want.get("inference_autoscaling", "false") == "true"
    problems = []
    if autoscaling:
        if not facts["fast_target"]:
            problems.append("autoscaling is OFF on the fast pool (no scalable target): redeploy with "
                            "aws_up.sh deploy --profile {}".format(profile))
        if facts["smart_service"] and not facts["smart_target"]:
            problems.append("autoscaling is OFF on the smart pool (no scalable target)")
    else:
        if facts["fast_target"] or facts["smart_target"]:
            problems.append("autoscaling is ON (scalable target found); profile {} needs fixed capacity".format(
                profile))
        if facts["scheduled_actions"]:
            problems.append("{} scheduled scaling actions (scale-to-zero) exist".format(facts["scheduled_actions"]))
    if want.get("gpu_enabled") == "true" and not facts["smart_service"]:
        problems.append("no smart (GPU) service: the profile deploys gpu_enabled=true")
    if profile == "grading":
        want_smart = smart_tasks if want.get("gpu_enabled") == "true" else None
        if facts["fast_desired"] != 1 or facts["smart_desired"] != want_smart:
            problems.append("grading needs 1 fast + {} smart task(s), found desired {} + {}".format(
                want_smart or 0, facts["fast_desired"], facts["smart_desired"]))
        env = facts["gateway_env"]
        if env.get("ADMISSION_QUEUE_BUFFER") != want["admission_queue_buffer"]:
            problems.append("grading needs ADMISSION_QUEUE_BUFFER={} on the gateway, found {!r}".format(
                want["admission_queue_buffer"], env.get("ADMISSION_QUEUE_BUFFER")))
        # TAs: authentication must stay on. Anonymous access of any kind fails verify.
        if env.get("AUTH_MODE") not in GRADING_AUTH_MODES:
            problems.append("grading needs authentication ON (AUTH_MODE jwt or api_key), found {!r}".format(
                env.get("AUTH_MODE")))
        if env.get("GRADING_ANONYMOUS_TIER"):
            problems.append("anonymous access is ON (GRADING_ANONYMOUS_TIER={!r}); grading needs it off".format(
                env.get("GRADING_ANONYMOUS_TIER")))
        for key in ("gpu_fallback", "ui_models"):
            if env.get(key.upper()) != want[key]:
                problems.append("grading needs {}={} on the gateway, found {!r}".format(
                    key.upper(), want[key], env.get(key.upper())))
        for key, value in GRADING_EXPECT.items():
            if env.get(key) != value:
                problems.append("grading needs {}={} on the gateway, found {!r}".format(key, value, env.get(key)))
        idle = facts.get("alb_idle_timeouts") or {}
        if not idle:
            problems.append("no ALB idle timeout read")
        for alb, seconds in sorted(idle.items()):
            if seconds != GRADING_ALB_IDLE_S:
                problems.append("grading needs ALB idle timeout {} s, {} has {}".format(
                    GRADING_ALB_IDLE_S, alb, seconds))
        if not env.get("GRADER_URL_SHA256"):
            problems.append("the gateway has no GRADER_URL_SHA256 (grader URL off)")
        else:
            try:
                when = datetime.fromisoformat(env.get("GRADER_URL_EXPIRES", "").replace("Z", "+00:00"))
            except ValueError:
                when = None
            if when is None or when <= (now or datetime.now(UTC)):
                problems.append("the deployed grader URL is expired or has no expiry ({!r})".format(
                    env.get("GRADER_URL_EXPIRES")))
    return problems


def gather_facts(stack: str = STACK_NAME, region: str | None = None) -> dict[str, Any]:
    """Read-only AWS calls. Needs credentials for the account the stack is in."""
    import boto3  # noqa: PLC0415

    region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    cfn = boto3.client("cloudformation", region_name=region)
    outputs = {o["OutputKey"]: o["OutputValue"]
               for o in cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])}
    cluster = outputs["ClusterName"]
    services = {"fast": outputs["InferenceServiceName"], "smart": outputs.get("SmartServiceName"),
                "gateway": outputs["GatewayServiceName"]}
    ecs = boto3.client("ecs", region_name=region)
    names = [n for n in services.values() if n]
    described = {s["serviceName"]: s for s in ecs.describe_services(cluster=cluster, services=names)["services"]}

    def service_name(arn_or_name: str) -> str:
        return arn_or_name.rsplit("/", 1)[-1]

    by_short = {service_name(k): v for k, v in described.items()}
    aas = boto3.client("application-autoscaling", region_name=region)
    resource_ids = ["service/{}/{}".format(cluster, service_name(n)) for n in names]
    targets = aas.describe_scalable_targets(ServiceNamespace="ecs", ResourceIds=resource_ids)["ScalableTargets"]
    targeted = {t["ResourceId"].rsplit("/", 1)[-1] for t in targets}
    actions = aas.describe_scheduled_actions(ServiceNamespace="ecs")["ScheduledActions"]
    actions = [a for a in actions if a["ResourceId"] in resource_ids]
    gw_td = by_short[service_name(services["gateway"])]["taskDefinition"]
    containers = ecs.describe_task_definition(taskDefinition=gw_td)["taskDefinition"]["containerDefinitions"]
    gw_env = {e["name"]: e["value"] for c in containers if c["name"] == "Gateway" for e in c.get("environment", [])}
    elb = boto3.client("elbv2", region_name=region)
    albs = [r["PhysicalResourceId"] for r in cfn.describe_stack_resources(StackName=stack)["StackResources"]
            if r["ResourceType"] == "AWS::ElasticLoadBalancingV2::LoadBalancer"]
    idle = {}
    for arn in albs:
        attrs = elb.describe_load_balancer_attributes(LoadBalancerArn=arn)["Attributes"]
        value = next((a["Value"] for a in attrs if a["Key"] == "idle_timeout.timeout_seconds"), None)
        idle[arn.split("/")[-2]] = int(value) if value is not None else None
    smart = services["smart"]
    return {
        "alb_idle_timeouts": idle,
        "fast_target": service_name(services["fast"]) in targeted,
        "smart_service": bool(smart),
        "smart_target": bool(smart) and service_name(smart) in targeted,
        "fast_desired": by_short[service_name(services["fast"])]["desiredCount"],
        "smart_desired": by_short[service_name(smart)]["desiredCount"] if smart else None,
        "scheduled_actions": len(actions),
        "gateway_env": gw_env,
    }


# --------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="profiles and the -c flags each passes")
    p_dep = sub.add_parser("deploy")
    p_dep.add_argument("--profile", required=True)
    p_dep.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    p_dep.add_argument("--apply", action="store_true", help="run cdk deploy (PAID; Phase 9 only)")
    p_ver = sub.add_parser("verify")
    p_ver.add_argument("--profile", required=True)
    for sp in (p_dep, p_ver):
        sp.add_argument("--smart-tasks", type=int, default=1, choices=SMART_TASKS,
                        help="grading only: GPU tasks (each its own g4dn.xlarge); default 1")
        fallback = sp.add_mutually_exclusive_group()
        fallback.add_argument("--ui-fast", dest="mode", action="store_const", const="ui-fast",
                              help="grading only, GPU trouble: UI offers fast too, smart overflows to fast")
        fallback.add_argument("--no-gpu", dest="mode", action="store_const", const="no-gpu",
                              help="grading only, no GPU capacity: no GPU service, the UI runs on fast")
        sp.set_defaults(mode="smart-only")
    p_ver.add_argument("--stack", default=STACK_NAME)
    p_un = sub.add_parser("unstick", help="cdk destroy stuck on an ECS service: force-deregister, delete, terminate")
    p_un.add_argument("--stack", default=STACK_NAME)
    p_un.add_argument("--apply", action="store_true", help="run the plan (AWS CHANGES); default read-only")
    p_un.add_argument("--wait-s", type=float, default=180.0, help="wait after each step before the next")
    args = ap.parse_args(argv)

    if args.cmd == "unstick":
        sys.path.insert(0, str(REPO / "scripts"))
        import aws_teardown  # noqa: PLC0415

        return aws_teardown.main(args.stack, args.apply, args.wait_s)

    if args.cmd == "list":
        for name in profile_names():
            print("{:<12} {}".format(name, " ".join("-c {}={}".format(k, v)
                                                    for k, v in profile_context(name).items()) or "(DEFAULTS)"))
        return 0
    try:
        if args.cmd == "deploy":
            ctx = merge_sets(args.profile, args.set, args.smart_tasks, args.mode)
        else:
            profile_context(args.profile, args.smart_tasks, args.mode)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.cmd == "deploy":
        if args.profile == "grading":
            problems = grader_token_problems()
            if problems:
                print("refusing to deploy grading: " + "; ".join(problems), file=sys.stderr)
                return 2
        cmd = cdk_command(ctx)
        print("cd cdk && " + " ".join(cmd))
        verify = "scripts/aws_up.sh verify --profile {}{}{}".format(
            args.profile, "" if args.smart_tasks == 1 else " --smart-tasks {}".format(args.smart_tasks),
            "" if args.mode == "smart-only" else " --" + args.mode)
        if not args.apply:
            print("(dry run: add --apply to deploy; then: {})".format(verify))
            return 0
        rc = subprocess.run(cmd, cwd=CDK_DIR).returncode
        if rc == 0:
            print("deployed; check it: " + verify)
        return rc
    problems = evaluate(args.profile, gather_facts(args.stack), smart_tasks=args.smart_tasks, mode=args.mode)
    for p in problems:
        print("FAIL " + p)
    if not problems:
        print("OK   stack {} matches profile {}".format(args.stack, args.profile))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
