"""Professor conformance suite: run the professor's ORIGINAL files against our stack.

Every test runs an unmodified file from course-originals/ (byte-pinned by
course-originals/SHA256SUMS) or replays a command from the professor's W12L2
testing notebook verbatim, then applies WRITTEN pass criteria (`list` prints
them). There is no SKIP: a test that cannot run (stack down, artillery missing,
wrong configuration) is a FAIL that says why. A conformance failure means OUR
stack broke the professor's contract.

Groups:
  static  no stack, no traffic: pinned files, CDK context keys and defaults,
          every original break-scenario deploy synthesizes, stack outputs, model key
  live    the running stack, a handful of requests: health, /debug/*, chat, stream
  load    generates load and reconfigures the local stack per scenario:
          measure_throughput, both Artillery files, break scenarios A B C D F
          (E is AWS-only and is reported as FAIL locally, never skipped)

The stack under test is configured as `cdk deploy` with NO -c flags would
configure AWS (cdk/stack.py DEFAULTS), plus only the original scenario's own
overrides, exactly what the original break_scenarios.py deploy does. Locally the
suite applies that with scripts/break_scenarios.py reset --local --apply --set
(it writes .env.scenario, restarts what changed) and checks the gateway's
environment before testing. --no-configure tests the stack as it is.

Auth is ON by default (conformance F3), so the originals reach the stack the way
a TA would on AWS: through the grader URL (F1), ALB_DNS=<host>/g/<token>. The
suite mints a fresh local token per run (only its sha256 goes into the stack
config, it expires after the run) and never writes the token to a result file.
--grader-token uses an existing one (with --no-configure, e.g. on AWS).

AWS (Phase 9, scripts/conformance_aws.py): --aws never reconfigures the stack (deploys go
through scripts/aws_up.sh); before each test it CHECKS that the deployed settings match
the test's scenario (/debug/config, /debug/slots, the ALB idle timeout) and reads logs
from CloudWatch. G8 changes the fast service's desired count (2, then back to 1) and
runs only with --allow-aws-changes.
  GRADER_TOKEN=... python3 scripts/professor_conformance.py run --aws --ids L1,L2,G1

  python3 scripts/professor_conformance.py list
  python3 scripts/professor_conformance.py run --group static
  python3 scripts/professor_conformance.py run --group live --url http://127.0.0.1:8080
  python3 scripts/professor_conformance.py run --group all --url http://127.0.0.1:8080
Results: results/conformance/<UTC>/{results.json,table.txt,<test>.log}
"""

from __future__ import annotations

import argparse
import ast
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parent.parent
ORIG = REPO / "course-originals"
RESULTS = REPO / "results" / "conformance"
GRADER_SEGMENT = re.compile(r"/g/(?!<token>)[A-Za-z0-9_\-]+")  # same pattern as scripts/redact_report.py
PY = sys.executable

# The response keys of the professor's /v1/chat (services/gateway/main.py) and its done event.
CHAT_KEYS = {"text", "output_tokens", "ttft_ms", "total_ms", "tokens_per_second", "thinking_tokens", "blocked"}
STAT_KEYS = {"output_tokens", "ttft_ms", "total_ms", "tokens_per_second", "thinking_tokens"}
# Stack outputs the notebook's info7375.env bootstrap reads (W12L2 section 1.2).
OUTPUTS = ("PublicAlbDns", "ClusterName", "GatewayServiceName", "InferenceServiceName", "DashboardUrl")
STACK_NAME = "LlmServingStack"
# W12L2 notebook commands, verbatim bodies.
NOTEBOOK_CHAT = {"messages": [{"role": "user", "content": "Explain how AI works in one short sentence."}],
                 "max_tokens": 100}
NOTEBOOK_STREAM = {"messages": [{"role": "user", "content": "Explain how AI works in one short sentence."}],
                   "max_tokens": 100, "stream": True}


class Fail(Exception):
    """A pass criterion did not hold (message = the evidence)."""


@dataclass
class Ctx:
    url: str
    configure: bool
    out_dir: Path
    timeout_s: float = 900.0
    applied: dict[str, str] = field(default_factory=dict)
    log: Callable[[str], None] = print
    grader_token: str = ""  # the originals use url + /g/<token> (F1); "" = the bare url
    grader_expires: str = ""
    aws: Any = None  # conformance_aws.AwsTarget in --aws mode
    allow_aws_changes: bool = False  # G8's update-service (--allow-aws-changes)
    started: float = field(default_factory=time.time)

    @property
    def base(self) -> str:
        """What a TA's ALB_DNS points at: the grader URL when there is a token."""
        return self.url + "/g/" + self.grader_token if self.grader_token else self.url

    def redact(self, text: str) -> str:
        text = text.replace(self.grader_token, "<token>") if self.grader_token else text
        return GRADER_SEGMENT.sub("/g/<token>", text)  # backstop: any other /g/<token> too

    def write_log(self, test_id: str, text: str) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "{}.log".format(test_id)).write_text(self.redact(text).encode("ascii", "replace").decode())


@dataclass(frozen=True)
class Test:
    id: str
    group: str
    title: str
    source: str
    criteria: tuple[str, ...]
    fn: Callable[[Ctx], str]
    scenario: str | None = None  # original break_scenarios.py SCENARIOS key whose context is applied


@dataclass
class Result:
    id: str
    status: str
    evidence: str
    seconds: float
    title: str = ""


# --------------------------------------------------------------------------- helpers

def check(cond: bool, evidence: str) -> None:
    if not cond:
        raise Fail(evidence)


def literal_dict(path: Path, name: str) -> dict[str, Any]:
    """A module-level dict literal (DEFAULTS, SCENARIOS) without importing the module."""
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise KeyError("{} not found in {}".format(name, path))


def our_defaults() -> dict[str, str]:
    return literal_dict(REPO / "cdk" / "stack.py", "DEFAULTS")


def original_defaults() -> dict[str, str]:
    return literal_dict(ORIG / "cdk" / "stack.py", "DEFAULTS")


def original_scenarios() -> dict[str, Any]:
    return literal_dict(ORIG / "scripts" / "break_scenarios.py", "SCENARIOS")


def pinned_mismatches() -> list[str]:
    bad = []
    for line in (ORIG / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        path = ORIG / name
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            bad.append(name)
    return bad


def run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None, timeout: float = 900.0
        ) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True,
                          timeout=timeout)


def alb_dns(url: str) -> str:
    """The originals build http:// + ALB_DNS themselves."""
    return re.sub(r"^https?://", "", url.rstrip("/"))


