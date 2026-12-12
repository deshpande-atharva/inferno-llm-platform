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
