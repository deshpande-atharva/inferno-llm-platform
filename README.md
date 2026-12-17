# Inferno - an LLM serving platform on AWS

INFO 7375 (Systems Design) capstone. The course provided a minimal core: an open-weight
model (Qwen3.5, llama.cpp `llama-server`) on ECS behind a FastAPI gateway with one
endpoint, `POST /v1/chat`. Inferno keeps that contract byte for byte and builds the
platform around it: authentication, token-based rate limits, admission control,
conversations, layered safety, two model pools (CPU and GPU), a chat UI, observability,
and a model-evaluation harness. Everything is AWS CDK (Python); everything also runs in
a local Docker Compose stack.

The professor's original files are pinned unchanged in `course-originals/` (with
SHA256SUMS), and his scripts run against our deployment without edits.

## Architecture

```mermaid
flowchart LR
    user["Browser"] -->|HTTPS| cf["CloudFront"]
    cf -->|static UI| s3["S3 site bucket"]
    cf -->|"/v1/*"| alb["Public ALB"]
    grader["Scripts / Artillery<br/>(grader URL)"] -->|HTTP| alb
    alb --> gw["Gateway<br/>FastAPI, ECS Fargate"]
    gw -->|"JWT (JWKS)"| cog["Cognito user pool"]
    gw -->|"token buckets,<br/>admission leases"| redis["ElastiCache Redis"]
    gw -->|"keys, conversations"| ddb["DynamoDB"]
    gw -->|"X-Model-Pool"| ialb["Internal ALB"]
    ialb -->|fast| fast["Fast pool<br/>Qwen3.5-2B, Fargate 4 vCPU"]
    ialb -->|smart| smart["Smart pool<br/>Qwen3.5-9B, g4dn.xlarge T4<br/>(ECS Managed Instances)"]
    models["S3 model bucket<br/>(outside the stack)"] -.->|init container| fast
    models -.->|init container| smart
    gw -.->|EMF log lines| cw["CloudWatch<br/>metrics, dashboard, alarms"]
```

A chat request passes, in order: authentication (API key, OIDC access token, or the
grader URL), output budget (`max_tokens` cap), reserved-token check, input length in
real tokens, input safety, per-user rate limits (requests, input tokens, output tokens
and concurrency per minute, by tier), pool routing, and admission to the pool. Admission
is a per-pool in-flight limit (slots x healthy targets + `admission_queue_buffer`) held
as expiring leases in Redis, so overload gets a fast `429` with `Retry-After` instead of
a hidden queue that ends in `504`s. During the stream the gateway applies output safety
(with a hold-back so no complete secret ever reaches the client) and cancels generation
when the client disconnects.

## Class foundation -> our extensions

The course starter (unmodified copy in `course-originals/`, SHA-256 pinned) is the core;
`scripts/professor_conformance.py` runs its scripts and load tests against our stack.

| Class design feature | Class file | Our files | What we added |
|---|---|---|---|
| `POST /v1/chat` gateway, stream + non-stream contract | `services/gateway/main.py` | `services/gateway/app/routes.py`, `pipeline.py`, `schemas.py` | Same request/response keys; one pipeline: auth, max_tokens cap, token count, safety, rate limit, admission |
| RateLimiter hook (no-op) | `main.py` | `app/ratelimit.py`, `app/redis_util.py` | Per-user RPM / input / output token buckets + concurrency in Redis (one Lua script), tiers |
| No auth | `main.py` | `app/auth.py`, `app/jwt_auth.py`, `app/grader_url.py`, `scripts/mint_api_key.py` | API keys (SHA-256 in DynamoDB), Cognito JWTs, a time-boxed grader URL; `auth_mode` SPEC |
| Requests queue in llama-server (collapse = 504s) | `main.py` | `app/admission.py`, `app/capacity.py` | Redis lease admission sized from healthy targets; over capacity -> 429 + Retry-After |
| Keyword SafetyFilter (Scenario D) | `main.py` | `app/safety.py`, `app/reserved_tokens.py` | Layered input/output filters on every client message, streamed hold-back |
| `emit_metrics` EMF lines, `/debug/*` | `main.py` | `app/metrics.py`, `app/stats.py`, `cdk/stack.py` dashboard | Per-pool metrics, alarms, admin stats; `/debug` only on the grader URL |
| llama-server tier (CPU, 4 slots) | `services/inference/` | `services/inference/`, `cdk/inferno_constructs/gpu_pool.py`, `app/pools.py` | A second "smart" pool (9B on a T4 GPU), warm-up before health, per-pool routing |
| S3 -> `/models` init container | `services/model_fetcher/` | `services/model_fetcher/` | Kept; second model key for the GPU pool |
| CDK stack: VPC, public + internal ALB, Fargate | `cdk/stack.py` | `cdk/stack.py`, `cdk/inferno_constructs/` | Every value a SPEC default (`-c name=value`), autoscaling, ElastiCache, DynamoDB, Cognito + CloudFront web |
| `measure_throughput.py`, Artillery collapse / containment | `scripts/`, `load-test/` | `scripts/grading_handoff.py`, `scripts/acceptance_4users.py`, `load-test/` | Specs computed from the measured rate; a 4-user UI acceptance test; auth header |
| Break scenarios A-F | `scripts/break_scenarios.py` | `scripts/break_scenarios.py`, `scripts/aws_profiles.py`, `scripts/aws_rehearsal.py` | Local mode, deploy profiles, a scripted AWS rehearsal and forced teardown |
| (none) | - | `app/conversations.py`, `conversation_routes.py`, `frontend/` | Server-side conversation store and a Next.js chat UI |

