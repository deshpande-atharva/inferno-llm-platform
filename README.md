# Final Project - INFO 7375 "Design Claude"

LLM serving platform on AWS built on the professor's capstone core.

- Plan and phase-by-phase prompts: `docs/PLAN.md`
- Context for Claude Code: `CLAUDE.md`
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
| `none` (CDK default) | ignored | `user_id` from the request body |
| `api_key` | required, else 401 | from the key record; body `user_id` ignored |
| `jwt` (local stack since Phase 5) | required, else 401 | an API key works exactly as in `api_key`; an OIDC access token (the chat UI's login) is verified against the issuer's JWKS |

`load-test/*.yml` send `Authorization: Bearer {{ $processEnvironment.API_KEY }}`:
run `export API_KEY=<key>` before `artillery run`. With `API_KEY` unset,
Artillery sends `Bearer undefined`, which `auth_mode=none` ignores.
Keys are minted with `python3 scripts/mint_api_key.py --user <name>`.

Gateway responses besides the core's:

| status | body `error` | when |
|--------|--------------|------|
| 400 | `max_tokens_too_large` | `max_tokens` > `max_output_tokens` (default 512) |
| 400 | `input_too_long` | messages > `max_input_tokens` (default 1024 real tokens) |
| 401 | `unauthorized` | `auth_mode=api_key` and the key is missing or unknown |
| 429 | `overloaded` | in-flight requests at the limit (slots + `admission_queue_buffer`); honor `Retry-After` |

## Chat UI (Phase 5)

`frontend/` is a Next.js static export (TypeScript, Tailwind) served on the
same origin as the API: locally the `alb` container routes `/v1/*` to the
gateway, `/idp/*` to a dev OIDC issuer and everything else to the UI; on AWS
CloudFront serves the site from S3 and forwards `/v1/*` to the ALB, and
Cognito's Hosted UI replaces the dev issuer (`cdk/inferno_constructs/web.py`).

```
make up        # whole stack incl. UI -> http://localhost:8080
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