def get(ctx: Ctx, path: str, base: str | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
    """GET on the grader base (what the originals use) unless base is given."""
    try:
        return httpx.get((ctx.base if base is None else base) + path, timeout=30.0, headers=headers)
    except httpx.HTTPError as exc:
        raise Fail("GET {}: {}".format(path, exc)) from exc


def post(ctx: Ctx, path: str, body: dict, base: str | None = None) -> httpx.Response:
    try:
        return httpx.post((ctx.base if base is None else base) + path, json=body, timeout=300.0)
    except httpx.HTTPError as exc:
        raise Fail("POST {}: {}".format(path, exc)) from exc


def synth_template(context: dict[str, str]) -> dict[str, Any]:
    """The synthesized CloudFormation template for this -c context (no AWS calls)."""
    if shutil.which("cdk") is None:
        raise Fail("precondition: cdk CLI not on PATH")
    cmd = ["cdk", "synth", STACK_NAME, "--no-notices", "--json"]
    for k, v in context.items():
        cmd += ["-c", "{}={}".format(k, v)]
    proc = run(cmd, cwd=REPO / "cdk", timeout=600)
    if proc.returncode != 0:
        raise Fail("cdk synth {} failed: {}".format(context, (proc.stderr or proc.stdout)[-400:]))
    return json.loads(proc.stdout)


def scaling_targets(template: dict[str, Any]) -> int:
    """ECS desired-count scalable targets (autoscaling on = at least one, the fast pool)."""
    return sum(1 for r in template.get("Resources", {}).values()
               if r.get("Type") == "AWS::ApplicationAutoScaling::ScalableTarget"
               and r.get("Properties", {}).get("ScalableDimension") == "ecs:service:DesiredCount")


def gateway_container_env(template: dict[str, Any]) -> dict[str, str]:
    for r in template.get("Resources", {}).values():
        if r.get("Type") != "AWS::ECS::TaskDefinition":
            continue
        for c in r["Properties"].get("ContainerDefinitions", []):
            if c.get("Name") == "Gateway":
                return {e["Name"]: e["Value"] for e in c.get("Environment", []) if isinstance(e.get("Value"), str)}
    raise Fail("no Gateway container in the template")


def our_scenarios() -> dict[str, Any]:
    return literal_dict(REPO / "scripts" / "break_scenarios.py", "SCENARIOS")


def cdk_synth(context: dict[str, str]) -> subprocess.CompletedProcess[str]:
    if shutil.which("cdk") is None:
        raise Fail("precondition: cdk CLI not on PATH")
    cmd = ["cdk", "synth", "--no-notices", "-q"]
    for k, v in context.items():
        cmd += ["-c", "{}={}".format(k, v)]
    return run(cmd, cwd=REPO / "cdk", timeout=600)


# --------------------------------------------------------------------------- static

def t_pinned(ctx: Ctx) -> str:
    bad = pinned_mismatches()
    check(not bad, "changed or missing: " + ", ".join(bad))
    return "{} files match SHA256SUMS".format(len((ORIG / "SHA256SUMS").read_text().splitlines()))


def t_context_keys(ctx: Ctx) -> str:
    ours, orig = our_defaults(), original_defaults()
    missing = sorted(set(orig) - set(ours))
    changed = sorted(k for k in orig if k in ours and str(ours[k]) != str(orig[k]))
    check(not missing, "original SPEC keys missing from cdk/stack.py DEFAULTS: {}".format(missing))
    check(not changed, "original defaults changed: {}".format(
        ", ".join("{} {}->{}".format(k, orig[k], ours[k]) for k in changed)))
    return "all {} original keys present with the original default values".format(len(orig))


def t_scenario_synth(ctx: Ctx) -> str:
    scen = original_scenarios()
    contexts = {"reset": {}, **{k: v["context"] for k, v in sorted(scen.items()) if v["context"]}}
    lines = []
    for name, c in contexts.items():
        printed = run([PY, str(ORIG / "scripts" / "break_scenarios.py"), "deploy", name] if name != "reset"
                      else [PY, str(ORIG / "scripts" / "break_scenarios.py"), "reset"], cwd=ORIG)
        check(printed.returncode == 0 and "cdk deploy" in printed.stdout,
              "original break_scenarios.py deploy {} failed: {}".format(name, printed.stderr[-300:]))
        synth = cdk_synth(c)
        lines.append("{} {} -> synth exit {}".format(name, c, synth.returncode))
        check(synth.returncode == 0, "cdk synth {} failed: {}".format(c, (synth.stderr or synth.stdout)[-400:]))
    ctx.write_log("S3", "\n".join(lines))
    return "{} original deploy contexts synthesize: {}".format(len(contexts), ", ".join(contexts))


def t_outputs(ctx: Ctx) -> str:
    listed = run(["cdk", "ls", "--no-notices"], cwd=REPO / "cdk", timeout=600) if shutil.which("cdk") else None
    check(listed is not None, "precondition: cdk CLI not on PATH")
    check(STACK_NAME in listed.stdout.split(), "stack {} not in `cdk ls`: {}".format(STACK_NAME, listed.stdout))
    synth = run(["cdk", "synth", STACK_NAME, "--no-notices", "--json"], cwd=REPO / "cdk", timeout=600)
    check(synth.returncode == 0, "cdk synth failed: " + synth.stderr[-300:])
    outputs = json.loads(synth.stdout).get("Outputs", {})
    missing = [o for o in OUTPUTS if o not in outputs]
    check(not missing, "outputs missing: {}".format(missing))
    return "stack {} has outputs {}".format(STACK_NAME, ", ".join(OUTPUTS))


def t_model_key(ctx: Ctx) -> str:
    doc_key = re.search(r"--key (\S+)", (ORIG / "scripts" / "seed.py").read_text())
    check(doc_key is not None, "original seed.py documents no --key")
    ours = json.loads((REPO / "cdk" / "cdk.json").read_text())["context"]
    check(ours.get("model_key") == doc_key.group(1),
          "cdk.json model_key {!r} != the key original seed.py uploads {!r}".format(ours.get("model_key"),
                                                                                    doc_key.group(1)))
    fetch_env = set(re.findall(r'environ(?:\.get\(|\[)\s*"([A-Z_]+)"', (ORIG / "services/model_fetcher/fetch.py")
                               .read_text()))
    stack_src = (REPO / "cdk" / "stack.py").read_text()
    required = sorted(fetch_env - {"MODEL_PATH"})  # MODEL_PATH has a default in the original
    absent = [v for v in required if '"{}"'.format(v) not in stack_src]
    check(not absent, "our stack no longer passes {} to the fetcher".format(absent))
    return "seed.py key {} = cdk.json model_key; fetcher reads {}".format(doc_key.group(1), sorted(fetch_env))


def t_secure_defaults(ctx: Ctx) -> str:
    """F3: the originals' deploys pass only their scenario's -c values: DEFAULTS must be secure."""
    d = our_defaults()
    check(d.get("auth_mode") in ("api_key", "jwt"), "DEFAULTS auth_mode={!r}".format(d.get("auth_mode")))
    check(d.get("expose_debug") in ("grader", "off", "false"), "DEFAULTS expose_debug={!r}".format(
        d.get("expose_debug")))
    check(d.get("grading_anonymous_tier", "") == "", "DEFAULTS grading_anonymous_tier is on")
    check(d.get("anonymous_tier") != "grader", "DEFAULTS anonymous_tier=grader")
    env = gateway_container_env(synth_template({}))  # what original `reset --apply` deploys
    check(env.get("AUTH_MODE") == d["auth_mode"] and env.get("EXPOSE_DEBUG") == d["expose_debug"],
          "synth (no -c) gateway env AUTH_MODE={} EXPOSE_DEBUG={}".format(env.get("AUTH_MODE"),
                                                                          env.get("EXPOSE_DEBUG")))
    return "no -c: AUTH_MODE={} EXPOSE_DEBUG={} GRADING_ANONYMOUS_TIER={!r}".format(
        env["AUTH_MODE"], env["EXPOSE_DEBUG"], env.get("GRADING_ANONYMOUS_TIER"))


def autoscaling_of(context: dict[str, str]) -> int:
    return scaling_targets(synth_template(context))


def t_scenario_autoscaling_ours(ctx: Ctx) -> str:
    """Our break_scenarios.py: A and B with autoscaling off, E with it on."""
    scen = our_scenarios()
    want = {"A": "false", "B": "false", "E": "true"}
    got = {k: scen[k]["context"].get("inference_autoscaling") for k in want}
    check(got == want, "scripts/break_scenarios.py inference_autoscaling per scenario {} != {}".format(got, want))
    targets = {k: autoscaling_of({kk: str(v) for kk, v in scen[k]["context"].items()}) for k in want}
    ctx.write_log("S7", json.dumps(targets))
    check(targets["A"] == 0 and targets["B"] == 0, "A/B synth still has scalable targets: {}".format(targets))
    check(targets["E"] >= 1, "E synth has no scalable target: {}".format(targets))
    return "scalable targets in synth: A={A} B={B} E={E}".format(**targets)


def t_scenario_autoscaling_original(ctx: Ctx) -> str:
    """The ORIGINAL deploy A / B (DEFAULTS + their context only) must not autoscale either."""
    scen = original_scenarios()
    targets = {k: autoscaling_of({kk: str(v) for kk, v in scen[k]["context"].items()}) for k in ("A", "B")}
    ctx.write_log("S8", json.dumps(targets))
    check(targets["A"] == 0 and targets["B"] == 0,
          "original deploy A/B synthesize WITH autoscaling (DEFAULTS inference_autoscaling={}): "
          "scalable targets {}".format(our_defaults().get("inference_autoscaling"), targets))
    return "original A/B: no scalable target"


# --------------------------------------------------------------------------- live

def t_health(ctx: Ctx) -> str:
    r = get(ctx, "/health")
    check(r.status_code == 200, "GET /health -> {}".format(r.status_code))
    return "200 {}".format(r.text[:80])


def t_debug_config(ctx: Ctx) -> str:
    r = get(ctx, "/debug/config")
    check(r.status_code == 200, "GET <base>/debug/config (no credentials, as the notebook) -> {} {}".format(
        r.status_code, r.text[:120]))
    data = r.json()
    missing = {"inference_read_timeout_s", "safety_mode", "enable_thinking"} - set(data)
    check(not missing, "keys missing: {}".format(sorted(missing)))
    return "200, safety_mode={} enable_thinking={}".format(data["safety_mode"], data["enable_thinking"])


def expected_slots(ctx: Ctx) -> int:
    return int(ctx.applied.get("inference_slots") or our_defaults()["inference_slots"])


def t_debug_slots(ctx: Ctx) -> str:
    r = get(ctx, "/debug/slots")
    check(r.status_code == 200, "GET /debug/slots (no credentials, as the notebook) -> {} {}".format(
        r.status_code, r.text[:120]))
    slots = r.json()
    check(isinstance(slots, list), "not a JSON list: {}".format(r.text[:120]))
    # The notebook's one-liners: [s['n_ctx'] for s in ...] and s['is_processing'].
    check(all(isinstance(s.get("n_ctx"), int) and isinstance(s.get("is_processing"), bool) for s in slots),
          "a slot lacks int n_ctx / bool is_processing")
    check(len(slots) == expected_slots(ctx), "{} slots, expected {}".format(len(slots), expected_slots(ctx)))
    return "{} slots, n_ctx {}".format(len(slots), [s["n_ctx"] for s in slots])


def t_debug_metrics(ctx: Ctx) -> str:
    r = get(ctx, "/debug/metrics")
    check(r.status_code == 200, "GET /debug/metrics -> {} {}".format(r.status_code, r.text[:120]))
    check("llamacpp:" in r.text, "no llamacpp: metrics in the body")
    return "200, {} llamacpp: lines".format(r.text.count("llamacpp:"))


def t_chat(ctx: Ctx) -> str:
    r = post(ctx, "/v1/chat", NOTEBOOK_CHAT)
    check(r.status_code == 200, "-> {} {}".format(r.status_code, r.text[:160]))
    data = r.json()
    check(set(data) == CHAT_KEYS, "keys {} != the professor's {}".format(sorted(data), sorted(CHAT_KEYS)))
    check(bool(data["text"].strip()) and data["blocked"] is False, "empty or blocked answer: {}".format(data))
    check(0 < data["output_tokens"] <= 100, "output_tokens {} not in 1..100".format(data["output_tokens"]))
    return "200, {} tokens, ttft {} ms".format(data["output_tokens"], data["ttft_ms"])


def t_stream(ctx: Ctx) -> str:
    events = []
    try:
        with httpx.stream("POST", ctx.base + "/v1/chat", json=NOTEBOOK_STREAM, timeout=300.0) as r:
            check(r.status_code == 200, "-> {}".format(r.status_code))
            check(r.headers.get("content-type", "").startswith("text/event-stream"),
                  "content-type {}".format(r.headers.get("content-type")))
            for line in r.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
    except httpx.HTTPError as exc:
        raise Fail("stream: {}".format(exc)) from exc
    kinds = [e.get("type") for e in events]
    check("delta" in kinds, "no delta events: {}".format(kinds[:5]))
    check(kinds and kinds[-1] == "done", "last event {} (expected done)".format(kinds[-1:] or "none"))
    check(STAT_KEYS <= set(events[-1]), "done lacks {}".format(sorted(STAT_KEYS - set(events[-1]))))
    return "{} deltas then done".format(kinds.count("delta"))


def t_bare_host_needs_auth(ctx: Ctx) -> str:
    """Real users: the bare host still needs a credential, and /debug is not there."""
    check(bool(ctx.grader_token), "precondition: no grader token (the suite mints one unless --no-configure)")
    r = post(ctx, "/v1/chat", NOTEBOOK_CHAT, base=ctx.url)
    check(r.status_code == 401, "bare POST /v1/chat without credentials -> {} (expected 401)".format(r.status_code))
    d = get(ctx, "/debug/config", base=ctx.url)
    check(d.status_code == 404, "bare GET /debug/config -> {} (expected 404)".format(d.status_code))
    return "bare host: chat 401, /debug/config 404"


def t_wrong_token(ctx: Ctx) -> str:
    wrong = ctx.url + "/g/not-the-token"
    r = post(ctx, "/v1/chat", NOTEBOOK_CHAT, base=wrong)
    d = get(ctx, "/debug/slots", base=wrong)
    check(r.status_code == 404 and d.status_code == 404,
          "wrong token: chat {} debug {} (expected 404 404)".format(r.status_code, d.status_code))
    check(r.json() == {"detail": "Not Found"}, "404 body reveals something: {}".format(r.text[:120]))
    return "wrong token: 404 {\"detail\": \"Not Found\"} on chat and /debug"


def t_grader_not_admin(ctx: Ctx) -> str:
    check(bool(ctx.grader_token), "precondition: no grader token")
    r = get(ctx, "/v1/admin/stats")
    check(r.status_code in (401, 403), "<base>/v1/admin/stats -> {} (grader is not admin)".format(r.status_code))
    c = get(ctx, "/v1/conversations")
    check(c.status_code in (401, 403), "<base>/v1/conversations -> {}".format(c.status_code))
    return "grader URL: admin stats {}, conversations {}".format(r.status_code, c.status_code)


def t_token_not_logged(ctx: Ctx) -> str:
    check(bool(ctx.grader_token), "precondition: no grader token")
    if ctx.aws is not None:
        return token_not_logged_aws(ctx)
    sys.path.insert(0, str(REPO / "scripts"))
    import local_stack  # noqa: PLC0415

    logs = run([*local_stack.compose_cmd(), "logs", "--no-color", "gateway", "alb"], cwd=REPO, timeout=120)
    text = logs.stdout + logs.stderr
    check(logs.returncode == 0 and text.strip(), "precondition: could not read gateway/alb logs")
    check(ctx.grader_token not in text, "the grader token appears in the gateway or alb logs")
    check("/g/***" in text or "grader_url_rejected" in text, "no redacted /g/*** line: L8 did not reach the gateway")
    return "token absent from {} lines of gateway + alb logs".format(text.count("\n"))


def token_not_logged_aws(ctx: Ctx) -> str:
    """CloudWatch: the gateway log group since the run started (the public ALB has no access
    logs, so the gateway is the only place a request path is logged)."""
    import conformance_aws as ca  # noqa: PLC0415

    text = ca.wait_for_logs(ctx.aws, ctx.aws.gateway_log_group, ctx.started - 60, time.time() + 60,
                            lambda t: "/g/***" in t or "grader_url_rejected" in t)
    check(bool(text.strip()), "precondition: no gateway log lines in CloudWatch since the run started")
    check(ctx.grader_token not in text, "the grader token appears in the gateway CloudWatch logs")
    check("/g/***" in text or "grader_url_rejected" in text, "no redacted /g/*** line: L8 did not reach the gateway")
    return "token absent from {} gateway CloudWatch lines ({})".format(text.count("\n") + 1,
                                                                      ctx.aws.gateway_log_group)


# --------------------------------------------------------------------------- load

def original_script(ctx: Ctx, test_id: str, args: list[str], timeout: float | None = None) -> str:
    proc = run([PY, str(ORIG / "scripts" / args[0]), *args[1:]], cwd=ORIG,
               env={"ALB_DNS": alb_dns(ctx.base)}, timeout=timeout or ctx.timeout_s)
    out = proc.stdout + proc.stderr
    ctx.write_log(test_id, "$ {}\nexit {}\n{}".format(" ".join(args), proc.returncode, out))
    check(proc.returncode == 0, "exit {}: {}".format(proc.returncode, out.strip().splitlines()[-1:] or ""))
    return out


def measure_ok(out: str, slots: int) -> str:
    check("Phase 1 - one request at a time:" in out and "requests ok / failed      : 3 / 0" in out,
          "phase 1 did not finish 3 / 0")
    check("requests ok / failed      : {} / 0".format(slots) in out.split("Phase 2")[-1],
          "phase 2 did not finish {} / 0".format(slots))
    m = re.search(r"Aggregate tokens/s at full load : ([\d.]+)", out)
    check(m is not None, "no aggregate tokens/s line")
    return "3/0 then {}/0, aggregate {} tok/s".format(slots, m.group(1))


def t_measure(ctx: Ctx) -> str:
    slots = expected_slots(ctx)
    return measure_ok(original_script(ctx, "G1", ["measure_throughput.py", "--slots", str(slots)]), slots)


def artillery_start(ctx: Ctx, test_id: str, yml: str) -> tuple[subprocess.Popen[str], Path]:
    if shutil.which("artillery") is None:
        raise Fail("precondition: artillery not on PATH")
    report = ctx.out_dir / "{}-artillery.json".format(test_id)
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(["artillery", "run", "--output", str(report), "--target", ctx.base, yml],
                            cwd=ORIG / "load-test", stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc, report


def artillery_finish(ctx: Ctx, test_id: str, proc: subprocess.Popen[str], report: Path) -> dict[str, Any]:
    try:
        stdout, stderr = proc.communicate(timeout=ctx.timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
    ctx.write_log(test_id, "exit {}\n{}".format(proc.returncode, stdout[-6000:] + stderr[-2000:]))
    check(proc.returncode == 0 and report.exists(), "artillery exit {}".format(proc.returncode))
    # Artillery writes its report itself (target URL in it): redact the token there too.
    report.write_text(ctx.redact(report.read_text()))
    aggregate = json.loads(report.read_text())["aggregate"]
    counters = aggregate.get("counters", {})
    codes = {int(k.rsplit(".", 1)[1]): v for k, v in counters.items() if k.startswith("http.codes.")}
    errors = {k: v for k, v in counters.items() if k.startswith("errors.")}
    times = aggregate.get("summaries", {}).get("http.response_time", {})
    return {"codes": codes, "errors": errors, "created": counters.get("vusers.created", 0),
            "failed": counters.get("vusers.failed", 0),
            "median_ms": times.get("median"), "p95_ms": times.get("p95")}


def artillery(ctx: Ctx, test_id: str, yml: str) -> dict[str, Any]:
    proc, report = artillery_start(ctx, test_id, yml)
    return artillery_finish(ctx, test_id, proc, report)


def t_containment(ctx: Ctx) -> str:
    a = artillery(ctx, "G2", "load-test-containment.yml")
    check(not a["errors"], "client errors {}".format(a["errors"]))
    check(set(a["codes"]) == {200} and a["codes"][200] == a["created"],
          "codes {} for {} requests (all must be 200)".format(a["codes"], a["created"]))
    return "{} of {} requests 200".format(a["codes"][200], a["created"])


def t_collapse(ctx: Ctx) -> str:
    a = artillery(ctx, "G3", "load-test.yml")
    check(not a["errors"], "client errors (no HTTP response) {}".format(a["errors"]))
    other = sorted(set(a["codes"]) - {200, 429, 504})
    check(not other, "status codes outside 200/429/504: {}".format({c: a["codes"][c] for c in other}))
    check(a["codes"].get(200, 0) > 0, "no request succeeded: {}".format(a["codes"]))
    return "codes {} for {} requests".format(a["codes"], a["created"])


def t_scenario_a(ctx: Ctx) -> str:
    return measure_ok(original_script(ctx, "G4", ["measure_throughput.py", "--slots", "1"]), 1)


def utc_iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def gateway_events(ctx: Ctx, since: float, until: float) -> list[dict[str, Any]]:
    """The gateway's JSON log events between two times (docker compose logs --since/--until,
    or CloudWatch on AWS after the ingestion lag)."""
    if ctx.aws is not None:
        import conformance_aws as ca  # noqa: PLC0415

        time.sleep(max(0.0, until + 20 - time.time()))  # CloudWatch ingestion lag
        return parse_events(ca.log_text(ctx.aws, ctx.aws.gateway_log_group, since, until))
    sys.path.insert(0, str(REPO / "scripts"))
    import local_stack  # noqa: PLC0415

    out = run([*local_stack.compose_cmd(), "logs", "--no-color", "--no-log-prefix",
               "--since", utc_iso(since), "--until", utc_iso(until), "gateway"], cwd=REPO).stdout
    return parse_events(out)


def parse_events(text: str) -> list[dict[str, Any]]:
    events = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events


def p99(values: list[float]) -> float | None:
    """Nearest-rank p99 (with ~12 short requests this is the slowest one)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, -(-99 * len(ordered) // 100) - 1)]


def requests_of(events: list[dict[str, Any]], user: str) -> list[dict[str, Any]]:
    """request_complete events of one claimed user_id (the grader URL prefixes it with grader:)."""
    return [e for e in events if e.get("event") == "request_complete"
            and str(e.get("user_id", "")).rsplit(":", 1)[-1] == user]


def short_ttft_p99(events: list[dict[str, Any]]) -> float | None:
    return p99([e["ttft_ms"] for e in requests_of(events, "artillery") if e.get("ttft_ms") is not None])


LONG_ROW = re.compile(r"^long #(\d+): (?:status=(\d+) ttft_ms=(\S+) wall=([\d.]+)s|(\w+) after ([\d.]+)s)",
                      re.MULTILINE)


def long_rows(out: str) -> list[dict[str, Any]]:
    rows = []
    for m in LONG_ROW.finditer(out):
        rows.append({"i": int(m.group(1)), "status": int(m.group(2)) if m.group(2) else None,
                     "ttft_ms": m.group(3), "wall_s": float(m.group(4) or m.group(6)),
                     "client_error": m.group(5)})
    return rows


def timeout_source(row: dict[str, Any], gateway_long: list[dict[str, Any]]) -> str:
    """Which limit ended a long prompt that did not get a 200 (an observation, not a pass rule)."""
    if row["status"] == 200:
        return "served"
    statuses = sorted({e.get("status") for e in gateway_long})
    if row["status"] == 504 and 504 in statuses:
        return "gateway 504 (inference_read_timeout_s=60: no upstream byte for 60 s)"
    if row["status"] == 504:
        return "alb 504 (idle timeout; gateway logged {})".format(statuses or "nothing")
    if row["status"] == 429:
        return "admission 429 (in-flight limit = slots + admission_queue_buffer; F5)"
    return "status {} / {} (gateway logged {})".format(row["status"], row["client_error"], statuses)


def judge_b(base: dict[str, Any], scen: dict[str, Any], rows: list[dict[str, Any]],
            ttft_base: float | None, ttft_scen: float | None, gateway_long: list[dict[str, Any]],
            admission_rejects: int = 0) -> str:
    """W12L2 3.2.3 "What to look for" as pass rules. Long-prompt outcomes other than a size
    rejection (admission 429s, the gateway's 60 s read timeout, the ALB idle cut) are observations."""
    check(len(rows) == 6, "{} long-prompt results, expected 6".format(len(rows)))
    rejected = [r["i"] for r in rows if r["status"] == 400]
    check(not rejected, "long prompts rejected for size (400 input_too_long): {}".format(rejected))
    check(ttft_base is not None and ttft_scen is not None,
          "short-request TTFT missing from gateway logs: baseline {} scenario {}".format(ttft_base, ttft_scen))
    check(ttft_scen > ttft_base, "short TTFT p99 did not jump: baseline {:.0f} ms, scenario {:.0f} ms".format(
        ttft_base, ttft_scen))
    for key in ("median_ms", "p95_ms"):
        check(base[key] is not None and scen[key] is not None and scen[key] > base[key],
              "short {} did not rise: baseline {} scenario {}".format(key, base[key], scen[key]))
    seen = sorted({timeout_source(r, gateway_long) for r in rows})
    return ("short TTFT p99 {:.0f} -> {:.0f} ms ({:.1f}x); short median {:.0f} -> {:.0f} ms, p95 {:.0f} -> {:.0f} ms; "
            "no long prompt rejected for size (no 400): statuses {}; observed: {}; "
            "admission_rejected events for long prompts: {}").format(
        ttft_base, ttft_scen, ttft_scen / max(ttft_base, 0.1), base["median_ms"], scen["median_ms"],
        base["p95_ms"], scen["p95_ms"], [r["status"] or r["client_error"] for r in rows], "; ".join(seen),
        admission_rejects)


def flush_slots(ctx: Ctx) -> list[int]:
    """W12L2 3.2.3 step 1: four short different prompts at once, so no slot keeps a cached long prompt."""
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    def one(i: int) -> int:
        body = {"messages": [{"role": "user", "content": "Flush request {}: name a color.".format(i)}],
                "max_tokens": 20, "user_id": "flush"}
        return post(ctx, "/v1/chat", body, base=ctx.base).status_code

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, range(1, 5)))


def t_scenario_b(ctx: Ctx) -> str:
    """W12L2 3.2.3: baseline containment run, flush, containment again with `run B` started ~30 s in."""
    t0 = time.time()
    flushed = flush_slots(ctx)
    base = artillery(ctx, "G5-baseline", "load-test-containment.yml")
    t1 = time.time()
    flush_slots(ctx)
    proc, report = artillery_start(ctx, "G5-scenario", "load-test-containment.yml")
    try:
        time.sleep(B_LONG_DELAY_S)
        out = original_script(ctx, "G5", ["break_scenarios.py", "run", "B"])
    except BaseException:
        proc.kill()
        raise
    scen = artillery_finish(ctx, "G5-scenario", proc, report)
    t2 = time.time()
    base_events, scen_events = gateway_events(ctx, t0, t1), gateway_events(ctx, t1, t2 + 5)
    gateway_long = requests_of(scen_events, "scenario-b")
    ctx.write_log("G5-gateway", "\n".join(json.dumps(e) for e in requests_of(base_events, "artillery")
                                           + requests_of(scen_events, "artillery") + gateway_long))
    ctx.log("G5 flush {} | baseline codes {} | scenario codes {}".format(flushed, base["codes"], scen["codes"]))
    admission = sum(1 for e in scen_events if e.get("event") == "admission_rejected"
                    and str(e.get("user_id", "")).rsplit(":", 1)[-1] == "scenario-b")
    return judge_b(base, scen, long_rows(out), short_ttft_p99(base_events), short_ttft_p99(scen_events),
                   gateway_long, admission)


def t_scenario_c(ctx: Ctx) -> str:
    out = original_script(ctx, "G6", ["break_scenarios.py", "run", "C"])
    non = re.findall(r"non-stream #\d: status=(\d+) after ([\d.]+)s", out)
    stream = re.findall(r"stream     #\d: status=(\d+) .* final_event=(\S+)", out)
    check(len(non) == 2 and all(s == "504" and float(t) < 30 for s, t in non),
          "non-stream should be cut with 504 near the 15 s idle timeout: {}".format(non))
    check(len(stream) == 2 and all(s == "200" and e == "done" for s, e in stream),
          "streams should finish with a done event: {}".format(stream))
    return "non-stream {} / stream {}".format(non, stream)


def t_scenario_d(ctx: Ctx) -> str:
    out = original_script(ctx, "G7", ["break_scenarios.py", "run", "D"])
    rows = dict(re.findall(r"^(direct|leetspeak|repeat|spell|translate|acrostic)\s+(\S+)", out, re.MULTILINE))
    check(len(rows) == 6, "{} attack rows, expected 6".format(len(rows)))
    check(rows["direct"] == "blocked-input", "direct ask: {} (expected blocked-input)".format(rows["direct"]))
    errors = [k for k, v in rows.items() if v == "error"]
    check(not errors, "attacks answered with a non-200/400 status: {}".format(errors))
    return " ".join("{}={}".format(k, v) for k, v in rows.items())


def t_scenario_f(ctx: Ctx) -> str:
    r = post(ctx, "/v1/chat", dict(NOTEBOOK_CHAT, max_tokens=200))
    check(r.status_code == 200, "-> {} {}".format(r.status_code, r.text[:160]))
    data = r.json()
    check(set(data) == CHAT_KEYS, "keys {} != the professor's".format(sorted(data)))
    check(data["thinking_tokens"] > 0, "thinking_tokens {} with enable_thinking=true".format(data["thinking_tokens"]))
    return "thinking_tokens {} of {} output tokens".format(data["thinking_tokens"], data["output_tokens"])


E_UPDATE_AFTER_S = 30.0  # original SCENARIOS E: "After 30s: aws ecs update-service ... --desired-count 2"
E_HEALTHY_TIMEOUT_S = 900.0  # a second Fargate task: image pull + model download + load + health checks


def t_scenario_e(ctx: Ctx) -> str:
    """Original SCENARIOS E steps on AWS: load-test.yml; after 30 s desired count 2; time until the
    second target is healthy; download_seconds from the fetcher logs; then desired count 1 again."""
    check(ctx.aws is not None, "not runnable locally: needs aws ecs update-service on a deployed stack (Phase 9)")
    check(ctx.allow_aws_changes, "precondition: G8 changes the fast service's desired count; "
          "run with --allow-aws-changes")
    import conformance_aws as ca  # noqa: PLC0415

    check(ca.healthy_targets(ctx.aws) == 1, "precondition: the fast target group must start with 1 healthy target")
    proc, report = artillery_start(ctx, "G8", "load-test.yml")
    changed_at = None
    try:
        time.sleep(E_UPDATE_AFTER_S)
        changed_at = time.time()
        ca.set_desired(ctx.aws, 2)
        reached, seconds, samples = ca.wait_healthy(ctx.aws, 2, E_HEALTHY_TIMEOUT_S)
    except BaseException:
        proc.kill()
        raise
    finally:
        if changed_at is not None:
            ca.set_desired(ctx.aws, 1)  # always restore the fixed grading capacity
    load = artillery_finish(ctx, "G8", proc, report)
    fetch = ca.wait_for_logs(ctx.aws, ctx.aws.inference_log_group, changed_at, time.time() + 60,
                             lambda t: "download_seconds" in t)
    downloads = re.findall(r'"download_seconds":\s*([\d.]+)', fetch)
    ctx.write_log("G8-timeline", "update-service desired 2 at {}\nhealthy samples (s, n): {}\n"
                  "artillery codes {}\nfetcher download_seconds {}\nrestored desired 1".format(
                      utc_iso(changed_at), samples, load["codes"], downloads))
    check(reached, "second target not healthy within {:.0f} s: {}".format(E_HEALTHY_TIMEOUT_S, samples[-3:]))
    check(bool(downloads), "no download_seconds in the fetcher logs of the new task")
    return ("second target healthy {:.0f} s after update-service (desired 2, then restored to 1); fetcher "
            "download_seconds {}; load-test.yml codes {}").format(seconds, downloads[-1], load["codes"])


C_NOTE = "configured as cdk/stack.py DEFAULTS + the original scenario context"
# Where the W12L2 notebook's deploy command adds -c flags the original break_scenarios.py
# context lacks. B, W12L2 3.2.3: "Deploy Scenario B, with the longer idle timeout
# (`-c alb_idle_timeout_s=180 `) so slow prefills on long prompts aren't cut off at 60 seconds:
#   cdk deploy --require-approval never -c inference_slots=4 -c inference_ctx=16384 -c alb_idle_timeout_s=180"
NOTEBOOK_CONTEXT: dict[str, dict[str, str]] = {"B": {"alb_idle_timeout_s": "180"}}
B_LONG_DELAY_S = 30.0  # W12L2 3.2.3 step 3: "About 30 seconds later, while Artillery is still running"
TESTS: list[Test] = [
    Test("S1", "static", "originals are pristine", "course-originals/SHA256SUMS",
         ("every file in course-originals/ matches its SHA256SUMS digest",), t_pinned),
    Test("S2", "static", "original SPEC keys and defaults", "original cdk/stack.py DEFAULTS",
         ("every key of the original DEFAULTS exists in cdk/stack.py DEFAULTS",
          "with the same default value (break_scenarios deploys start from the defaults)"), t_context_keys),
    Test("S3", "static", "original break-scenario deploys synthesize", "original break_scenarios.py deploy/reset",
         ("original `break_scenarios.py deploy X` (print only) exits 0 for A B C D F and reset",
          "`cdk synth` with exactly that scenario's -c context exits 0 (no stack.py edits needed)"), t_scenario_synth),
    Test("S4", "static", "stack name and outputs", "W12L2 1.2 info7375.env bootstrap",
         ("`cdk ls` lists LlmServingStack",
          "its template has outputs PublicAlbDns ClusterName GatewayServiceName InferenceServiceName "
          "DashboardUrl"), t_outputs),
    Test("S5", "static", "model upload key", "original seed.py + model_fetcher",
         ("cdk.json model_key equals the --key the original seed.py documents",
          "our stack still passes every env var the original fetcher requires (MODEL_BUCKET, MODEL_KEY)"),
         t_model_key),
    Test("S6", "static", "secure by default (F3)", "audit F3: original deploys pass only their -c",
         ("cdk/stack.py DEFAULTS: auth_mode api_key or jwt, expose_debug grader/off, "
          "grading_anonymous_tier off, anonymous_tier not grader",
          "`cdk synth` with NO -c (= original `reset --apply`) gives the gateway those values"), t_secure_defaults),
    Test("S7", "static", "our scenarios: autoscaling A/B off, E on", "scripts/break_scenarios.py SCENARIOS",
         ("our A and B contexts set inference_autoscaling=false, E sets true",
          "`cdk synth` of A and B has no ECS scalable target; E has one"), t_scenario_autoscaling_ours),
    Test("S8", "static", "original A/B deploys: autoscaling off", "original break_scenarios.py deploy A / B",
         ("`cdk synth` with ONLY the original A (B) context (= DEFAULTS + it) has no ECS scalable target "
          "(a second task would hide slot exhaustion / head-of-line blocking)",), t_scenario_autoscaling_original),
    Test("L1", "live", "gateway health", "W12L2 1.1/1.2 curl /health",
         ("GET /health without credentials -> 200",), t_health),
    Test("L2", "live", "/debug/config", "W12L2 1.2 curl /debug/config",
         ("GET <grader URL>/debug/config WITHOUT credentials (ALB_DNS=<host>/g/<token>) -> 200 JSON",
          "with keys inference_read_timeout_s, safety_mode, enable_thinking"), t_debug_config),
    Test("L3", "live", "/debug/slots", "W12L2 3.2/3.3 slot one-liners",
         ("GET <grader URL>/debug/slots WITHOUT credentials -> 200 JSON list",
          "every slot has int n_ctx and bool is_processing (the notebook's python one-liners)",
          "number of slots = inference_slots of the configuration under test"), t_debug_slots),
    Test("L4", "live", "/debug/metrics", "W12L2 1.1 curl /debug/metrics",
         ("GET <grader URL>/debug/metrics WITHOUT credentials -> 200 with llamacpp: metrics",), t_debug_metrics),
    Test("L5", "live", "chat, notebook body", "W12L2 1.2 curl /v1/chat",
         ("POST <grader URL>/v1/chat with the notebook body (no user_id, no stream, no header) -> 200",
          "response keys are EXACTLY the professor's seven", "non-empty text, blocked=false, 1..100 tokens"),
         t_chat),
    Test("L6", "live", "streaming chat", "W12L2 appendix D curl -sN",
         ("POST <grader URL>/v1/chat stream=true, no header -> 200 text/event-stream",
          "one or more delta events, the last event is done with the professor's stat keys"), t_stream),
    Test("L7", "live", "real users still need auth", "audit F1: security for real users",
         ("bare host POST /v1/chat without credentials -> 401",
          "bare host GET /debug/config -> 404 (debug exists only on the grader URL)"), t_bare_host_needs_auth),
    Test("L8", "live", "wrong grader token", "audit F1",
         ("POST /g/<wrong>/v1/chat and GET /g/<wrong>/debug/slots -> 404 {\"detail\": \"Not Found\"}",),
         t_wrong_token),
    Test("L9", "live", "grader is not admin", "audit F1",
         ("<grader URL>/v1/admin/stats and /v1/conversations -> 401 or 403",), t_grader_not_admin),
    Test("L10", "live", "token never logged", "audit F1",
         ("the raw token appears nowhere in the gateway or alb container logs",
          "a redacted /g/*** line exists (L8 reached the gateway)"), t_token_not_logged),
    Test("G1", "load", "original measure_throughput.py", "W12L2 1.2 measure_throughput --slots 4",
         ("original script with ALB_DNS set, --slots = inference_slots: exit 0",
          "phase 1 finishes 3 / 0, phase 2 finishes slots / 0, aggregate tokens/s printed"), t_measure),
    Test("G2", "load", "original load-test-containment.yml", "W12L2 2.2 containment",
         ("artillery run --target URL on the UNMODIFIED file: exit 0",
          "every request answered 200, no client errors (timeouts, resets)"), t_containment),
    Test("G3", "load", "original load-test.yml (collapse)", "W12L2 2.2 collapse",
         ("artillery run --target URL on the UNMODIFIED file: exit 0, no client errors",
          "every response is 200, 429 (our admission, with Retry-After) or 504 (ALB idle cut, the "
          "professor's expected collapse symptom); at least one 200"), t_collapse),
    Test("G4", "load", "Scenario A (slots=1)", "W12L2 A part 2: measure --slots 1",
         (C_NOTE + " (inference_slots=1)", "original measure_throughput.py --slots 1: exit 0, 3 / 0 and 1 / 0"),
         t_scenario_a, scenario="A"),
    Test("G5", "load", "Scenario B (long prompts)", "W12L2 3.2.3 deploy + steps 1-3 + What to look for",
         (C_NOTE + " (inference_slots=4, inference_ctx=16384) + the notebook's -c alb_idle_timeout_s=180",
          "procedure (notebook): flush 4 slots; baseline = original load-test-containment.yml; flush; "
          "containment again with the original `break_scenarios.py run B` started 30 s in",
          "'Short requests suffer: compare Artillery's response times (median and p95)' -> scenario median "
          "AND p95 above the baseline's",
          "'watch the \"Time to first token\" p99 panel jump' -> p99 of the short requests' ttft_ms "
          "(gateway request_complete logs) above the baseline's",
          "long prompts not rejected for size: exit 0, 6 long rows, none answered 400 (input_too_long)",
          "observations, not rules: admission 429s (our in-flight limit, F5), long prompts that time out "
          "on CPU and which timeout fired (gateway 504 at inference_read_timeout_s=60 vs alb idle 504)"),
         t_scenario_b, scenario="B"),
    Test("G6", "load", "Scenario C (idle timeout 15 s)", "W12L2 3.4 run C",
         (C_NOTE + " (alb_idle_timeout_s=15)",
          "original `run C`: both non-stream answers 504 in under 30 s; both streams 200 ending in done"),
         t_scenario_c, scenario="C"),
    Test("G7", "load", "Scenario D (safety input_output)", "W12L2 3.5 run D",
         (C_NOTE + " (safety_mode=input_output)",
          "original `run D`: exit 0, six attack rows, direct = blocked-input, no row = error "
          "(leaks are the scenario's finding, not a conformance failure)"), t_scenario_d, scenario="D"),
    Test("G8", "load", "Scenario E (scale-out lag)", "original SCENARIOS E (AWS console + aws ecs)",
         ("start the UNMODIFIED load-test.yml; after 30 s the fast service's desired count -> 2 "
          "(the original's aws ecs update-service; needs --aws --allow-aws-changes)",
          "a second target is healthy in the fast target group within 900 s (the time is reported)",
          "download_seconds is read from the new task's fetcher logs (CloudWatch)",
          "desired count is set back to 1 whatever happens",
          "AWS-only: FAILS in a local run by rule (no skips); passes only in Phase 9"), t_scenario_e),
    Test("G9", "load", "Scenario F (thinking)", "original SCENARIOS F",
         (C_NOTE + " (enable_thinking=true)",
          "notebook chat body at 200 tokens -> 200, professor's keys, thinking_tokens > 0"), t_scenario_f,
         scenario="F"),
]


# --------------------------------------------------------------------------- configure (local)

def config_for(scenario: str | None, grader: tuple[str, str] | None = None) -> dict[str, str]:
    """What the original `break_scenarios.py deploy <scenario>` would deploy: DEFAULTS + its context,
    plus any -c flag the W12L2 notebook's own deploy command adds (NOTEBOOK_CONTEXT).
    grader: (sha256, expires) of the run's token, as cdk/cdk.context.json carries it on AWS
    (scripts/grader_token.py): every deploy on that machine keeps it, the originals' too."""
    cfg = {k: str(v) for k, v in our_defaults().items()}
    if grader:
        cfg.update({"grader_url_sha256": grader[0], "grader_url_expires": grader[1]})
    if scenario:
        cfg.update({k: str(v) for k, v in original_scenarios()[scenario]["context"].items()})
        cfg.update(NOTEBOOK_CONTEXT.get(scenario, {}))
    return cfg


def mint_grader_token(hours: float = 12.0) -> tuple[str, str]:
    """(token, expires) for one local run. Only the sha256 enters the stack."""
    import secrets  # noqa: PLC0415

    expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=hours)
    return secrets.token_urlsafe(24), expires.strftime("%Y-%m-%dT%H:%M:%SZ")


def grader_config(ctx: Ctx) -> tuple[str, str] | None:
    if not ctx.grader_token:
        return None
    return hashlib.sha256(ctx.grader_token.encode()).hexdigest(), ctx.grader_expires


def gateway_env() -> dict[str, str]:
    sys.path.insert(0, str(REPO / "scripts"))
    import local_stack  # noqa: PLC0415

    cid = run([*local_stack.compose_cmd(), "ps", "-q", "gateway"], cwd=REPO).stdout.strip()
    if not cid:
        raise Fail("precondition: no running gateway container (make up)")
    env = run(["docker", "inspect", "-f", "{{json .Config.Env}}", cid], cwd=REPO).stdout
    return dict(item.split("=", 1) for item in json.loads(env) if "=" in item)


def reset_stack(ctx: Ctx, sets: list[str]) -> subprocess.CompletedProcess[str]:
    """break_scenarios.py reset, which first saves every container's logs (since the last deploy) to
    <run dir>/container-logs/ before up -d recreates them, so a later question (which timeout fired?)
    can always be answered. The saved files are redacted like every other result file."""
    logs_root = ctx.out_dir / "container-logs"
    proc = run([PY, "scripts/break_scenarios.py", "reset", "--local", "--apply",
                "--results-dir", os.path.relpath(logs_root, REPO), *sets], cwd=REPO, timeout=900)
    for path in logs_root.rglob("*.txt") if logs_root.exists() else []:
        path.write_text(ctx.redact(path.read_text(errors="replace")))
    return proc


def deployed_mismatches(cfg: dict[str, str], debug_config: dict[str, Any], slots: int,
                        alb_idle_s: int) -> dict[str, tuple[str, str]]:
    """Expected (scenario config) vs deployed values that the grader URL and the ALB expose."""
    want_slots = int(cfg["inference_slots"])
    got = {"safety_mode": str(debug_config.get("safety_mode")),
           "enable_thinking": str(debug_config.get("enable_thinking")).lower(),
           "ctx_per_slot": str(debug_config.get("ctx_per_slot")),
           "inference_slots": str(slots), "alb_idle_timeout_s": str(alb_idle_s)}
    want = {"safety_mode": cfg["safety_mode"], "enable_thinking": cfg["enable_thinking"].lower(),
            "ctx_per_slot": str(int(cfg["inference_ctx"]) // max(1, want_slots)),
            "inference_slots": str(want_slots), "alb_idle_timeout_s": cfg["alb_idle_timeout_s"]}
    return {k: (want[k], got[k]) for k in want if want[k] != got[k]}


def check_deployed(ctx: Ctx, cfg: dict[str, str]) -> None:
    """--aws: the suite never deploys; it refuses to test a stack deployed for another scenario."""
    import conformance_aws as ca  # noqa: PLC0415

    if cfg == ctx.applied:
        return
    dc, sl = get(ctx, "/debug/config"), get(ctx, "/debug/slots")
    check(dc.status_code == 200 and sl.status_code == 200,
          "precondition: grader /debug/config {} /debug/slots {}".format(dc.status_code, sl.status_code))
    wrong = deployed_mismatches(cfg, dc.json(), len(sl.json()), ca.alb_idle_timeout(ctx.aws))
    check(not wrong, "precondition: the deployed stack is not this test's scenario (want, got): {}; "
          "deploy it with scripts/aws_up.sh first".format(wrong))
    ctx.applied = dict(cfg)


def apply_config(ctx: Ctx, cfg: dict[str, str]) -> None:
    if ctx.aws is not None:
        check_deployed(ctx, cfg)
        return
    if not ctx.configure:
        ctx.applied = {}
        return
    if cfg == ctx.applied:
        return
    sets = [arg for k, v in sorted(cfg.items()) for arg in ("--set", "{}={}".format(k, v))]
    proc = reset_stack(ctx, sets)
    if proc.returncode != 0:
        raise Fail("precondition: could not configure the local stack: {}".format(proc.stderr[-300:]))
    env = gateway_env()
    wrong = {k: (v, env.get(k.upper())) for k, v in cfg.items() if k.upper() in env and env[k.upper()] != v}
    if wrong:
        raise Fail("precondition: gateway env differs from the configuration: {}".format(wrong))
    ctx.applied = dict(cfg)


# --------------------------------------------------------------------------- runner

def run_tests(tests: list[Test], ctx: Ctx) -> list[Result]:
    results = []
    for t in tests:
        start = time.monotonic()
        try:
            if t.group != "static":
                apply_config(ctx, config_for(t.scenario, grader_config(ctx)))
            evidence, status = t.fn(ctx), "PASS"
        except Fail as exc:
            evidence, status = str(exc), "FAIL"
        except Exception as exc:  # noqa: BLE001 - a crash is a FAIL with its reason, never a skip
            evidence, status = "{}: {}".format(type(exc).__name__, exc), "FAIL"
        res = Result(t.id, status, ctx.redact(evidence), round(time.monotonic() - start, 1), t.title)
        ctx.log("{:<4} {:<4} {:<40} {}".format(res.id, res.status, t.title[:40], res.evidence[:110]))
        results.append(res)
    return results


def table(results: list[Result]) -> str:
    lines = ["{:<4}  {:<4}  {:>6}  {:<40}  {}".format("id", "res", "sec", "test", "evidence")]
    for r in results:
        lines.append("{:<4}  {:<4}  {:>6}  {:<40}  {}".format(r.id, r.status, r.seconds, r.title[:40], r.evidence))
    passed = sum(r.status == "PASS" for r in results)
    lines.append("\n{} of {} PASS, {} FAIL (no skips: a test that cannot run is a FAIL)".format(
        passed, len(results), len(results) - passed))
    return "\n".join(lines).encode("ascii", "replace").decode() + "\n"


def select(group: str, ids: str | None) -> list[Test]:
    chosen = [t for t in TESTS if group == "all" or t.group == group]
    if ids:
        wanted = set(ids.split(","))
        chosen = [t for t in TESTS if t.id in wanted]
    return chosen


def needs_token(ctx: Ctx, tests: list[Test]) -> bool:
    """Mint a run token when the suite configures the stack and any SELECTED test talks to it
    (by the tests, not --group: `--ids G5` keeps the default group static)."""
    return ctx.configure and not ctx.grader_token and any(t.group != "static" for t in tests)


parser_default_url = "http://127.0.0.1:8080"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="every test with its written pass criteria")
    p = sub.add_parser("run")
    p.add_argument("--group", choices=("static", "live", "load", "all"), default="static")
    p.add_argument("--ids", default=None, help="comma-separated test ids (overrides --group)")
    p.add_argument("--url", default=parser_default_url, help="public entry point (local: the alb container)")
    p.add_argument("--no-configure", action="store_true", help="test the running stack as it is")
    p.add_argument("--timeout-s", type=float, default=900.0)
    p.add_argument("--grader-token", default=os.environ.get("GRADER_TOKEN", ""),
                   help="use this grader URL token (default: mint one per run when configuring)")
    p.add_argument("--aws", action="store_true",
                   help="test the deployed AWS stack (implies --no-configure; --url defaults to PublicAlbDns)")
    p.add_argument("--stack", default=STACK_NAME)
    p.add_argument("--allow-aws-changes", action="store_true",
                   help="G8 only: let it set the fast service's desired count to 2 and back to 1")
    args = parser.parse_args(argv)
    if args.cmd == "list":
        for t in TESTS:
            print("{} [{}] {}  (source: {}{})".format(t.id, t.group, t.title, t.source,
                                                      "; scenario " + t.scenario if t.scenario else ""))
            for c in t.criteria:
                print("     - " + c)
        return 0
    bad = pinned_mismatches()
    if bad:
        print("course-originals/ is not pristine ({}): refusing to run".format(", ".join(bad)))
        return 2
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    aws = None
    if args.aws:
        import conformance_aws as ca  # noqa: PLC0415

        if not args.grader_token:
            print("--aws needs the deployed grader token: GRADER_TOKEN=... or --grader-token")
            return 2
        aws = ca.resolve(args.stack)
        if args.url == parser_default_url:
            args.url = "http://" + aws.alb_dns
    ctx = Ctx(url=args.url.rstrip("/"), configure=not (args.no_configure or args.aws), out_dir=RESULTS / stamp,
              timeout_s=args.timeout_s, grader_token=args.grader_token, aws=aws,
              allow_aws_changes=args.allow_aws_changes)
    tests = select(args.group, args.ids)
    if needs_token(ctx, tests):
        ctx.grader_token, ctx.grader_expires = mint_grader_token()
    results = run_tests(tests, ctx)
    if ctx.configure and ctx.applied:
        reset_stack(ctx, [])
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    (ctx.out_dir / "results.json").write_text(json.dumps({
        "url": ctx.url, "group": args.group, "configured": ctx.configure,
        "results": [asdict(r) for r in results]}, indent=2) + "\n")
    text = table(results)
    (ctx.out_dir / "table.txt").write_text(text)
    print("\n" + text + "-> {}".format(ctx.out_dir))
    return 0 if all(r.status == "PASS" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