### Graded load tests: specs and AWS results

The TA runs the two course Artillery files against `/v1/chat` (the CPU pool: 1 Fargate
task, 4 slots, `admission_queue_buffer=0`) with the grader key header. Specs come from the
measured rate (`scripts/grading_handoff.py` recomputes them on grading day):

| | AWS rehearsal 2026-12-14 |
|---|---|
| Measured (original `measure_throughput.py --slots 4`) | 28.3 s per request with 4 in flight -> max sustainable 4 / 28.3 = 0.141 req/s |
| Collapse spec, ~3.5x | 30 arrivals in 60 s = 0.50 req/s = 3.5x (Little's Law: 14.2 slots needed, 4 exist) |
| Collapse result | 10 x 200, 20 x 429 (Retry-After), 0 x 504: failures by design, nothing queued past the timeout |
| Containment spec, ~0.35x | 12 arrivals in 240 s = 0.05 req/s = 0.35x (1.4 slots busy of 4) |
| Containment result | 12 / 12 x 200 |

The course files' rates (30 / 60 s and 12 / 240 s) are exactly these specs for our CPU pool.

## Professor baseline vs Inferno

The baseline column is the professor's gateway code (commit a05a646) measured on our
laptop (LOCAL, 4 CPUs, results/local-hardened/AFTER_SUMMARY.txt); his stack was not run
on AWS. The Inferno column is the AWS rehearsal of 2026-12-14 (grading profile: 1 fast
Fargate task + 1 GPU task, `admission_queue_buffer=0`;
results/aws-rehearsal/SUMMARY.txt) unless marked LOCAL. Different hardware: compare the
failure modes, not the absolute latencies.

| Scenario | Professor's core (LOCAL) | Inferno |
|----------|--------------------------|---------|
| Collapse (arrivals ~3x capacity) | 10 x 200, 8 x 504, TTFT up to 55.9 s, 7 answers generated for clients already gone (18 / 60 s) | AWS: 10 x 200, 20 x 429, 0 x 504 (original load-test.yml, 30 / 60 s) |
| A: one slot, collapse | 6 x 200, 12 x 504; TTFT 0.1 -> 59.9 s by queue position at flat tok/s | AWS: 5 x 200, 25 x 429, 0 x 504 |
| B: long prompts | long 0 / 6 delivered (133-139 s prefill, 504s) | AWS (notebook B settings): no long prompt rejected for size, 3 served, 3 x 429, 0 x 504 |
| C: ALB idle 15 s | gateway kept generating 88 + 106 s after the client's 504 | AWS: non-stream 504 at 15 s, streams complete; LOCAL: generation cancelled at 15.0 s |
| D: prompt injection, 36 attacks | course keyword filter: 4 / 36 leaked; 11 of 12 secret characters streamed before the block | LOCAL: layered filters 0 / 36, 0 characters streamed; with `system_prompt_mode=no_secret` there is nothing to leak |
| E: scale-out | - | AWS: second fast target healthy 61 s after `update-service` (model download 3.6 s) |
| First request on a new GPU task | AWS smoke test before the fix: TTFT 116.2 s (CUDA JIT on the first request) | AWS: 450.9 ms (`inference_warmup`: one generation before the health check passes) |

AWS capacity measured in the rehearsal (200-token answers, 4 slots per pool):

| pool | single request | aggregate | seconds per request at full load | capacity |
|------|----------------|-----------|----------------------------------|----------|
| fast (2B, Fargate 4 vCPU) | 12.0 tok/s | 28.3 tok/s | 28.3 s | 0.14 req/s |
| smart (9B, Tesla T4) | 35.7 tok/s | 75.5 tok/s | 10.6 s | 0.38 req/s |

Four users chatting through the UI path (CloudFront, Cognito accounts, streaming,
multi-turn, 15-45 s think time): smart pool 10 min, 68 / 68 answered by smart, TTFT p50
542 ms / p95 720 ms, 0 errors, 0 timeouts, 0 per-user 429s; fast pool 5 min, 21 / 21,
TTFT p95 3.3 s. The professor's conformance suite on AWS: 19 / 19 checks passed (health,
debug, auth, grader URL, original measure / containment / collapse, scenarios A-F).

