# Final Project - INFO 7375 capstone: LLM serving platform

LLM serving platform on AWS built on the professor's capstone core.

- Plan and phase-by-phase prompts: `docs/PLAN.md`
- Professor's original README: `docs/course-notes/starter-README.md`
- Lecture notes (text): `docs/course-notes/`

This README gets rewritten in Phase 9 with the final architecture, numbers and demo.

## API: POST /v1/chat (for load tests)

The request and response contract is the course core's, unchanged:
`{"messages":[...], "max_tokens":N, "stream":bool, "user_id":"..."}`.

Authentication: `Authorization: Bearer <API_KEY>`. The `auth_mode` SPEC value
(cdk `-c auth_mode=...`) decides whether it is required:

| auth_mode | header | user identity |
|-----------|--------|---------------|
| `none` | ignored | `user_id` from the request body |
| `api_key` | required, else 401 | from the key record; body `user_id` ignored |
| `jwt` (CDK default; local stack since Phase 5) | required, else 401 | an API key works exactly as in `api_key`; an OIDC access token (the chat UI's login) is verified against the issuer's JWKS |

**For graders: the course's original files, unchanged.** Set
`export ALB_DNS=<alb-dns>/g/<token>` (we send the token). Every original script and
notebook curl builds `http://$ALB_DNS/...`, and `artillery run --target http://$ALB_DNS`
prefixes every request, so no header or key is needed. The prefix serves `/v1/chat`
at the grader tier and the `/debug/*` endpoints; it is not an admin credential, a
wrong or expired token gets 404, and the token is never logged. On the bare host
`/debug/*` is 404 and `/v1/chat` needs a credential.

`load-test/*.yml` send `Authorization: Bearer {{ $processEnvironment.API_KEY }}`:
run `export API_KEY=<key>` before `artillery run`. With `API_KEY` unset,
Artillery sends `Bearer undefined`, which `auth_mode=none` ignores (with the grader
URL above, too: the prefix decides who the caller is).
Keys are minted with `python3 scripts/mint_api_key.py --user <name>`.

Gateway responses besides the core's:

| status | body `error` | when |
|--------|--------------|------|
| 400 | `max_tokens_too_large` | `max_tokens` > `max_output_tokens` (default 512) |
| 400 | `input_too_long` | messages longer than one slot holds after the answer and the system prompt, or than `max_input_tokens` (whichever is smaller; real tokens; the response's `limit` is the cap in force) |
| 401 | `unauthorized` | `auth_mode=api_key` or `jwt` and the credential is missing or unknown |
| 429 | `overloaded` | in-flight requests at the limit (slots + `admission_queue_buffer`); honor `Retry-After` |
| 503 | `pool_unavailable` | `model: "smart"` and that pool is not configured or down, with `gpu_fallback=none`; honor `Retry-After` |

Optional request field (Phase 6): `"model": "fast" | "smart"`. Leave it out and
the request goes to the fast pool and the response has exactly the core's keys.
Send it and the response adds `model` (the pool that answered) and `fallback`
(true when smart was asked for and fast answered, `gpu_fallback=cpu`).

## Chat UI (Phase 5)

`frontend/` is a Next.js static export (TypeScript, Tailwind) served on the
same origin as the API: locally the `alb` container routes `/v1/*` to the
gateway, `/idp/*` to a dev OIDC issuer and everything else to the UI; on AWS
CloudFront serves the site from S3 and forwards `/v1/*` to the ALB, and
Cognito's Hosted UI replaces the dev issuer (`cdk/inferno_constructs/web.py`).

```
make up        # whole stack incl. UI -> http://127.0.0.1:8080 (the registered origin; localhost moves there)
               # dev users: alice (free), bob (pro), trial (3 req/min), admin, demo; password inferno-dev
make demo-seed # gives "demo" six realistic conversations (wipes only demo's own; local only)
make e2e       # Playwright on the running stack; screenshots in results/ui/
make shots     # design screenshots on the demo account -> results/ui/round3/
make web-check # npm ci, build, typecheck, Vitest, build checks
make check-all # make check + make web-check (CI runs both)
```

Pages: login, chat (streaming answers, stop, markdown with code copy,
conversation list with rename/delete), settings (model, max_tokens, usage),
admin (live slots/queue, admissions and 429s by limit, per-user usage; needs
role admin). New gateway routes: `GET /v1/me`, `PATCH /v1/conversations/{id}`,
`GET /v1/admin/stats` (admin only). On a Mac (native llama-server):
`cd frontend && npm run dev` on :3000 proxies `/v1` to :8000 and `/idp` to :9000.

Sign-in redirect URIs: `frontend/public/config.json` names THE registered
`redirectUri` / `logoutRedirectUri` (`config.dev.json` for `npm run dev`).
The UI sends exactly those, the dev issuer's allow-list is read from the same
files (exact match), and on AWS the CDK stack writes config.json and the Cognito
callback URLs from one value.

## Model pools (Phase 6)

Two llama-server pools behind one internal ALB; the gateway sends
`X-Model-Pool: fast|smart` and the ALB (locally the `internal-alb` nginx)
routes on it. Each pool has its own slots, context, admission counter and
metrics (CloudWatch dimension `Pool`).

| pool | AWS | local |
|------|-----|-------|
| fast | Qwen3.5-2B Q4_K_M, Fargate 4 vCPU | same model, Docker on CPU |
| smart | Qwen3.5-9B Q4_K_M on one GPU (`-c gpu_enabled=true`, ECS Managed Instances; synth only until Phase 9) | Qwen3.5-4B Q4_K_M on the same CPU (`make up SMART=1`) |

```
make up SMART=1                            # stack + inference-smart (4B), UI "Smart" enabled
scripts/measure_pools.sh                   # fast vs smart numbers -> results/local-pools/
python3 scripts/compare_pools.py           # same prompts, both pools -> results/local-pools/side-by-side/
cd cdk && cdk synth -c gpu_enabled=true    # GPU pool: gpu_instance_type, model_key_smart, gpu_capacity
```

`gpu_fallback=cpu` (default): when the smart pool is not configured, down or
full, fast answers and the UI badge says "Fast (Smart unavailable)" or "Fast
(Smart was busy)". Admission per pool = slots x HEALTHY targets in its target
group (elbv2 DescribeTargetHealth every 30 s; the minimum task count if the
lookup fails). With `inference_autoscaling=true` both pools autoscale on queued
requests and the GPU pool scales to zero on a schedule (`gpu_schedule_down` /
`gpu_schedule_up`). The default is `false` (fixed capacity, like the course's
stack, so the original break scenarios A and B see a fixed pool); our AWS
deploys go through `scripts/aws_up.sh deploy --profile production|grading|scenario-X`,
which always passes the profile's flags, and `scripts/aws_up.sh verify --profile
production` fails if the deployed pools do not autoscale. The grading profile is
fixed: 1 fast + 1 GPU task for the whole window.

From the AWS GPU smoke test (`results/aws-gpu-smoke/SUMMARY.txt`):
`inference_warmup=true` makes each inference task answer one loopback
generation before llama-server listens, so the one-time CUDA kernel compile
(116 s on a T4) never lands on a user and no health check passes before a
generation works. `gpu_scale_in_after_s=300` terminates an idle GPU host 5
minutes after its last task, and the `GpuIdleHostAlarm` (SNS; `-c
alert_email=you@example.com` to get mail) fires if a GPU host keeps running
for `gpu_idle_host_alarm_minutes=15` while the smart pool wants 0 tasks.


## Model evaluation (Phase 7a)

`eval/` answers 60 questions (reasoning, math, coding, factual, instruction
following, summarization; 10 each) through the gateway with production settings,
grades 50 in code (coding answers run against unit tests in a network-less
Docker sandbox) and 10 summaries with a Qwen3.5-9B judge (temperature 0), then
adds speed (measure_throughput) and cost (AWS Price List prices,
`eval/cost.yaml`). Results: `results/eval/SUMMARY.txt`.

| | 2B | 4B |
|-|----|----|
| pass rate, 60 items (95% CI) | 77% (65-86%) | 93% (84-97%) |
| code-graded 50 items | 42 | 47 |
| $ per 1,000 answers, LOCAL speed priced as Fargate | $0.29 | $0.79 |

The 4B is better at about 2.7x the cost per answer. Paired McNemar p = 0.006 on
all 60 items, but p = 0.125 on the code-graded items alone. On AWS a 9B on a T4
costs $1.95 per 1M output tokens vs $2.93 for the 2B on Fargate.
Judge checks: code-graded ground truth (30/40 agree; it misgrades instruction
following by copying the example answer's content) and a reference grader:
a stronger reference model (not human); within 1 point on 7/10 summaries, the judge
is lenient. There is no human validation.

```
make eval-collect MODEL=qwen35-2b      # stack up, API_KEY = a grader key
make eval-judge-server && make eval-judge && make eval-judge-stop   # stack down
make eval-report                       # CSVs, charts, SUMMARY.txt
```