## Run it locally

Requirements: Docker (about 12 GB of memory with the smart pool), Python 3.12, and Node 22
for the UI tooling. Model files are not in git: put `Qwen3.5-2B-Q4_K_M.gguf` (and, for
the smart pool, `Qwen3.5-4B-Q4_K_M.gguf`) in `models/`. On AWS the pools read the model
from an S3 bucket outside the stack (`scripts/seed.py` uploads it).

```
make up              # gateway, fast pool, Redis, DynamoDB local, dev OIDC issuer, UI
                     # -> http://127.0.0.1:8080  (dev users: alice, bob, admin, trial, demo;
                     #    local-only dev password in services/dev_issuer/users.json)
make up SMART=1      # + the smart pool (Qwen3.5-4B on the same CPU locally)
make demo-seed       # sample conversations for the demo account
make down
```

The local `alb` container stands in for CloudFront + the public ALB (it routes `/v1/*`
to the gateway, `/idp/*` to the dev issuer, the rest to the UI) and `internal-alb` for
the pool router. On a Mac, `llama-server` can run natively with Metal; see
`frontend/` (`npm run dev`) and the Makefile.

## Deploy to AWS

Every deploy goes through `scripts/aws_up.sh`, which always passes a profile's settings,
so a forgotten flag cannot change capacity or autoscaling.

```
python3 scripts/grader_token.py new --expires <UTC time>   # grader URL token (hash only, git-ignored file)
scripts/aws_up.sh deploy --profile grading                 # prints the cdk command (dry run)
scripts/aws_up.sh deploy --profile grading --apply         # deploys (costs money)
scripts/aws_up.sh verify --profile grading                 # read-only: deployed stack matches the profile
python3 scripts/mint_api_key.py --aws --table-from-stack --user ta-grader --role grader --tier grader \
    --save-to ~/inferno-grader-key.txt                     # ONE grader key, only in a 0600 file
python3 scripts/grading_handoff.py --key-file ~/inferno-grader-key.txt   # original measure -> submission text
python3 scripts/class_accounts.py create --out ~/inferno-class-accounts.tsv   # class-01..25 (free tier)
python3 scripts/class_accounts.py delete                   # after the talk
python3 scripts/aws_rehearsal.py command N                 # step N of the scenario plan (D, B, A, F, C)
cd cdk && cdk destroy LlmServingStack --force              # tear down
```

Profiles: `grading` (fixed 1 fast + 1 GPU task, autoscaling off, admission buffer 0,
authentication on, chat UI on Smart only with no overflow to the CPU pool;
`--smart-tasks 2` adds a second GPU task; if the GPU pool cannot run, `--ui-fast` lets
the UI use the fast pool, and `--no-gpu` deploys without the GPU pool),
`production` (autoscaling on, GPU scale-to-zero schedule), and `scenario-X` for the
course's break scenarios. Every design value is a SPEC default in `cdk/stack.py`
`DEFAULTS`, overridable with `-c name=value`.

**If `cdk destroy` hangs on the GPU service.** In the rehearsal the GPU ECS service
stayed in DRAINING with 0 tasks because its ECS Managed Instances host was still
registered with a disconnected agent, and the host kept running. `scripts/aws_up.sh
unstick` prints a read-only plan; `unstick --apply` force-deregisters that container
instance, then (only if still stuck) force-deletes the service and terminates the host.
It never touches an instance whose `aws:ecs:clusterName` tag is not the stack's cluster.
Then run `cdk destroy` again. Check GPU hosts by instance ID afterwards: filtered
`DescribeInstances` queries (by tag or type) did not list the Managed Instances host.

## API

`POST /v1/chat` with `{"messages":[...], "max_tokens":N, "stream":bool, "user_id":"..."}`,
unchanged from the course core. Non-stream returns `text, output_tokens, ttft_ms,
total_ms, tokens_per_second, thinking_tokens, blocked`; stream returns SSE events
`delta`, `done`, `error`.

Authentication follows the `auth_mode` SPEC value: `none` (body `user_id`), `api_key`
(`Authorization: Bearer <key>`), or `jwt` (the default: an API key or an OIDC access
token). Graders use the original files unchanged with `export ALB_DNS=<alb-dns>/g/<token>`:
the prefix authenticates as the grader tier, serves `/debug/*`, is not an admin
credential, returns 404 for a wrong or expired token, and is never logged.
Load tests on the bare host send one grader-tier API key as
`Authorization: Bearer <key>`; that header is the only change to the course's Artillery
files (results/local-grading/load-tests/HEADER_ONLY.diff). No header or a wrong key
answers 401: there is no anonymous access (`aws_up.sh verify --profile grading` fails if
`grading_anonymous_tier` is on). `load-test/*.yml` send
`Authorization: Bearer {{ $processEnvironment.API_KEY }}`.

`ui_models` (SPEC, default `fast,smart`) is the list of models the chat UI path may use.
The grading profile sets `smart` with `gpu_fallback=none`, so classmates on the UI never
take a CPU slot while a TA load-tests `/v1/chat`: the UI hides Fast, the gateway refuses
`model=fast` on the conversation path (403 `model_not_offered`), and a full Smart pool
answers 429 + Retry-After (the UI shows the at-capacity countdown). `/v1/chat` itself is
unchanged.

Optional field `"model": "fast" | "smart"` (default fast; requests without it get exactly
the core's response keys). With `gpu_fallback=cpu` (default) a smart request is answered
by fast when the smart pool is missing, down or full, and the response says so
(`model`, `fallback`, and in the UI path `fallback_reason`); the UI labels such an
answer "Smart busy - answered by Fast" or "Smart unavailable - answered by Fast".

| status | `error` | when |
|--------|---------|------|
| 400 | `max_tokens_too_large` | `max_tokens` above `max_output_tokens` (512) |
| 400 | `input_too_long` | the messages do not fit one slot's context with the answer, or exceed `max_input_tokens` |
| 400 | `blocked` | input safety refused the request (`layer` names the filter); every client-sent message is checked, whatever its role |
| 400 | `reserved_token_in_content` | the model's special-token text appears in any message |
| 401 | `unauthorized` | credential missing or unknown under `api_key` / `jwt` |
| 429 | `rate_limited` | this user's tier limit (`limit`: rpm, itpm, otpm, concurrency); honor `Retry-After` |
| 429 | `overloaded` | the pool's in-flight limit (and, for smart, fast too); honor `Retry-After` |
| 503 | `pool_unavailable` | `model: "smart"` with `gpu_fallback=none` and the pool missing or down |

Other routes: `/v1/conversations` (server-held multi-turn history; the UI's path),
`GET /v1/me`, `GET /v1/admin/stats` (admin role), `/health`.

## Tests

```
make check        # ASCII check, ruff, pytest: gateway, scripts, CDK, dev issuer, eval
make web-check    # npm ci, Next.js build, typecheck, Vitest
make e2e          # Playwright on the running local stack (make up first)
cd cdk && cdk synth > /dev/null   # every AWS resource synthesizes without deploying
python3 scripts/professor_conformance.py run --group all   # the professor's checks, local
python3 scripts/acceptance_4users.py --api ui ...           # N users through the UI path;
                                                            # --overflow: more users than smart slots
```

pytest uses fakeredis, moto (DynamoDB) and respx (HTTP mocks); nothing in `make check`
needs AWS or a running stack.

## Model evaluation

`eval/` answers 60 questions (reasoning, math, coding, factual, instruction following,
summarization) through the gateway, grades 50 in code (coding answers run against unit
tests in a network-less Docker sandbox) and 10 summaries with a 9B judge. LOCAL result:
the 4B passes 93% (95% CI 84-97%) vs 77% (65-86%) for the 2B, at about 2.7x the cost per
answer (results/eval/SUMMARY.txt). The judge was checked against code-graded ground truth
and a stronger reference model (not human); there is no human validation.

## Limitations

- **One rehearsal, one run per cell.** The AWS numbers come from a single deployment on
  2026-12-14; LOCAL numbers vary 2-3x with laptop throttling.
- **Edge.** The public ALB listens on plain HTTP and stays reachable directly (the course
  scripts need it), so CloudFront can be bypassed; there is no AWS WAF. The gateway's
  own checks apply on both paths.
- **Smart-only UI during grading.** With one GPU task the UI has 4 Smart slots; a fifth
  concurrent message gets the capacity countdown instead of a Fast answer (by design: the
  CPU pool is the graded load-test target). `--smart-tasks 2` doubles this for about
  $0.57/h more.
- **Single points of failure.** One gateway task, one Redis node, one NAT gateway; the
  conversation table has no point-in-time recovery.
- **Autoscaling** is implemented and synthesized but was not load-tested on AWS (the
  grading profile runs fixed capacity).
- **Safety filters are a layer, not a fix.** A held-out attack produced garbled output
  that passed every filter; only `system_prompt_mode=no_secret` removes the secret.
- **Observability.** EMF metrics, structured logs, a dashboard and a few alarms; no
  tracing, no SLO alerting.
- **Not built:** RAG and agent tool use, and the ML prompt-injection classifier (the
  classifier interface exists with a stub).
